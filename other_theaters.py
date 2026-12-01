"""
other_theaters.py

Records ticket sales at the other 25 Landmark theaters, for films that also play at
Closter Plaza. None of them is near Closter, so they say nothing about Closter's
own crowd. What they add is how each film is selling to Landmark audiences across
the country, a much bigger sample than Closter's five screens. The ticket forecast
can use that later (see README), once a few weeks have been recorded.

Each run makes ONE extra API call (all 25 theaters at once) and writes:
  data/other_theaters/showtimes.csv           one row per showtime ever posted (same columns as data/showtimes.csv)
  data/other_theaters/snapshots/YYYY-MM.csv   a row whenever a showtime's percent sold changes
Seat counts aren't known for these rooms, so they keep the percent sold only. The tags column
is left empty to keep the file small.
Only films already listed in data/movies.csv (i.e. ones Closter has posted) are kept,
which keeps the files small and every row useful.

Called from recorder.py's main(); if it fails, the error is logged and Closter's
recording carries on.
"""

import csv
import datetime
import json
import os
import zoneinfo

import requests

API_URL = "https://www.landmarktheatres.com/api/gatsby-source-boxofficeapi/schedule"
HEADERS = {"User-Agent": "ClosterRecorder/1.0 (personal project)"}
DAYS_AHEAD = 30

# Every Landmark theater listed on landmarktheatres.com (Nov 2026), except Closter Plaza (G01AA).
THEATERS = [
    ("X00TM", "Landmark Aquarius Theatre, Palo Alto", "America/Los_Angeles"),
    ("X0WLT", "Landmark Atlantic Plumbing Cinema", "America/New_York"),
    ("X06C1", "Landmark Bethesda Row Cinema", "America/New_York"),
    ("X05IO", "Landmark Century Centre Cinema, Chicago", "America/Chicago"),
    ("X00MT", "Landmark Crest Cinema Center, Shoreline", "America/Los_Angeles"),
    ("X00QV", "Landmark Del Mar Theatre, Santa Cruz", "America/Los_Angeles"),
    ("X0KAO", "Landmark Glendale 12, Indianapolis", "America/Indiana/Indianapolis"),
    ("X02KC", "Landmark Inwood Theatre, Dallas", "America/Chicago"),
    ("X019B", "Landmark Kendall Square Cinema, Cambridge", "America/New_York"),
    ("X07M6", "Landmark Keystone Art Cinema, Indianapolis", "America/Indiana/Indianapolis"),
    ("X01QW", "Landmark Lagoon Cinema, Minneapolis", "America/Chicago"),
    ("X02AK", "Landmark Mayan Theatre, Denver", "America/Denver"),
    ("X00QM", "Landmark Midtown Art Cinema, Atlanta", "America/New_York"),
    ("X00CW", "Landmark Nuart Theatre, West Los Angeles", "America/Los_Angeles"),
    ("X00U8", "Landmark Opera Plaza Cinema, San Francisco", "America/Los_Angeles"),
    ("X00Y7", "Landmark Piedmont Theatre, Oakland", "America/Los_Angeles"),
    ("X081D", "Landmark Ritz Five, Philadelphia", "America/New_York"),
    ("X03C1", "Landmark Scottsdale Quarter Theatre", "America/Phoenix"),
    ("G01SI", "Landmark Sunset Hollywood", "America/Los_Angeles"),
    ("G01CH", "Landmark Theatres Pasadena", "America/Los_Angeles"),
    ("X00D9", "Landmark Westwood, Los Angeles", "America/Los_Angeles"),
    ("G019L", "Landmark at Annapolis Harbour Center", "America/New_York"),
    ("X0JYT", "Landmark at The Glen, Glenview", "America/Chicago"),
    ("X0873", "The Landmark Greenwood Village", "America/Denver"),
    ("X0XDF", "The Landmark at Merrick Park, Coral Gables", "America/New_York"),
]

SHOWTIME_COLUMNS = ["showtime_key", "theater_id", "movie_id", "starts_at", "screen_name",
                    "tags", "first_seen_utc", "last_seen_utc", "removed_utc", "last_pct"]
SNAPSHOT_COLUMNS = ["showtime_key", "polled_at_utc", "occupancy_pct"]


def read_csv(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def write_csv(path, columns, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)
    os.replace(path + ".tmp", path)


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


def fetch_all(now_utc):
    """One API call for every theater. Returns a list of showtime dicts (all films)."""
    # Start from the earliest local date among the theaters (the West Coast), so a late
    # show out west still gets its last readings after midnight in the East.
    first_day = min(now_utc.astimezone(zoneinfo.ZoneInfo(tz)).date() for _, _, tz in THEATERS)
    params = [("from", first_day.isoformat() + "T00:00:00"),
              ("to", (first_day + datetime.timedelta(days=DAYS_AHEAD)).isoformat() + "T00:00:00")]
    params += [("theaters", json.dumps({"id": tid, "timeZone": tz}, separators=(",", ":"))) for tid, _, tz in THEATERS]
    response = requests.get(API_URL, params=params, headers=HEADERS, timeout=60)
    response.raise_for_status()
    data = response.json() or {}

    showtimes = []
    for theater_id, theater in data.items():
        for movie_id, days in (theater.get("schedule") or {}).items():
            for shows in days.values():
                for show in shows:
                    starts_at = show["startsAt"][:16].replace("T", " ")
                    screen_name = (show.get("screen") or {}).get("name") or "Unknown screen"
                    occupancy = (show.get("occupancy") or {}).get("rate")
                    showtimes.append({
                        "showtime_key": "|".join([theater_id, str(movie_id), starts_at, screen_name]),
                        "theater_id": theater_id, "movie_id": str(movie_id), "starts_at": starts_at,
                        "screen_name": screen_name, "tags": ",".join(show.get("tags") or []),
                        "pct": "" if occupancy is None else str(occupancy),
                    })
    return showtimes


def record(now_utc, data_dir):
    """Fetch, keep films Closter has posted, update showtimes.csv and snapshots. Returns (seen, written)."""
    folder = os.path.join(data_dir, "other_theaters")
    showtimes_path = os.path.join(folder, "showtimes.csv")
    stamp = now_utc.strftime("%Y-%m-%d %H:%M:%S")
    closter_films = set(r["movie_id"] for r in read_csv(os.path.join(data_dir, "movies.csv")))

    known = {row["showtime_key"]: row for row in read_csv(showtimes_path)}
    new_snapshots, seen = [], set()
    for show in fetch_all(now_utc):
        key = show["showtime_key"]
        if show["movie_id"] not in closter_films or key in seen:
            continue
        seen.add(key)
        row = known.get(key)
        if row is None:
            row = {c: show.get(c, "") for c in SHOWTIME_COLUMNS}
            row["tags"] = ""   # almost always the same; left out to keep the file small
            row.update({"first_seen_utc": stamp, "removed_utc": "", "last_pct": ""})
            known[key] = row
        row["last_seen_utc"] = stamp
        row["removed_utc"] = ""
        if show["pct"] != "" and show["pct"] != row["last_pct"]:
            new_snapshots.append({"showtime_key": key, "polled_at_utc": stamp, "occupancy_pct": show["pct"]})
            row["last_pct"] = show["pct"]

    # A future showtime that is no longer listed was cancelled or moved (in that theater's own time).
    zones = {tid: zoneinfo.ZoneInfo(tz) for tid, _, tz in THEATERS}
    for key, row in known.items():
        if key in seen or row["removed_utc"] or row["theater_id"] not in zones:
            continue
        if row["starts_at"] > now_utc.astimezone(zones[row["theater_id"]]).strftime("%Y-%m-%d %H:%M"):
            row["removed_utc"] = stamp

    rows = sorted(known.values(), key=lambda r: (r["starts_at"], r["theater_id"], r["screen_name"]))
    write_csv(showtimes_path, SHOWTIME_COLUMNS, rows)
    append_csv(os.path.join(folder, "snapshots", now_utc.strftime("%Y-%m") + ".csv"), SNAPSHOT_COLUMNS, new_snapshots)
    return len(seen), len(new_snapshots)


if __name__ == "__main__":
    # Try it by hand (writes into data/other_theaters/):  python other_theaters.py
    import recorder
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    print("showtimes kept, sales changes recorded:", record(now, recorder.DATA_DIR))
