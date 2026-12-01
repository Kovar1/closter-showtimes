"""
recorder.py

Records Landmark Closter Plaza's public showtime data every time it runs.
GitHub Actions runs it every ~15 minutes (see .github/workflows/record.yml).

Each run:
  1. Fetches every posted showtime (today onward) and its percent of seats sold.
  2. Updates data/showtimes.csv (one row per showtime ever posted).
  3. Appends a row to data/snapshots/YYYY-MM.csv whenever a showtime's percent changes.
  4. Saves details for any movie it hasn't seen before to data/movies.csv.
  5. Once an hour, appends current weather to data/weather/YYYY-MM.csv.
  6. Appends one row to data/polls/YYYY-MM.csv saying whether this run worked.
  7. Records sales at the other Landmark theaters, for films Closter is playing (other_theaters.py).
  8. Once a day after 6 AM, refits the ticket forecast and freezes today's forecasts (model.py).
  9. Rewrites docs/index.html, the viewer page.

All *_utc columns are UTC. starts_at is the theater's local time (Eastern),
exactly as Landmark's API gives it.

Run it by hand with:  python recorder.py
"""

import csv
import datetime
import html
import json
import os
import traceback
import zoneinfo

import requests

import model
import other_theaters

THEATER_ID = "G01AA"  # Landmark Closter Plaza
THEATER_TZ = "America/New_York"
API_BASE = "https://www.landmarktheatres.com/api/gatsby-source-boxofficeapi"
WEATHER_URL = "https://api.open-meteo.com/v1/forecast"
LATITUDE = 40.9706
LONGITUDE = -73.9586
DAYS_AHEAD = 180
HEADERS = {"User-Agent": "ClosterRecorder/1.0 (personal project)"}

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(HERE, "data")
DOCS_DIR = os.path.join(HERE, "docs")

SHOWTIME_COLUMNS = ["showtime_key", "theater_id", "movie_id", "starts_at", "screen_name",
                    "tags", "first_seen_utc", "last_seen_utc", "removed_utc", "last_pct"]
MOVIE_COLUMNS = ["movie_id", "title", "runtime_minutes", "rating", "genres",
                 "release_date", "studio", "first_seen_utc"]
SNAPSHOT_COLUMNS = ["showtime_key", "polled_at_utc", "occupancy_pct"]
POLL_COLUMNS = ["polled_at_utc", "ok", "error", "showtimes_seen", "snapshots_written"]
WEATHER_COLUMNS = ["polled_at_utc", "observed_local", "temp_f", "precip_in",
                   "cloud_pct", "weather_code"]


# ---------------------------------------------------------------- CSV helpers

def read_csv(path):
    """Return a list of dicts, or [] if the file doesn't exist yet."""
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def write_csv(path, columns, rows):
    """Replace the whole file."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp_path = path + ".tmp"
    with open(temp_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)
    os.replace(temp_path, path)  # so a crash never leaves a half-written file


def append_csv(path, columns, rows):
    """Add rows to the end of the file, writing the header if the file is new."""
    if not rows:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    is_new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        if is_new:
            writer.writeheader()
        writer.writerows(rows)


def monthly_path(folder, now_utc):
    return os.path.join(DATA_DIR, folder, now_utc.strftime("%Y-%m") + ".csv")


# ---------------------------------------------------------------- fetching

def fetch_showtimes(today_local):
    """Return a list of dicts, one per posted showtime from today onward."""
    theater = json.dumps({"id": THEATER_ID, "timeZone": THEATER_TZ}, separators=(",", ":"))
    last_day = today_local + datetime.timedelta(days=DAYS_AHEAD)
    params = {
        "from": today_local.isoformat() + "T00:00:00",
        "to": last_day.isoformat() + "T00:00:00",
        "theaters": theater,
    }
    response = requests.get(API_BASE + "/schedule", params=params, headers=HEADERS, timeout=60)
    response.raise_for_status()
    data = response.json()
    if not data or THEATER_ID not in data:
        raise ValueError("schedule response has no data for %s: %r" % (THEATER_ID, str(data)[:200]))

    showtimes = []
    for movie_id, days in data[THEATER_ID]["schedule"].items():
        for day, shows in days.items():
            for show in shows:
                starts_at = show["startsAt"][:16].replace("T", " ")  # '2026-09-24 19:00'
                screen_name = (show.get("screen") or {}).get("name") or "Unknown screen"
                occupancy = (show.get("occupancy") or {}).get("rate")
                showtimes.append({
                    "showtime_key": "|".join([THEATER_ID, str(movie_id), starts_at, screen_name]),
                    "movie_id": str(movie_id),
                    "starts_at": starts_at,
                    "screen_name": screen_name,
                    "tags": ",".join(show.get("tags") or []),
                    "pct": "" if occupancy is None else str(occupancy),
                })
    return showtimes


def fetch_movies(movie_ids):
    """Return a list of dicts in MOVIE_COLUMNS format (first_seen_utc left blank)."""
    params = [("basic", "false"), ("castingLimit", "0")] + [("ids", m) for m in movie_ids]
    response = requests.get(API_BASE + "/movies", params=params, headers=HEADERS, timeout=60)
    response.raise_for_status()

    movies = []
    for movie in response.json() or []:
        exhibitor = movie.get("exhibitor") or {}
        runtime_seconds = movie.get("runtime")
        runtime_minutes = ""
        if runtime_seconds and str(runtime_seconds).isdigit():
            runtime_minutes = str(round(int(runtime_seconds) / 60))
        movies.append({
            "movie_id": str(movie.get("id")),
            "title": exhibitor.get("title") or movie.get("title") or "",
            "runtime_minutes": runtime_minutes,
            "rating": movie.get("certificate") or "",
            "genres": movie.get("genres") or "",
            "release_date": (movie.get("release") or "")[:10],
            "studio": (movie.get("studio") or {}).get("name") or "",
            "first_seen_utc": "",
        })
    return movies


def fetch_weather():
    params = {
        "latitude": LATITUDE,
        "longitude": LONGITUDE,
        "current": "temperature_2m,precipitation,cloud_cover,weather_code",
        "temperature_unit": "fahrenheit",
        "precipitation_unit": "inch",
        "timezone": THEATER_TZ,
    }
    response = requests.get(WEATHER_URL, params=params, headers=HEADERS, timeout=30)
    response.raise_for_status()
    current = response.json()["current"]
    return {
        "observed_local": current.get("time", "").replace("T", " "),
        "temp_f": current.get("temperature_2m"),
        "precip_in": current.get("precipitation"),
        "cloud_pct": current.get("cloud_cover"),
        "weather_code": current.get("weather_code"),
    }


# ---------------------------------------------------------------- recording

def record_showtimes(now_utc, now_local):
    """Fetch showtimes and update showtimes.csv + snapshots. Returns (seen, written)."""
    stamp = now_utc.strftime("%Y-%m-%d %H:%M:%S")
    showtimes_path = os.path.join(DATA_DIR, "showtimes.csv")

    known = {}
    for row in read_csv(showtimes_path):
        known[row["showtime_key"]] = row

    fetched = fetch_showtimes(now_local.date())

    new_snapshots = []
    seen_keys = set()
    for show in fetched:
        key = show["showtime_key"]
        if key in seen_keys:
            continue  # the API occasionally lists the same showtime twice
        seen_keys.add(key)

        row = known.get(key)
        if row is None:
            row = {
                "showtime_key": key,
                "theater_id": THEATER_ID,
                "movie_id": show["movie_id"],
                "starts_at": show["starts_at"],
                "screen_name": show["screen_name"],
                "tags": show["tags"],
                "first_seen_utc": stamp,
                "last_seen_utc": stamp,
                "removed_utc": "",
                "last_pct": "",
            }
            known[key] = row

        row["last_seen_utc"] = stamp
        row["removed_utc"] = ""  # if it came back, it isn't removed
        row["tags"] = show["tags"]

        if show["pct"] != "" and show["pct"] != row["last_pct"]:
            new_snapshots.append({"showtime_key": key, "polled_at_utc": stamp,
                                  "occupancy_pct": show["pct"]})
            row["last_pct"] = show["pct"]

    # A future showtime we knew about that is no longer listed = cancelled or moved.
    now_local_text = now_local.strftime("%Y-%m-%d %H:%M")
    for key, row in known.items():
        if key in seen_keys or row["removed_utc"]:
            continue
        if row["starts_at"] > now_local_text:
            row["removed_utc"] = stamp

    rows = sorted(known.values(), key=lambda r: (r["starts_at"], r["screen_name"]))
    write_csv(showtimes_path, SHOWTIME_COLUMNS, rows)
    append_csv(monthly_path("snapshots", now_utc), SNAPSHOT_COLUMNS, new_snapshots)
    return len(seen_keys), len(new_snapshots)


def record_new_movies(now_utc):
    """Look up details for any movie_id in showtimes.csv that isn't in movies.csv yet."""
    movies_path = os.path.join(DATA_DIR, "movies.csv")
    known_ids = set(row["movie_id"] for row in read_csv(movies_path))
    wanted = sorted(set(row["movie_id"] for row in read_csv(os.path.join(DATA_DIR, "showtimes.csv"))) - known_ids)
    if not wanted:
        return
    movies = fetch_movies(wanted)
    for movie in movies:
        movie["first_seen_utc"] = now_utc.strftime("%Y-%m-%d %H:%M:%S")
    append_csv(movies_path, MOVIE_COLUMNS, movies)


def record_weather_if_due(now_utc):
    """Save weather at most once per UTC hour."""
    path = monthly_path("weather", now_utc)
    rows = read_csv(path)
    this_hour = now_utc.strftime("%Y-%m-%d %H")
    if rows and rows[-1]["polled_at_utc"][:13] == this_hour:
        return
    weather = fetch_weather()
    weather["polled_at_utc"] = now_utc.strftime("%Y-%m-%d %H:%M:%S")
    append_csv(path, WEATHER_COLUMNS, [weather])


# ---------------------------------------------------------------- viewer page

def to_local(utc_text, tz):
    """'2026-09-24 21:30:05' (UTC) -> datetime in the theater's time zone."""
    parsed = datetime.datetime.strptime(utc_text, "%Y-%m-%d %H:%M:%S")
    return parsed.replace(tzinfo=datetime.timezone.utc).astimezone(tz)


def nice_time(starts_at):
    """'2026-09-24 19:05' -> '7:05 PM'"""
    parsed = datetime.datetime.strptime(starts_at, "%Y-%m-%d %H:%M")
    return parsed.strftime("%I:%M %p").lstrip("0")


def nice_day(day_text):
    """'2026-09-24' -> 'Thu Sep 24'"""
    parsed = datetime.datetime.strptime(day_text, "%Y-%m-%d")
    return parsed.strftime("%a %b ") + str(parsed.day)


def table(headers, rows):
    """Plain HTML table. rows is a list of lists; everything is escaped."""
    out = ["<table><tr>"]
    out += ["<th>%s</th>" % html.escape(h) for h in headers]
    out.append("</tr>")
    for row in rows:
        out.append("<tr>" + "".join("<td>%s</td>" % html.escape(str(c)) for c in row) + "</tr>")
    out.append("</table>")
    return "\n".join(out)


AD_MINUTES = 10           # trailers/ads before every feature
CREDITS_MINUTES = 8       # rough end-credits length; people start leaving here
PIXELS_PER_MINUTE = 1.5
DEFAULT_RUNTIME = 120     # used when a movie's runtime is unknown
HEADER_PX = 34            # room for screen names above the chart


def build_timeline(rows, titles, runtimes, seats, now_local, private=(), forecasts=None):
    """
    One column per screen. Each show is a box: top = start time,
    height = ads + runtime. The shaded part of the box grows left to right
    with the percent of seats sold. Showtime keys in `private` are drawn as
    gray PRIVATE boxes (the room is in use, but it isn't box office).
    `forecasts` (showtime_key -> frozen predicted final tickets) splits the shading:
    green = predicted and sold, yellow = predicted but not sold (yet), blue = sold beyond
    the prediction. Shows without a forecast keep the plain blue fill.
    """
    forecasts = forecasts or {}
    if not rows:
        return "<p>No shows today.</p>"

    screens = [name for name in seats]
    for r in rows:
        if r["screen_name"] not in screens:
            screens.append(r["screen_name"])

    # Work out each show's end time first.
    shows = []
    for r in rows:
        runtime = runtimes.get(r["movie_id"])
        guessed = runtime is None
        if guessed:
            runtime = DEFAULT_RUNTIME
        start = datetime.datetime.strptime(r["starts_at"], "%Y-%m-%d %H:%M")
        end = start + datetime.timedelta(minutes=AD_MINUTES + runtime)
        shows.append({"row": r, "start": start, "end": end, "runtime": runtime, "guessed": guessed})

    # The chart covers whole hours from the first start to the last end.
    first = min(s["start"] for s in shows).replace(minute=0)
    last = max(s["end"] for s in shows)
    if last.minute:
        last = last.replace(minute=0) + datetime.timedelta(hours=1)
    total_minutes = (last - first).total_seconds() / 60
    height = total_minutes * PIXELS_PER_MINUTE
    column_count = len(screens)

    def column_style(index):
        return ("left: calc(44px + (100%% - 44px) * %d / %d); width: calc((100%% - 44px) / %d - 4px);"
                % (index, column_count, column_count))

    out = ['<div class="timeline" style="height: %dpx;">' % (height + HEADER_PX)]

    # Screen names across the top.
    for i, name in enumerate(screens):
        label = html.escape(name.replace("Screen ", "#"))
        if name in seats:
            label += "<br><small>%d seats</small>" % seats[name]
        out.append('<div class="colhead" style="%s">%s</div>' % (column_style(i), label))

    # Hour lines.
    hour = first
    while hour <= last:
        top = HEADER_PX + (hour - first).total_seconds() / 60 * PIXELS_PER_MINUTE
        out.append('<div class="hourline" style="top: %dpx;"><span>%s</span></div>'
                   % (top, hour.strftime("%I %p").lstrip("0")))
        hour += datetime.timedelta(hours=1)

    # Show boxes, plus the gap to the next show on the same screen.
    for i, name in enumerate(screens):
        column_shows = sorted([s for s in shows if s["row"]["screen_name"] == name], key=lambda s: s["start"])
        for n, s in enumerate(column_shows):
            r = s["row"]
            top = HEADER_PX + (s["start"] - first).total_seconds() / 60 * PIXELS_PER_MINUTE
            box_height = (s["end"] - s["start"]).total_seconds() / 60 * PIXELS_PER_MINUTE
            pct = int(r["last_pct"]) if r["last_pct"] not in ("", None) else 0
            pct = max(0, min(pct, 100))
            capacity = seats.get(name)
            if capacity:
                count = "%d/%d" % (round(pct * capacity / 100), capacity)
            else:
                count = "%d%%" % pct

            classes = ["show"]
            if r["showtime_key"] in private:
                classes.append("private")
            elif pct == 0:
                classes.append("empty")
            elif pct >= 100:
                classes.append("soldout")
            if s["end"] <= now_local.replace(tzinfo=None):
                classes.append("done")

            if r["showtime_key"] in private:
                status = "PRIVATE"
            elif pct >= 100:
                status = "SOLD OUT"
            else:
                status = count
            ends = s["end"].strftime("%I:%M").lstrip("0")
            credits_start = s["end"] - datetime.timedelta(minutes=CREDITS_MINUTES)
            out_time = credits_start.strftime("%I:%M").lstrip("0")
            if s["guessed"]:
                ends += "?"
                out_time += "?"
            tooltip = "%s, %s, %d%% sold" % (titles.get(r["movie_id"], ""), nice_time(r["starts_at"]), pct)
            fill = '<div class="fill" style="top: %dpx; width: %d%%;"></div>' % (AD_MINUTES * PIXELS_PER_MINUTE, pct)
            predicted = forecasts.get(r["showtime_key"])
            if predicted is not None and capacity and r["showtime_key"] not in private:
                fill, tooltip = forecast_fill(predicted, pct, capacity, titles.get(r["movie_id"], ""), nice_time(r["starts_at"]))
            corner = ""
            if predicted is not None and r["showtime_key"] not in private:
                corner = '<div class="pred">%d</div>' % predicted
            out.append(
                '<div class="%s" style="%s top: %dpx; height: %dpx;" title="%s">'
                '<div class="ads" style="height: %dpx;"></div>'
                '%s'
                '<div class="credits" style="height: %dpx;"></div>'
                '<div class="label"><b>%s</b><div class="title">%s</div><span class="count">%s</span><br>'
                '<small>out ~%s, ends %s</small></div>'
                '</div>'
                % (" ".join(classes), column_style(i), top, box_height,
                   html.escape(tooltip),
                   AD_MINUTES * PIXELS_PER_MINUTE,
                   fill + corner,
                   CREDITS_MINUTES * PIXELS_PER_MINUTE,
                   nice_time(r["starts_at"]), html.escape(titles.get(r["movie_id"], r["movie_id"])),
                   status, out_time, ends))

            # Gap until the next show in this screen (cleaning/changeover time).
            if n + 1 < len(column_shows):
                following = column_shows[n + 1]
                gap = (following["start"] - s["end"]).total_seconds() / 60
                gap_top = top + box_height
                gap_class = "gap tight" if gap < 15 else "gap"
                out.append('<div class="%s" style="%s top: %dpx;">%s</div>'
                           % (gap_class, column_style(i), gap_top,
                              ("%d min gap" % gap) if gap >= 0 else ("overlaps %d min" % -gap)))

    # "Now" line, if now is inside the chart.
    now_naive = now_local.replace(tzinfo=None, second=0, microsecond=0)
    if first <= now_naive <= last:
        top = HEADER_PX + (now_naive - first).total_seconds() / 60 * PIXELS_PER_MINUTE
        out.append('<div class="nowline" style="top: %dpx;"><span>%s</span></div>'
                   % (top, now_naive.strftime("%I:%M").lstrip("0")))

    out.append("</div>")
    return "\n".join(out)


def forecast_fill(predicted, pct, capacity, title, time_text):
    """
    The three-color shading for a show with a frozen forecast. Widths are shares of the room:
    green  = min(predicted, sold), from the left edge
    yellow = predicted beyond what has sold (so far, or in the end if over-predicted)
    blue   = sold beyond what was predicted
    Returns (html, tooltip text).
    """
    top = AD_MINUTES * PIXELS_PER_MINUTE
    sold = round(pct * capacity / 100.0)
    predicted = min(int(predicted), capacity)
    green = min(predicted, sold) * 100.0 / capacity
    parts = ['<div class="fill hit" style="top: %dpx; left: 0; width: %.1f%%;"></div>' % (top, green)]
    if predicted > sold:
        parts.append('<div class="fill over" style="top: %dpx; left: %.1f%%; width: %.1f%%;"></div>'
                     % (top, green, (predicted - sold) * 100.0 / capacity))
    elif sold > predicted:
        parts.append('<div class="fill" style="top: %dpx; left: %.1f%%; width: %.1f%%;"></div>'
                     % (top, green, (sold - predicted) * 100.0 / capacity))
    tooltip = "%s, %s: predicted %d, sold %d (of %d seats)" % (title, time_text, predicted, sold, capacity)
    return "".join(parts), tooltip


# Colorblind-friendly (Okabe-Ito) plus a few extras. (background, text color)
FILM_COLORS = [("#E69F00", "#000"), ("#56B4E9", "#000"), ("#009E73", "#fff"), ("#F0E442", "#000"),
               ("#0072B2", "#fff"), ("#D55E00", "#fff"), ("#CC79A7", "#000"), ("#000000", "#fff"),
               ("#999999", "#000"), ("#8C564B", "#fff")]
DISTRIBUTION_DAYS_BACK = 7
DISTRIBUTION_DAYS_AHEAD = 7
DISTRIBUTION_HEIGHT_PX = 200


def build_distribution(showtimes, movies, today, seats=None):
    """
    One stacked bar per day. Bar height = number of showtimes that day,
    split into one colored segment per film.
    If `seats` (screen_name -> seat count) is given, each showtime counts as
    its screen's seats instead of 1, so bars show seats offered per day.
    """
    titles = {movie["movie_id"]: movie["title"] for movie in movies}

    today_date = datetime.datetime.strptime(today, "%Y-%m-%d").date()
    days = [(today_date + datetime.timedelta(days=d)).isoformat()
            for d in range(-DISTRIBUTION_DAYS_BACK, DISTRIBUTION_DAYS_AHEAD + 1)]

    # counts[day][movie_id] = number of showtimes (or seats offered, if seats given)
    counts = {day: {} for day in days}
    for r in showtimes:
        day = r["starts_at"][:10]
        if day in counts:
            amount = 1 if seats is None else seats.get(r["screen_name"], 0)
            counts[day][r["movie_id"]] = counts[day].get(r["movie_id"], 0) + amount

    # Colors go only to films in this chart, in the order the recorder first saw them
    # (their row order in movies.csv). Colors only repeat past 10 films in 15 days.
    in_chart = set(movie_id for c in counts.values() for movie_id in c)
    colors = {}
    for movie in movies:
        if movie["movie_id"] in in_chart:
            colors[movie["movie_id"]] = FILM_COLORS[len(colors) % len(FILM_COLORS)]

    biggest_day = max([sum(c.values()) for c in counts.values()] + [1])
    px_per_show = DISTRIBUTION_HEIGHT_PX / biggest_day

    # Same stacking order in every bar: films with the most showtimes overall at the bottom.
    totals = {}
    for c in counts.values():
        for movie_id, n in c.items():
            totals[movie_id] = totals.get(movie_id, 0) + n
    order = sorted(totals, key=lambda m: (-totals[m], titles.get(m, m)))

    out = ['<div class="dist" style="height: %dpx;">' % (DISTRIBUTION_HEIGHT_PX + 40)]
    for day in days:
        day_total = sum(counts[day].values())
        bar_class = "bar today" if day == today else "bar"
        out.append('<div class="daycol">')
        out.append('<div class="daytotal">%s</div>' % (day_total if day_total else ""))
        out.append('<div class="%s">' % bar_class)
        for movie_id in reversed(order):  # top of the bar first
            n = counts[day].get(movie_id, 0)
            if not n:
                continue
            background, text = colors.get(movie_id, ("#ccc", "#000"))
            height = n * px_per_show
            number = str(n) if height >= 12 else ""
            out.append('<div class="seg" style="height: %dpx; background: %s; color: %s;" title="%s: %d">%s</div>'
                       % (height, background, text, html.escape(titles.get(movie_id, movie_id)), n, number))
        out.append('</div>')
        label = nice_day(day).split(" ")  # ['Mon', 'Sep', '28']
        out.append('<div class="daylabel">%s<br>%s</div>' % (label[0], label[2]))
        out.append('</div>')
    out.append('</div>')

    legend = []
    for movie_id in order:
        background, text = colors.get(movie_id, ("#ccc", "#000"))
        legend.append('<span class="swatch" style="background: %s;"></span> %s (%d)'
                      % (background, html.escape(titles.get(movie_id, movie_id)), totals[movie_id]))
    out.append('<div class="legend">%s</div>' % "<br>".join(legend))
    if seats is None:
        meaning = "Number in each color = showtimes that day."
    else:
        meaning = ("Number in each color = seats offered that day (each showtime counts as the "
                   "number of seats in its screen). Legend totals are seats.")
    out.append('<div class="legend">%s Past days only go back to when recording began; '
               'future days only show what Landmark has posted so far.</div>' % meaning)
    return "\n".join(out)


FLOW_WIDTH = 1000   # SVG drawing units; the chart stretches to the page width
FLOW_HEIGHT = 320
FLOW_LEFT, FLOW_RIGHT, FLOW_TOP, FLOW_BOTTOM = 16, 16, 20, 36   # margins for labels


def smooth_line(points):
    """SVG curve segments through (x, y) points: a gentle S-bend between each pair of days."""
    parts = []
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        middle = (x0 + x1) / 2
        parts.append("C %.1f,%.1f %.1f,%.1f %.1f,%.1f" % (middle, y0, middle, y1, x1, y1))
    return " ".join(parts)


def band_path(top_points, bottom_points):
    """Closed SVG shape: along the top edge left to right, then back along the bottom edge."""
    bottom_points = bottom_points[::-1]
    return ("M %.1f,%.1f %s L %.1f,%.1f %s Z"
            % (top_points[0][0], top_points[0][1], smooth_line(top_points),
               bottom_points[0][0], bottom_points[0][1], smooth_line(bottom_points)))


def build_share_flow(showtimes, movies, today, seats, absolute=False, show_sold=False):
    """
    Smooth 100% stacked area chart, drawn as inline SVG (no JavaScript).
    Each day the full height = 100% of that day's seats; each film's band
    is its share of them. Bands keep the same order every day (biggest over
    the whole window on top) so they can connect from day to day.
    If `absolute` is True, bands are drawn in seats instead: the busiest day
    fills the full height and lighter days are shorter, on a common baseline.
    If `show_sold` is True, each band is faded, with a solid part at its
    bottom for the seats sold (same scale as the band).
    """
    titles = {movie["movie_id"]: movie["title"] for movie in movies}

    today_date = datetime.datetime.strptime(today, "%Y-%m-%d").date()
    window = [(today_date + datetime.timedelta(days=d)).isoformat()
              for d in range(-DISTRIBUTION_DAYS_BACK, DISTRIBUTION_DAYS_AHEAD + 1)]

    # counts[day][movie_id] = seats offered (each showtime counts as its screen's seats)
    counts = {day: {} for day in window}
    for r in showtimes:
        day = r["starts_at"][:10]
        if day in counts:
            counts[day][r["movie_id"]] = counts[day].get(r["movie_id"], 0) + seats.get(r["screen_name"], 0)

    # sold[day][movie_id] = seats sold (latest % sold x screen seats). Final for past days,
    # sold so far for today and future days.
    sold = {day: {} for day in window}
    for r in showtimes:
        day = r["starts_at"][:10]
        if day in sold and r["last_pct"] != "":
            seats_sold = int(r["last_pct"]) * seats.get(r["screen_name"], 0) / 100.0
            sold[day][r["movie_id"]] = sold[day].get(r["movie_id"], 0) + seats_sold

    # Same color rule as build_distribution, so both charts match.
    in_chart = set(movie_id for c in counts.values() for movie_id in c)
    colors = {}
    for movie in movies:
        if movie["movie_id"] in in_chart:
            colors[movie["movie_id"]] = FILM_COLORS[len(colors) % len(FILM_COLORS)]

    # Only days that have something recorded or posted.
    days = [day for day in window if sum(counts[day].values()) > 0]
    if len(days) < 2:
        return "<p>Not enough days with showtimes yet.</p>"

    totals = {}
    for day in days:
        for movie_id, n in counts[day].items():
            totals[movie_id] = totals.get(movie_id, 0) + n
    order = sorted(totals, key=lambda m: (-totals[m], titles.get(m, m)))  # biggest first = top band

    plot_width = FLOW_WIDTH - FLOW_LEFT - FLOW_RIGHT
    plot_height = FLOW_HEIGHT - FLOW_TOP - FLOW_BOTTOM
    xs = [FLOW_LEFT + i * plot_width / (len(days) - 1) for i in range(len(days))]

    # For each film and day: the y of the top and bottom of its band.
    # pixels_per_seat makes each day fill the height (share), or makes the busiest day fill it (absolute).
    busiest_day = float(max(sum(counts[day].values()) for day in days))
    tops = {movie_id: [] for movie_id in order}
    bottoms = {movie_id: [] for movie_id in order}
    stack_tops = []
    scales = []   # pixels_per_seat for each day
    for day in days:
        day_total = float(sum(counts[day].values()))
        pixels_per_seat = plot_height / (busiest_day if absolute else day_total)
        scales.append(pixels_per_seat)
        y = FLOW_TOP + plot_height - day_total * pixels_per_seat   # top of this day's stack
        stack_tops.append(y)
        for movie_id in order:
            tops[movie_id].append(y)
            y += counts[day].get(movie_id, 0) * pixels_per_seat
            bottoms[movie_id].append(y)

    out = ['<div style="overflow-x: auto;">',
           '<svg viewBox="0 0 %d %d" width="100%%" style="min-width: 700px; max-width: 1100px; display: block;" '
           'font-family="sans-serif">' % (FLOW_WIDTH, FLOW_HEIGHT)]

    # 1. One filled shape per film (faded when showing sold seats, so the sold part stands out).
    band_opacity = 0.35 if show_sold else 1
    for movie_id in order:
        background, text = colors.get(movie_id, ("#ccc", "#000"))
        path = band_path(list(zip(xs, tops[movie_id])), list(zip(xs, bottoms[movie_id])))
        out.append('<path d="%s" fill="%s" fill-opacity="%s"><title>%s</title></path>'
                   % (path, background, band_opacity, html.escape(titles.get(movie_id, movie_id))))

    # 2. Solid part at the bottom of each band = seats sold.
    if show_sold:
        for movie_id in order:
            background, text = colors.get(movie_id, ("#ccc", "#000"))
            sold_tops = []
            for i, day in enumerate(days):
                seats_sold = min(sold[day].get(movie_id, 0), counts[day].get(movie_id, 0))
                sold_tops.append(bottoms[movie_id][i] - seats_sold * scales[i])
            path = band_path(list(zip(xs, sold_tops)), list(zip(xs, bottoms[movie_id])))
            out.append('<path d="%s" fill="%s"><title>%s: seats sold</title></path>'
                       % (path, background, html.escape(titles.get(movie_id, movie_id))))

    # 3. Thin white outlines between films, drawn last so they stay visible.
    for movie_id in order:
        path = band_path(list(zip(xs, tops[movie_id])), list(zip(xs, bottoms[movie_id])))
        out.append('<path d="%s" fill="none" stroke="#fff" stroke-width="0.6"/>' % path)

    # Labels where a band is thick enough to hold one: seats offered (absolute) or % share.
    for movie_id in order:
        background, text = colors.get(movie_id, ("#ccc", "#000"))
        for i, day in enumerate(days):
            thickness = bottoms[movie_id][i] - tops[movie_id][i]
            if thickness < 15:
                continue
            anchor = "start" if i == 0 else ("end" if i == len(days) - 1 else "middle")
            y = (tops[movie_id][i] + bottoms[movie_id][i]) / 2
            if absolute:
                label = "%d" % counts[day].get(movie_id, 0)
            else:
                label = "%d%%" % round(100.0 * counts[day].get(movie_id, 0) / sum(counts[day].values()))
            if show_sold:
                # Black text with a white halo, readable on both the faded and solid parts.
                style = 'fill="#000" stroke="#fff" stroke-width="3" paint-order="stroke"'
            else:
                style = 'fill="%s"' % text
            out.append('<text x="%.1f" y="%.1f" font-size="12" %s text-anchor="%s" dominant-baseline="middle">%s</text>'
                       % (xs[i], y, style, anchor, label))

    # Day labels underneath, total seats above, and a line at today.
    for i, day in enumerate(days):
        anchor = "start" if i == 0 else ("end" if i == len(days) - 1 else "middle")
        weekday, month, day_number = nice_day(day).split(" ")
        bottom = FLOW_HEIGHT - FLOW_BOTTOM
        out.append('<text x="%.1f" y="%.1f" font-size="12" fill="#444" text-anchor="%s">%s</text>'
                   % (xs[i], bottom + 14, anchor, weekday))
        out.append('<text x="%.1f" y="%.1f" font-size="12" fill="#444" text-anchor="%s">%s</text>'
                   % (xs[i], bottom + 28, anchor, day_number))
        if show_sold:
            day_label = "%d/%d" % (round(sum(sold[day].values())), sum(counts[day].values()))
        else:
            day_label = "%d" % sum(counts[day].values())
        out.append('<text x="%.1f" y="%.1f" font-size="11" fill="#888" text-anchor="%s">%s</text>'
                   % (xs[i], stack_tops[i] - 6, anchor, day_label))
        if day == today:
            out.append('<line x1="%.1f" y1="%d" x2="%.1f" y2="%d" stroke="#000" stroke-width="1.5" stroke-dasharray="3,2"/>'
                       % (xs[i], FLOW_TOP, xs[i], FLOW_HEIGHT - FLOW_BOTTOM))
    out.append("</svg></div>")

    grand_total = float(sum(totals.values()))
    legend = []
    for movie_id in order:
        background, text = colors.get(movie_id, ("#ccc", "#000"))
        if absolute:
            amount = "%d seats" % totals[movie_id]
        else:
            amount = "%d%% of seats offered" % round(100 * totals[movie_id] / grand_total)
        if show_sold:
            film_sold = sum(sold[day].get(movie_id, 0) for day in days)
            amount += ", %d%% full" % round(100.0 * film_sold / totals[movie_id])
        legend.append('<span class="swatch" style="background: %s;"></span> %s (%s)'
                      % (background, html.escape(titles.get(movie_id, movie_id)), amount))
    out.append('<div class="legend">%s</div>' % "<br>".join(legend))
    if absolute:
        meaning = ('Height = seats offered: the busiest day fills the chart, lighter days are shorter. '
                   'Each band = that film\'s seats that day (number inside). ')
    else:
        meaning = 'Full height each day = 100% of that day\'s seats; each band = that film\'s share. '
    if show_sold:
        meaning += ('Solid = seats sold, faded = seats not sold (for today and future days: not sold yet). '
                    'Number above each day = seats sold / seats offered. ')
    else:
        meaning += 'Number above each day = total seats offered. '
    out.append('<div class="legend">' + meaning +
               'Bands stay in the same order every day (biggest overall on top) so they can flow from day to day. '
               'Dashed line = today. Days with nothing recorded or posted yet are left out.</div>')
    return "\n".join(out)


def find_private_screenings(showtimes, tz):
    """
    Showtime keys that look like private rentals or blocked (closed) shows
    rather than public ticket sales. Each showtime's sales history is checked
    for 4 warning signs; 2 or more = private.

      1. Big jump:        half the room or more filled in one 15-minute step, and it
                          stayed 45+ minutes (an abandoned checkout hold clears in minutes)
      2. Full early:      90%+ full a day or more before showtime
      3. Full on arrival: already 90%+ the first time the recorder saw it
      4. Lonely:          none of the same film's other shows that day is at 50%+

    The data files are not changed; this is re-checked every time the page is built.
    """
    # Sales history: showtime_key -> [(polled_at_utc, pct), ...], oldest first.
    history = {}
    folder = os.path.join(DATA_DIR, "snapshots")
    if os.path.isdir(folder):
        for name in sorted(os.listdir(folder)):   # monthly files, so name order = time order
            for row in read_csv(os.path.join(folder, name)):
                history.setdefault(row["showtime_key"], []).append((row["polled_at_utc"], int(row["occupancy_pct"])))

    # The same film's showtimes on the same day, for the "lonely" check.
    film_day = {}
    for r in showtimes:
        film_day.setdefault((r["movie_id"], r["starts_at"][:10]), []).append(r)

    private = set()
    for r in showtimes:
        readings = history.get(r["showtime_key"])
        if not readings:
            continue

        big_jump = False
        previous = 0   # the first reading counts as a jump from 0
        for i, (polled_at, pct) in enumerate(readings):
            if pct - previous >= 50:
                if i + 1 == len(readings):
                    big_jump = True   # it never changed again
                else:
                    jumped = datetime.datetime.strptime(polled_at, "%Y-%m-%d %H:%M:%S")
                    changed = datetime.datetime.strptime(readings[i + 1][0], "%Y-%m-%d %H:%M:%S")
                    if (changed - jumped).total_seconds() >= 45 * 60:
                        big_jump = True
            previous = pct

        start = datetime.datetime.strptime(r["starts_at"], "%Y-%m-%d %H:%M").replace(tzinfo=tz)
        day_before = (start - datetime.timedelta(hours=24)).astimezone(datetime.timezone.utc)
        day_before_text = day_before.strftime("%Y-%m-%d %H:%M:%S")   # same format as polled_at_utc
        full_early = any(pct >= 90 and polled_at <= day_before_text for polled_at, pct in readings)

        full_on_arrival = readings[0][1] >= 90

        others = [o for o in film_day[(r["movie_id"], r["starts_at"][:10])] if o is not r]
        lonely = not any(o["last_pct"] != "" and int(o["last_pct"]) >= 50 for o in others)

        signs = [big_jump, full_early, full_on_arrival, lonely].count(True)
        if signs >= 2:
            private.add(r["showtime_key"])
    return private


def build_page(now_utc, tz):
    now_local = now_utc.astimezone(tz)
    today = now_local.strftime("%Y-%m-%d")
    week_end = (now_local + datetime.timedelta(days=7)).strftime("%Y-%m-%d")

    showtimes = [r for r in read_csv(os.path.join(DATA_DIR, "showtimes.csv")) if not r["removed_utc"]]
    movies = read_csv(os.path.join(DATA_DIR, "movies.csv"))
    titles = {r["movie_id"]: r["title"] for r in movies}
    runtimes = {r["movie_id"]: int(r["runtime_minutes"]) for r in movies if r["runtime_minutes"].isdigit()}
    seats ={r["screen_name"]: int(r["seats"]) for r in read_csv(os.path.join(DATA_DIR, "screens.csv"))}

    # Private rentals and blocked shows aren't box office. They stay on today's timeline
    # (marked PRIVATE, since the room is in use) and are left out of everything else.
    private = find_private_screenings(showtimes, tz)
    timeline_rows = sorted([r for r in showtimes if r["starts_at"][:10] == today], key=lambda r: r["starts_at"])
    showtimes = [r for r in showtimes if r["showtime_key"] not in private]

    def people(row):
        if row["last_pct"] == "" or row["screen_name"] not in seats:
            return ""
        return round(int(row["last_pct"]) * seats[row["screen_name"]] / 100)

    # 1. Health: this month's and last month's poll logs, last 24 hours.
    last_month_utc = now_utc.replace(day=1) - datetime.timedelta(days=1)
    polls = read_csv(monthly_path("polls", last_month_utc)) + read_csv(monthly_path("polls", now_utc))
    day_ago = now_utc - datetime.timedelta(hours=24)
    recent = [p for p in polls if to_local(p["polled_at_utc"], datetime.timezone.utc) >= day_ago]
    ok_runs = [p for p in recent if p["ok"] == "1"]
    failed_runs = [p for p in recent if p["ok"] != "1"]
    gaps = []
    for earlier, later in zip(recent, recent[1:]):
        a = to_local(earlier["polled_at_utc"], tz)
        b = to_local(later["polled_at_utc"], tz)
        if (b - a).total_seconds() > 45 * 60:
            gaps.append("%s to %s" % (a.strftime("%a %I:%M %p"), b.strftime("%a %I:%M %p")))

    health = ["<p>Page built %s.</p>" % html.escape(now_local.strftime("%a %b %d, %I:%M %p %Z"))]
    health.append("<p>Last 24 hours: %d successful runs, %d failed.</p>" % (len(ok_runs), len(failed_runs)))
    if failed_runs:
        health.append("<p class='bad'>Latest error: %s</p>" % html.escape(failed_runs[-1]["error"][:300]))
    if gaps:
        health.append("<p class='bad'>Gaps over 45 minutes: %s</p>" % html.escape("; ".join(gaps)))

    # 2. Today
    today_rows = sorted([r for r in showtimes if r["starts_at"][:10] == today], key=lambda r: r["starts_at"])
    today_table = table(
        ["Time", "Screen", "Movie", "% sold", "~People"],
        [[nice_time(r["starts_at"]), r["screen_name"].replace("Screen ", ""),
          titles.get(r["movie_id"], r["movie_id"]), r["last_pct"], people(r)] for r in today_rows])
    today_total = sum(people(r) or 0 for r in today_rows)

    # 3. Next 7 days, only shows with sales, best-selling first
    week_rows = [r for r in showtimes if today < r["starts_at"][:10] <= week_end
                 and r["last_pct"] not in ("", "0")]
    week_rows.sort(key=lambda r: -int(r["last_pct"]))
    week_table = table(
        ["Day", "Time", "Screen", "Movie", "% sold", "~People"],
        [[nice_day(r["starts_at"][:10]), nice_time(r["starts_at"]), r["screen_name"].replace("Screen ", ""),
          titles.get(r["movie_id"], r["movie_id"]), r["last_pct"], people(r)] for r in week_rows])

    # 4. Coming up: movies whose first recorded showtime is after today
    first_day = {}
    for r in showtimes:
        day = r["starts_at"][:10]
        if r["movie_id"] not in first_day or day < first_day[r["movie_id"]]:
            first_day[r["movie_id"]] = day
    upcoming = sorted((day, titles.get(mid, mid)) for mid, day in first_day.items() if day > today)
    upcoming_table = table(["First show", "Movie"], [[nice_day(day), title] for day, title in upcoming])


    # The forecast is an extra: if anything about it fails, the page falls back to plain blue fills.
    try:
        forecasts = model.today_forecasts(DATA_DIR, today)
        accuracy = build_accuracy(model.accuracy_summary(DATA_DIR, today))
    except Exception:
        traceback.print_exc()
        forecasts, accuracy = {}, "<p>Forecast not available.</p>"
    timeline = build_timeline(timeline_rows, titles, runtimes, seats, now_local, private, forecasts)
    today_heading = "Today: about %d tickets sold across all shows" % today_total
    predicted_today = [forecasts[r["showtime_key"]] for r in today_rows if r["showtime_key"] in forecasts]
    if predicted_today:
        today_heading += ", %d predicted" % sum(predicted_today)
    distribution = build_share_flow(showtimes, movies, today, seats, show_sold=True)
    seat_distribution = build_share_flow(showtimes, movies, today, seats, absolute=True)

    page = """<!DOCTYPE html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Closter Recorder</title>
<style>
body { font-family: sans-serif; margin: 16px; }
table { border-collapse: collapse; margin-bottom: 8px; }
th, td { border: 1px solid #ccc; padding: 4px 8px; text-align: left; }
th { background: #eee; }
.bad { color: #b00; font-weight: bold; }

/* Two columns on a wide screen, stacked on a phone. */
.layout { display: flex; flex-wrap: wrap; gap: 24px; align-items: flex-start; }
.left { flex: 1 1 300px; max-width: 760px; min-width: 0; }
.right { flex: 1 1 300px; min-width: 0; overflow-x: auto; }

/* Timeline */
.timeline { position: relative; font-size: 12px; }
.colhead { position: absolute; top: 0; height: 30px; text-align: center; font-weight: bold; line-height: 1.1; }
.colhead small { font-weight: normal; color: #666; }
.hourline { position: absolute; left: 0; right: 0; border-top: 1px solid #e4e4e4; }
.hourline span { position: absolute; top: -8px; left: 0; color: #888; font-size: 11px; background: #fff; }
.show { position: absolute; box-sizing: border-box; border: 1px solid #333; background: #fff; overflow: hidden; }
.show .ads { position: absolute; top: 0; left: 0; right: 0;
             background: repeating-linear-gradient(45deg, #d6d6d6 0 3px, #fff 3px 6px); border-bottom: 1px solid #999; }
.show .fill { position: absolute; left: 0; bottom: 0; background: #8fa8e0; }
.show .fill.hit { background: #b5e2a8; }   /* predicted and sold */
.show .fill.over { background: #f7e78c; }  /* predicted, not sold (yet) */
.show .label { position: relative; padding: 16px 3px 2px 3px; line-height: 1.25; font-size: 11px; }
.show .title { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.show .count { font-size: 14px; font-weight: bold; }
.show .pred { position: absolute; top: 1px; left: 3px; z-index: 2; font-size: 11px; font-weight: bold;
              line-height: 12px; padding: 0 3px; background: #f7e78c; border: 1px solid #b8a43a; border-radius: 2px; }
.show.empty { border: 1px dashed #888; }
.show.soldout { border: 3px solid #1a2f6b; }
.show.soldout .fill { background: #5b7bd0; }
.show.soldout .fill.hit { background: #8fcf7e; }
.show.soldout .count { color: #1a2f6b; letter-spacing: 1px; }
.show.done { opacity: 0.45; }
.show.private { background: #e4e4e4; border: 1px solid #999; }
.show.private .fill { display: none; }
.show.private .count { color: #555; font-size: 11px; }
.gap { position: absolute; text-align: center; color: #666; font-size: 10px; }
.gap.tight { color: #b00; font-weight: bold; }
.nowline { position: absolute; left: 40px; right: 0; border-top: 2px solid #000; z-index: 5; }
.nowline span { position: absolute; top: -9px; left: -40px; background: #000; color: #fff; font-size: 11px; padding: 0 3px; }
.show .credits { position: absolute; left: 0; right: 0; bottom: 0; border-top: 1px dashed #777;
                 background: repeating-linear-gradient(-45deg, rgba(0,0,0,0.22) 0 3px, transparent 3px 6px); }
.legend { font-size: 12px; color: #444; margin: 4px 0 10px 0; }
.swatch { display: inline-block; width: 28px; height: 12px; border: 1px solid #333; vertical-align: middle; }

/* Film distribution */
.dist { display: flex; gap: 3px; align-items: flex-end; margin-top: 8px; }
.daycol { flex: 1 1 0; min-width: 0; display: flex; flex-direction: column; justify-content: flex-end; height: 100%%; }
.daytotal { text-align: center; font-size: 10px; color: #444; }
.bar { display: flex; flex-direction: column; }
.bar.today { outline: 2px solid #000; outline-offset: 1px; }
.seg { font-size: 10px; text-align: center; overflow: hidden; line-height: 12px; border-top: 1px solid #fff; box-sizing: border-box; }
.daylabel { text-align: center; font-size: 10px; color: #444; margin-top: 3px; line-height: 1.1; height: 24px; }
</style></head><body>
<h1>Landmark Closter Plaza</h1>
<div class="layout">
<div class="left">
<h2>Today by screen (%s)</h2>
<div class="legend">
<span class="swatch" style="background: repeating-linear-gradient(45deg, #d6d6d6 0 3px, #fff 3px 6px);"></span> %d min ads &nbsp;
<span class="swatch" style="background: linear-gradient(90deg, #8fa8e0 40%%, #fff 40%%);"></span> shaded width = seats sold &nbsp;
<span class="swatch" style="background: #b5e2a8;"></span> predicted and sold &nbsp;
<span class="swatch" style="background: #f7e78c;"></span> predicted, not sold (yet) &nbsp;
<span class="swatch" style="background: #8fa8e0;"></span> sold beyond the prediction (or no prediction) &nbsp;
<span class="swatch" style="border: 1px dashed #888;"></span> nothing sold &nbsp;
<span class="swatch" style="border: 3px solid #1a2f6b; background: #5b7bd0;"></span> sold out &nbsp;
<span class="swatch" style="background: #e4e4e4; border: 1px solid #999;"></span> private, not counted &nbsp;
<span class="swatch" style="background: repeating-linear-gradient(-45deg, rgba(0,0,0,0.22) 0 3px, #fff 3px 6px);"></span> ~%d min credits<br>
Box height = ads + runtime. "Out" = credits start, when people leave. Red gap = under 15 minutes to turn the room over.
Predictions are made once at 6 AM (or when a show is first posted) and never change, so the colors show how they did.
<span class="swatch" style="width: auto; height: auto; padding: 0 3px; background: #f7e78c; border-color: #b8a43a; font-weight: bold; font-size: 11px; line-height: 12px;">9</span> top-left number = predicted tickets.
</div>
%s
</div>
<div class="right">
<h2>Recorder health</h2>
%s
<h2>Forecast accuracy</h2>
%s
<h2>%s</h2>
%s
<h2>Next 7 days: shows with sales</h2>
%s
<h2>Coming up: first showtimes of new movies</h2>
%s
<p>~People = %% sold x seats in that screen. Data: landmarktheatres.com, recorded every ~15 minutes.</p>
</div>
</div>
<h2>Film distribution: seats offered per day</h2>
%s
<h2>Film distribution: share of each day's seats</h2>
%s
</body></html>
""" % (html.escape(nice_day(today)), AD_MINUTES, CREDITS_MINUTES, timeline,
       "\n".join(health), accuracy, html.escape(today_heading), today_table, week_table, upcoming_table,
       seat_distribution, distribution)

    os.makedirs(DOCS_DIR, exist_ok=True)
    with open(os.path.join(DOCS_DIR, "index.html"), "w", encoding="utf-8") as f:
        f.write(page)


def run_forecast(now_utc, tz):
    """Refit and freeze forecasts on the daily run; freeze newly posted shows on any run (model.py)."""
    showtimes = [r for r in read_csv(os.path.join(DATA_DIR, "showtimes.csv")) if not r["removed_utc"]]
    model.daily_step(DATA_DIR, now_utc, tz, find_private_screenings(showtimes, tz))


def build_accuracy(summary):
    """The "Forecast accuracy" section: model vs. a naive weekday + time-band average."""
    rows, verdicts = [], []
    for label, shows, per_show, base_show, days, per_day, base_day in summary:
        if not shows:
            rows.append([label, "no finished forecasts yet", "", ""])
            continue
        rows.append([label, "%d shows, %d days" % (shows, days), "%.1f (baseline %.1f)" % (per_show, base_show),
                     "%.0f (baseline %.0f)" % (per_day, base_day)])
        verdicts.append("%s: the model is %s the baseline per show." % (label, "beating" if per_show < base_show else "NOT beating"))
    out = [table(["Window", "Scored", "Avg miss per show", "Avg miss per day"], rows)]
    out.append("<p>%s</p>" % html.escape(" ".join(verdicts) if verdicts else "Scores appear the day after the first frozen forecasts."))
    out.append("<p class='legend'>Miss = predicted minus actual final tickets, ignoring sign. Baseline = that weekday "
               "and time band's average. The model has only a few months of data, so it can't know about seasons yet; "
               "holidays and school days off come from data/calendar.csv.</p>")
    return "\n".join(out)


# ---------------------------------------------------------------- main

def main():
    tz = zoneinfo.ZoneInfo(THEATER_TZ)
    now_utc = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    now_local = now_utc.astimezone(tz)

    poll = {"polled_at_utc": now_utc.strftime("%Y-%m-%d %H:%M:%S"), "ok": "1", "error": "",
            "showtimes_seen": "", "snapshots_written": ""}
    try:
        seen, written = record_showtimes(now_utc, now_local)
        poll["showtimes_seen"] = seen
        poll["snapshots_written"] = written
        print("Showtimes seen: %d, sales changes recorded: %d" % (seen, written))
    except Exception as error:
        poll["ok"] = "0"
        poll["error"] = "showtimes: %s" % error
        traceback.print_exc()

    # Movies and weather are extras: if they fail, note it but keep going.
    for name, step in [("movies", lambda: record_new_movies(now_utc)),
                       ("weather", lambda: record_weather_if_due(now_utc)),
                       ("other theaters", lambda: other_theaters.record(now_utc, DATA_DIR)),
                       ("forecast", lambda: run_forecast(now_utc, tz))]:
        try:
            step()
        except Exception as error:
            poll["error"] = (poll["error"] + " | " if poll["error"] else "") + "%s: %s" % (name, error)
            traceback.print_exc()

    append_csv(monthly_path("polls", now_utc), POLL_COLUMNS, [poll])
    build_page(now_utc, tz)
    print("Done. ok=%s %s" % (poll["ok"], poll["error"]))


if __name__ == "__main__":
    main()
