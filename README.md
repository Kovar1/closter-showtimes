# Closter Showtimes Recorder

I work at Landmark Closter Plaza, a small movie theater in Closter, NJ. Staffing and concession prep there are planned mostly on gut feel. This project records the theater's public showtime and ticket-sales data on a schedule so that, after a few months, demand can be measured instead of guessed.

**Viewer page:** https://kovar1.github.io/closter-showtimes/

## What it records

Every 15 minutes a GitHub Actions job runs `recorder.py`, which:

1. Pulls every posted showtime from Landmark's public showtime API, along with the percent of seats sold.
2. Logs a snapshot whenever a showtime's percent sold changes, so each show has a sales curve over time, not just a final number.
3. Saves details for each new film (runtime, rating, genre, studio, release date).
4. Once an hour, logs local weather from Open-Meteo.
5. Logs whether each run succeeded, so gaps in the data are visible rather than silent.
6. Rebuilds the viewer page in `docs/`.

The workflow then commits the new data and the rebuilt page back to the repo.

## Data

| File | One row per |
|---|---|
| `data/showtimes.csv` | showtime ever posted, including when it appeared and if it was pulled |
| `data/snapshots/YYYY-MM.csv` | change in a showtime's percent sold |
| `data/movies.csv` | film |
| `data/screens.csv` | auditorium, with seat counts taken from the booking seat map |
| `data/weather/YYYY-MM.csv` | hourly weather reading |
| `data/polls/YYYY-MM.csv` | recorder run (success or error) |
| `data/forecasts/YYYY-MM.csv` | Forecast: one frozen ticket forecast per public show (made at 6 AM, or when first posted), with its inputs |
| `data/forecasts/latest.json` | today's frozen forecasts, read by the viewer page |
| `data/forecasts/scores.csv` | finished show: predicted vs. actual tickets, and the baseline's miss |
| `data/model/params.json` | the fitted forecast model, refit every morning |
| `data/other_theaters/showtimes.csv` | showtime at the other 25 Landmark theaters, for films Closter has posted (percent sold only) |
| `data/other_theaters/snapshots/YYYY-MM.csv` | change in one of those showtimes' percent sold |
| `data/calendar.csv` | holiday or school day off (Closter Public Schools 2026-27; sources in its header) |

Times ending in `_utc` are UTC. `starts_at` is the theater's local time, exactly as the API gives it.

## Questions it's built to answer

- Which time slots and days actually sell, by film and genre?
- How far ahead do tickets sell, and how much is walk-up on the day?
- Does weather move attendance?
- Which showtimes consistently run near-empty and could be cut or moved?

These feed three practical uses: staffing forecasts, concession prep, and spotting weak showtimes.

## Status

Collecting data since September 2026. Analysis comes once there are a few months of history; the theater manager has approved presenting the results to Landmark corporate.

## Forecast

`model.py` predicts each show's final ticket count once a day. On the first run after 6 AM Eastern it refits on every finished public show, then freezes a forecast for each of today's shows. A frozen forecast never changes, so the viewer can show honestly how it did: green = predicted and sold, yellow = predicted but not sold (yet), blue = sold beyond the prediction.

    predicted final = tickets already sold + predicted late buyers

Late buyers are modeled on a log scale as a sum of small effects: an overall level that follows recent weeks, day of week x start time, film type, film type x week of its run, the film's own strength so far, tickets already sold for the film's other shows that day, and holidays / school days off (a day off counts as a Saturday for daytime shows). Each effect is shrunk toward zero until it has enough shows behind it. Sold-out shows count as "at least this many". Predictions are capped at the room's seats.

Replaying Oct 15 - Nov 29, 2026 (`python model.py 2026-10-15 2026-11-29`), average miss in tickets:

| method | per show | per day |
|---|---|---|
| weekday + time-band average | 8.1 | 88 |
| sold by 6 AM + that weekday's usual late buyers | 5.1 | 45 |
| this model | 4.1 | 30 |

What it can't know yet: there are only a few months of data, so it has no idea how December or summer differ from fall. A slowly updating overall level stands in for seasonality until there is a full year (then set `USE_MONTH_EFFECT = True` in `model.py`). The calendar file covers Closter Public Schools only; the Northern Valley Regional HS calendar still needs adding.

## Other Landmark theaters

Since December 2026 each run also records the other 25 Landmark theaters, in one extra API call, but only for films Closter has posted (`other_theaters.py`). None of them is near Closter, so they say nothing about Closter's own crowd. What they add is how each film is selling to Landmark audiences nationwide, a far bigger sample than five screens. That is where the forecast is weakest: it under-sizes big films. Once a few weeks are recorded, a "how is this film doing at other Landmarks yesterday" input can be backtested against the current model, and kept only if it helps. The API keeps no history, so this data only exists from the day recording started.

## Design choices

- **Plain Python, minimal dependencies** (`requests` only), so anyone at the theater could read and maintain it.
- **CSV in git instead of a database.** The data is small, every change is versioned, and it opens directly in Excel.
- **Runs on GitHub Actions**, so there's no server to keep alive.

## Run it locally

```bash
pip install -r requirements.txt
python recorder.py
```
