"""
model.py

A small ticket-sales forecast for Landmark Closter Plaza, used by recorder.py.

Once a day (the first recorder run after 6 AM Eastern) it:
  1. Refits the model on every finished public show and saves data/model/params.json.
  2. Forecasts final tickets for each of today's public shows and FREEZES that number
     in data/forecasts/YYYY-MM.csv and data/forecasts/latest.json. A frozen number is
     never updated, so it can be compared fairly with what really sold.
  3. Scores every frozen forecast whose show is over (data/forecasts/scores.csv).
A show posted later in the day is forecast the first time a run sees it, then frozen.

How a forecast is made
    predicted final = tickets already sold at forecast time + predicted late buyers

The late buyers ("pickup") are modeled on a log scale, log(1 + pickup), as a sum of effects:
    level          slowly updating overall average (recent days count more)
    slot           day of week x start-time band. On a school day off, daytime shows
                   (before 5 PM) use Saturday's slot.
    group          film type: family, horror, specialty, action, drama, repertory
    group_week     film type x week of its run here (1, 2, 3, 4+), so specialty films
                   can hold up in week 2 while studio films fade
    film           the film's own strength so far, shrunk toward 0 until it has played
                   enough shows (8 shows = halfway)
    calendar       holiday / school day off / half day / break
    film_day       tickets already sold for the film's other shows that day (one fitted slope)
Every effect is shrunk toward 0 by its sample size (ridge-style), and the effects are
fit by backfitting: estimate one at a time from what the others leave over, repeat.
Sold-out shows only tell us "at least this many"; while fitting, their target is
raised to the model's own guess whenever that guess is higher (censoring).
Predictions are capped at the room's seats.

What it can't know yet: there are only a few months of data (Sep 2026 onward), so
there is no seasonality (December vs. summer). The slowly updating level stands in for
it. Set USE_MONTH_EFFECT = True once there is a full year of data to fit a month term.

Tickets = percent sold x seats from data/screens.csv, the same conversion the viewer uses.
Plain Python only; no packages beyond the standard library.
"""

import csv
import datetime
import json
import math
import os

MODEL_VERSION = "pickup-backfit-2"
FORECAST_HOUR = 6                  # local hour of the daily freeze
FREEZE_DEADLINE_HOUR = 12          # no first freeze after noon: a late "morning" forecast would flatter the scores
LEVEL_HALF_LIFE_DAYS = 21          # how fast the overall level follows recent days
SHRINK = {"slot": 4.0, "group": 8.0, "group_week": 8.0, "film": 8.0, "calendar": 4.0, "month": 30.0}
FIT_ROUNDS = 12
USE_MONTH_EFFECT = False           # switch on once a full year of data exists
SLOPE_SHRINK = 20.0                # ridge penalty on each numeric input's slope
SPECIALTY_STUDIOS = {"A24", "Searchlight", "Sony Pictures Classics", "Black Bear Pictures",
                     "GKIDS", "Magnet Releasing", "Neon", "Focus Features", "Bleecker Street", "IFC Films"}
DAY_OFF_KINDS = {"school_off", "winter_break", "spring_break"}
BANDS = [(13, "before 1 PM"), (15, "1-3 PM"), (17, "3-5 PM"), (19, "5-7 PM"), (20.5, "7-8:30 PM"), (99, "8:30 PM+")]

FORECAST_COLUMNS = ["showtime_key", "forecast_made_utc", "model_version", "tickets_sold_at_forecast",
                    "predicted_final", "baseline_final", "seats", "slot", "group", "week_of_run",
                    "film_shows_so_far", "calendar"]
SCORE_COLUMNS = ["showtime_key", "show_day", "predicted_final", "baseline_final", "actual_final",
                 "abs_error", "baseline_abs_error"]


# ---------------------------------------------------------------- small helpers

def read_csv(path):
    """Rows of a CSV as dicts ([] if missing). Lines starting with # are skipped."""
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(line for line in f if not line.startswith("#")))


def append_csv(path, columns, rows):
    if not rows:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    is_new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        if is_new:
            writer.writeheader()
        writer.writerows(rows)


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, sort_keys=True)
    os.replace(path + ".tmp", path)


def read_json(path):
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def time_band(hour):
    """Start hour (e.g. 19.5) -> band name."""
    for limit, name in BANDS:
        if hour < limit:
            return name
    return BANDS[-1][1]


def utc_text(local_naive, tz):
    """Naive local datetime -> 'YYYY-MM-DD HH:MM:SS' in UTC (the snapshot format)."""
    return local_naive.replace(tzinfo=tz).astimezone(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def film_group(movie, first_show_day):
    """Film type from movies.csv genres, rating and studio."""
    genres = movie.get("genres", "")
    title = movie.get("title", "")
    release = movie.get("release_date", "")
    if "Encore" in title or (release and first_show_day and release < str(int(first_show_day[:4]) - 1)):
        return "repertory"
    if movie.get("rating") in ("G", "PG") or "Animation" in genres or "Family" in genres:
        return "family"
    if "Horror" in genres:
        return "horror"
    if "Documentary" in genres or movie.get("studio") in SPECIALTY_STUDIOS:
        return "specialty"
    if "Action" in genres or "Adventure" in genres or "Science fiction" in genres:
        return "action"
    return "drama"


def load_calendar(data_dir):
    """date text -> kind, from data/calendar.csv."""
    return {r["date"]: r["kind"] for r in read_csv(os.path.join(data_dir, "calendar.csv"))}


# ---------------------------------------------------------------- the data

def load_shows(data_dir, tz, private_keys):
    """
    Every public, not-removed showtime as a dict with what the model needs.
    'final' is tickets at the last reading (only meaningful once the show's day is over).
    'readings' is the show's sales history: [(utc text, pct), ...] oldest first.
    """
    seats = {r["screen_name"]: int(r["seats"]) for r in read_csv(os.path.join(data_dir, "screens.csv"))}
    movies = {r["movie_id"]: r for r in read_csv(os.path.join(data_dir, "movies.csv"))}
    history = {}
    folder = os.path.join(data_dir, "snapshots")
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        for r in read_csv(os.path.join(folder, name)):
            history.setdefault(r["showtime_key"], []).append((r["polled_at_utc"], int(r["occupancy_pct"])))

    rows = [r for r in read_csv(os.path.join(data_dir, "showtimes.csv"))
            if not r["removed_utc"] and r["showtime_key"] not in private_keys and r["screen_name"] in seats]
    first_day = {}
    for r in rows:
        day = r["starts_at"][:10]
        first_day[r["movie_id"]] = min(first_day.get(r["movie_id"], day), day)

    shows = []
    for r in rows:
        start = datetime.datetime.strptime(r["starts_at"], "%Y-%m-%d %H:%M")
        n_seats = seats[r["screen_name"]]
        pct = int(r["last_pct"]) if r["last_pct"] else 0
        movie = movies.get(r["movie_id"], {})
        shows.append({
            "key": r["showtime_key"], "movie_id": r["movie_id"], "start": start, "day": r["starts_at"][:10],
            "dow": start.weekday(), "hour": start.hour + start.minute / 60.0, "seats": n_seats,
            "final": round(pct * n_seats / 100.0), "sold_out": pct >= 100,
            "first_seen_utc": r["first_seen_utc"], "readings": history.get(r["showtime_key"], []),
            "group": film_group(movie, first_day[r["movie_id"]]),
            "week": min(4, (start.date() - datetime.date.fromisoformat(first_day[r["movie_id"]])).days // 7 + 1),
        })

    # Numeric input "film_day": tickets already sold for the film's OTHER shows that day, at this
    # show's forecast time. A busy evening show says the afternoon one will be busy too.
    by_film_day = {}
    for s in shows:
        by_film_day.setdefault((s["movie_id"], s["day"]), []).append(s)
    for s in shows:
        when = forecast_time(s, tz)
        others = sum(sold_at(o, when) for o in by_film_day[(s["movie_id"], s["day"])] if o is not s)
        s["covars"] = {"film_day": math.log1p(others) - 1.5}   # centered near a typical day
    return shows


def sold_at(show, when_utc_text):
    """Tickets sold by a UTC time: the last reading at or before it (0 if none yet)."""
    pct = 0
    for polled_at, p in show["readings"]:
        if polled_at > when_utc_text:
            break
        pct = p
    return round(pct * show["seats"] / 100.0)


def forecast_time(show, tz):
    """When this show's frozen forecast is made: 6 AM on its day, or when it was first posted if later."""
    six_am = utc_text(datetime.datetime.combine(show["start"].date(), datetime.time(FORECAST_HOUR)), tz)
    return max(six_am, show["first_seen_utc"])


def features(show, calendar):
    """The effect keys for one show."""
    kind = calendar.get(show["day"], "none")
    dow = show["dow"]
    if kind in DAY_OFF_KINDS and show["hour"] < 17:
        dow = 5   # a school day off is treated like a Saturday for daytime shows
    return {
        "slot": "%d|%s" % (dow, time_band(show["hour"])),
        "group": show["group"],
        "group_week": "%s|%d" % (show["group"], show["week"]),
        "film": show["movie_id"],
        "calendar": kind,
        "month": show["day"][5:7],
    }


# ---------------------------------------------------------------- fitting

def fit(training, calendar, tz, today):
    """
    Fit the pickup model on finished public shows. Returns params (a plain dict).
    training: shows whose day is over. today: 'YYYY-MM-DD' (for the level's recency weights).
    """
    terms = ["slot", "group", "group_week", "film", "calendar"] + (["month"] if USE_MONTH_EFFECT else [])
    rows = []
    for s in training:
        sold = sold_at(s, forecast_time(s, tz))
        pickup = max(0, s["final"] - sold)
        age = (datetime.date.fromisoformat(today) - datetime.date.fromisoformat(s["day"])).days
        rows.append({"y": math.log1p(pickup), "censored": s["sold_out"], "sold": sold, "seats": s["seats"],
                     "keys": features(s, calendar), "weight": 0.5 ** (age / LEVEL_HALF_LIFE_DAYS),
                     "covars": s.get("covars", {})})
    effects = {t: {} for t in terms}
    covar_names = sorted(set(c for r in rows for c in r["covars"]))
    slopes = {c: 0.0 for c in covar_names}
    level = 0.0
    film_counts = {}
    for r in rows:
        film_counts[r["keys"]["film"]] = film_counts.get(r["keys"]["film"], 0) + 1

    def predicted(r, skip=None):
        total = level + sum(effects[t].get(r["keys"][t], 0.0) for t in terms if t != skip)
        return total + sum(slopes[c] * r["covars"].get(c, 0.0) for c in covar_names if c != skip)

    for _ in range(FIT_ROUNDS):
        # Sold-out shows: "at least this many", so use the model's guess when it is higher.
        for r in rows:
            r["target"] = r["y"]
            if r["censored"]:
                r["target"] = max(r["y"], predicted(r))
        total_w = sum(r["weight"] for r in rows) or 1.0
        level = sum(r["weight"] * (r["target"] - predicted(r) + level) for r in rows) / total_w
        for t in terms:
            sums, counts = {}, {}
            for r in rows:
                k = r["keys"][t]
                sums[k] = sums.get(k, 0.0) + r["target"] - predicted(r, skip=t)
                counts[k] = counts.get(k, 0) + 1
            effects[t] = {k: sums[k] / (counts[k] + SHRINK[t]) for k in sums}
        for c in covar_names:
            xy = sum(r["covars"].get(c, 0.0) * (r["target"] - predicted(r, skip=c)) for r in rows)
            xx = sum(r["covars"].get(c, 0.0) ** 2 for r in rows)
            slopes[c] = xy / (xx + SLOPE_SHRINK)

    # Smearing: averaging on a log scale predicts a typical show, which runs low for busy days
    # once summed. Multiply back by the average of exp(miss) on shows that didn't sell out.
    misses = [math.exp(r["y"] - predicted(r)) for r in rows if not r["censored"]]
    smear = sum(misses) / len(misses) if misses else 1.0
    return {"model_version": MODEL_VERSION, "trained_on": today, "training_shows": len(rows),
            "level": level, "effects": effects, "film_shows": film_counts, "terms": terms, "smear": smear,
            "slopes": slopes}


def predict(params, show, calendar, sold):
    """Predicted final tickets for one show, given tickets sold so far."""
    keys = features(show, calendar)
    log_pickup = params["level"] + sum(params["effects"][t].get(keys[t], 0.0) for t in params["terms"])
    log_pickup += sum(slope * show.get("covars", {}).get(c, 0.0) for c, slope in params.get("slopes", {}).items())
    pickup = math.exp(log_pickup) * params.get("smear", 1.0) - 1
    return min(show["seats"], sold + max(0.0, pickup))


def baselines(training, tz):
    """
    Two simple comparisons, from the same training shows:
      naive[slot]   = average final tickets for that weekday + time band
      pickup[dow]   = average late buyers after the forecast time, for that weekday
    """
    naive_sum, naive_n, pick_sum, pick_n = {}, {}, {}, {}
    for s in training:
        slot = "%d|%s" % (s["dow"], time_band(s["hour"]))
        naive_sum[slot] = naive_sum.get(slot, 0) + s["final"]
        naive_n[slot] = naive_n.get(slot, 0) + 1
        pickup = max(0, s["final"] - sold_at(s, forecast_time(s, tz)))
        pick_sum[s["dow"]] = pick_sum.get(s["dow"], 0) + pickup
        pick_n[s["dow"]] = pick_n.get(s["dow"], 0) + 1
    overall = sum(naive_sum.values()) / max(1, sum(naive_n.values()))
    return ({k: naive_sum[k] / naive_n[k] for k in naive_sum}, {k: pick_sum[k] / pick_n[k] for k in pick_sum}, overall)


def naive_forecast(naive, overall, show):
    return min(show["seats"], naive.get("%d|%s" % (show["dow"], time_band(show["hour"])), overall))


# ---------------------------------------------------------------- backtest

def backtest(data_dir, tz, private_keys, first_day="2026-10-15", last_day=None):
    """
    Replay each day from first_day to last_day (default: yesterday). For each day, fit only on
    shows that ended before 6 AM that day, and forecast its shows with sales recorded by then.
    Returns rows of [method, avg miss per show, per day, per show Fri-Sun, per show Mon-Thu, per day Fri-Sun, per day Mon-Thu].
    """
    calendar = load_calendar(data_dir)
    shows = load_shows(data_dir, tz, private_keys)
    if last_day is None:
        last_day = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
    day = datetime.date.fromisoformat(first_day)
    errors = {"a": [], "b": [], "c": []}     # (is_weekend, day, predicted, actual)
    while day.isoformat() <= last_day:
        d = day.isoformat()
        training = [s for s in shows if s["day"] < d]       # all earlier days have ended by 6 AM
        todays = [s for s in shows if s["day"] == d]
        if training and todays:
            params = fit(training, calendar, tz, d)
            naive, pickup, overall = baselines(training, tz)
            for s in todays:
                sold = sold_at(s, forecast_time(s, tz))
                weekend = s["dow"] >= 4
                errors["a"].append((weekend, d, naive_forecast(naive, overall, s), s["final"]))
                errors["b"].append((weekend, d, min(s["seats"], sold + pickup.get(s["dow"], 0)), s["final"]))
                errors["c"].append((weekend, d, predict(params, s, calendar, sold), s["final"]))
        day += datetime.timedelta(days=1)

    def summary(rows):
        per_show = sum(abs(p - a) for _, _, p, a in rows) / max(1, len(rows))
        days = {}
        for _, dd, p, a in rows:
            days.setdefault(dd, [0, 0])
            days[dd][0] += p
            days[dd][1] += a
        per_day = sum(abs(p - a) for p, a in days.values()) / max(1, len(days))
        return per_show, per_day

    names = {"a": "(a) weekday + time-band average", "b": "(b) sold by 6 AM + weekday late buyers", "c": "(c) model"}
    table = []
    for m in "abc":
        allr = summary(errors[m])
        wk = summary([e for e in errors[m] if e[0]])
        wd = summary([e for e in errors[m] if not e[0]])
        table.append([names[m], allr[0], allr[1], wk[0], wd[0], wk[1], wd[1]])
    return table, len(errors["c"]), len(set(e[1] for e in errors["c"]))


def print_backtest(table, n_shows, n_days):
    print("Backtest: %d shows over %d days. Average miss in tickets." % (n_shows, n_days))
    print("%-42s %9s %8s | %10s %10s | %9s %9s" % ("method", "per show", "per day", "show F-Su", "show M-Th", "day F-Su", "day M-Th"))
    for row in table:
        print("%-42s %9.2f %8.1f | %10.2f %10.2f | %9.1f %9.1f" % tuple(row))


# ---------------------------------------------------------------- daily run (called by recorder.py)

def daily_step(data_dir, now_utc, tz, private_keys):
    """
    Refit + freeze once a day after 6 AM local; freeze newly posted shows on any run.
    Cheap when there is nothing to do: it only reads latest.json and showtimes.csv.
    """
    now_local = now_utc.astimezone(tz)
    if now_local.hour < FORECAST_HOUR:
        return
    today = now_local.strftime("%Y-%m-%d")
    forecast_dir = os.path.join(data_dir, "forecasts")
    latest_path = os.path.join(forecast_dir, "latest.json")
    latest = read_json(latest_path) or {}
    if latest.get("day") != today:
        if now_local.hour >= FREEZE_DEADLINE_HOUR:
            return   # missed this morning's window (e.g. first deploy, or the recorder was down); wait for tomorrow
        latest = {"day": today, "forecasts": {}}
    frozen = latest["forecasts"]

    today_keys = [r["showtime_key"] for r in read_csv(os.path.join(data_dir, "showtimes.csv"))
                  if r["starts_at"][:10] == today and not r["removed_utc"] and r["showtime_key"] not in private_keys]
    params_path = os.path.join(data_dir, "model", "params.json")
    params = read_json(params_path)
    refit_due = not params or params.get("trained_on") != today
    missing = [k for k in today_keys if k not in frozen]
    if not refit_due and not missing:
        return

    calendar = load_calendar(data_dir)
    shows = load_shows(data_dir, tz, private_keys)
    if refit_due:
        training = [s for s in shows if s["day"] < today]
        params = fit(training, calendar, tz, today)
        write_json(params_path, params)
        score_finished(data_dir, shows, today)
    naive, _, overall = baselines([s for s in shows if s["day"] < today], tz)
    stamp = now_utc.strftime("%Y-%m-%d %H:%M:%S")
    new_rows = []
    for s in shows:
        if s["key"] not in missing:
            continue
        sold = sold_at(s, stamp)
        predicted = int(round(predict(params, s, calendar, sold)))
        keys = features(s, calendar)
        frozen[s["key"]] = predicted
        new_rows.append({"showtime_key": s["key"], "forecast_made_utc": stamp, "model_version": params["model_version"],
                         "tickets_sold_at_forecast": sold, "predicted_final": predicted,
                         "baseline_final": int(round(naive_forecast(naive, overall, s))), "seats": s["seats"],
                         "slot": keys["slot"], "group": keys["group"], "week_of_run": s["week"],
                         "film_shows_so_far": params["film_shows"].get(s["movie_id"], 0), "calendar": keys["calendar"]})
    append_csv(os.path.join(forecast_dir, now_utc.strftime("%Y-%m") + ".csv"), FORECAST_COLUMNS, new_rows)
    latest["model_version"] = params["model_version"]
    write_json(latest_path, latest)


def all_forecasts(data_dir):
    rows = []
    folder = os.path.join(data_dir, "forecasts")
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        if name[:4].isdigit() and name.endswith(".csv"):
            rows += read_csv(os.path.join(folder, name))
    return rows


def score_finished(data_dir, shows, today):
    """Rewrite data/forecasts/scores.csv: one row per frozen forecast whose show day is over."""
    by_key = {s["key"]: s for s in shows}
    rows = []
    for f in all_forecasts(data_dir):
        s = by_key.get(f["showtime_key"])
        if s is None or s["day"] >= today:
            continue
        p, b = int(f["predicted_final"]), int(f["baseline_final"])
        rows.append({"showtime_key": s["key"], "show_day": s["day"], "predicted_final": p, "baseline_final": b,
                     "actual_final": s["final"], "abs_error": abs(p - s["final"]), "baseline_abs_error": abs(b - s["final"])})
    path = os.path.join(data_dir, "forecasts", "scores.csv")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=SCORE_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)


def today_forecasts(data_dir, today):
    """showtime_key -> frozen predicted final, for today's timeline ({} if none)."""
    latest = read_json(os.path.join(data_dir, "forecasts", "latest.json")) or {}
    return latest.get("forecasts", {}) if latest.get("day") == today else {}


def accuracy_summary(data_dir, today):
    """
    Average miss per show and per day, model vs. baseline, for the last 7 and 28 days.
    Returns a list of (label, shows, model per show, baseline per show, days, model per day, baseline per day).
    """
    rows = read_csv(os.path.join(data_dir, "forecasts", "scores.csv"))
    out = []
    for window in (7, 28):
        start = (datetime.date.fromisoformat(today) - datetime.timedelta(days=window)).isoformat()
        recent = [r for r in rows if start <= r["show_day"] < today]
        if not recent:
            out.append(("Last %d days" % window, 0, None, None, 0, None, None))
            continue
        days = {}
        for r in recent:
            d = days.setdefault(r["show_day"], [0, 0, 0])
            d[0] += int(r["predicted_final"])
            d[1] += int(r["baseline_final"])
            d[2] += int(r["actual_final"])
        out.append(("Last %d days" % window, len(recent),
                    sum(int(r["abs_error"]) for r in recent) / len(recent),
                    sum(int(r["baseline_abs_error"]) for r in recent) / len(recent),
                    len(days),
                    sum(abs(p - a) for p, b, a in days.values()) / len(days),
                    sum(abs(b - a) for p, b, a in days.values()) / len(days)))
    return out


if __name__ == "__main__":
    # Rerun the backtest by hand:  python model.py [first_day] [last_day]
    import sys
    import zoneinfo
    import recorder
    tz = zoneinfo.ZoneInfo(recorder.THEATER_TZ)
    rows = [r for r in recorder.read_csv(os.path.join(recorder.DATA_DIR, "showtimes.csv")) if not r["removed_utc"]]
    private = recorder.find_private_screenings(rows, tz)
    args = sys.argv[1:]
    table, n_shows, n_days = backtest(recorder.DATA_DIR, tz, private, *(args[:2]))
    print_backtest(table, n_shows, n_days)
