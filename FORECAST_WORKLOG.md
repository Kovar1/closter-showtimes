# Ticket forecast: work log

Everything below is local to the `ticket-forecast` branch. Nothing has been pushed; `main` and the live site are untouched.

## Done (all undoable)

| What | Where | Undo |
|---|---|---|
| New branch | `ticket-forecast` | `git switch main` then `git branch -D ticket-forecast` |
| Model, daily refit/freeze/score, backtest | `model.py` (new file) | delete the file |
| School calendar, Closter Public Schools 2026-27 (BOE approved 2/26/26), read from the district's scanned PDF | `data/calendar.csv` (new file) | delete the file |
| Recorder hooks: `import model`; a `forecast` step in `main()` wrapped like movies/weather; `forecasts` argument on `build_timeline()`; new `forecast_fill()`, `run_forecast()`, `build_accuracy()`; legend, CSS and "Forecast accuracy" section in `build_page()` | `recorder.py` | `git checkout main -- recorder.py` |
| README: Forecast rows in the data table and a Forecast section | `README.md` | `git checkout main -- README.md` |
| Local commit on the branch (noreply author) | branch only | `git reset --hard main` while on the branch |

## Backtest (Oct 15 - Nov 29, 2026; 716 public shows, 46 days)

Average miss in tickets. Rerun with `python model.py 2026-10-15 2026-11-29`.

| method | per show | per day | per show Fri-Sun | per show Mon-Thu | per day Fri-Sun | per day Mon-Thu |
|---|---|---|---|---|---|---|
| (a) weekday + time-band average | 8.09 | 88.3 | 10.38 | 5.31 | 139.4 | 45.3 |
| (b) sold by 6 AM + weekday late buyers | 5.05 | 44.8 | 6.85 | 2.85 | 74.0 | 20.3 |
| (c) model | 4.11 | 30.3 | 5.20 | 2.78 | 52.7 | 11.5 |

The first version of (c) lost to (b) on Fri-Sun day totals (80.0 vs 74.0) because predicting on a log scale gives a typical show, which runs low once a busy day's shows are summed. A standard smearing correction fixed it; the table above includes it.

## Round 2: page tweaks and accuracy work

- Each forecast box shows its predicted tickets in the top-left corner (same 11px bold as the time). Today's heading adds "N predicted".
- Error breakdown: big current films (Cat in the Hat, Hunger Games, Hexed, Focker-In-Law) caused 52% of all error and were under-predicted by 3-4 tickets per show; brand-new films only 5%.
- Outside data tried (one-off, nothing shipped): national daily box office (The Numbers, 71 days of top-10 charts) and Wikipedia daily page views for every film. Backtest, model per show / per day:
  - current model 4.21 / 34.8
  - + national box office 4.17 / 33.4
  - + Wikipedia views 4.21 / 35.1 (no help)
  - + film's other shows sold by 6 AM (our own data) 4.11 / 30.3  <- shipped
  - + that + national box office 4.10 / 29.6
- Shipped only the same-day film signal (model_version pickup-backfit-2). The box-office sites don't allow automated scraping, and the extra gain was ~2%, so it isn't wired in; the experiment files are in the session scratchpad.

## Checked

- Daily refit + freeze takes ~0.2 s; a run with nothing to do takes ~0.07 s (job limit is 10 minutes).
- Rendered the page from a copy of the data with simulated 6:15 AM runs for every day in November (copy lives in the session scratchpad, not the repo). Screenshot shown in chat.
- `python -c "import recorder"` works; the forecast step is wrapped in try/except like the movies and weather steps, and the page falls back to plain blue fills if the forecast can't be read.

## Not done / needs you

- **Push** (irreversible, goes live): not done. Needs your OK after you've seen the table and screenshot.
- **Northern Valley Regional HS calendar**: the district's 2026-27 PDF returns HTTP 403 to every automated fetch, so no NVRHS dates were added. Download it and share the file, and it can be added.
- **Seat counts**: as specified, tickets use `data/screens.csv` seats (102/53/53/20/21). The ticket study found the API's % is measured against seats for sale (about 100/51/52/18/20), so ticket counts run up to ~11% high in Screen 4. Left as is to match the existing page.
- **First live day**: after a push, the first forecasts appear on the first run after 6 AM; the accuracy section fills in from the next day on. No past days are backfilled.

## Pushed 2026-11-30 ~8 PM ET

`ticket-forecast` was rebased onto the bot's latest recording and pushed to `main` (07abcda4), with one extra safety rule: the day's first freeze only happens before noon (`FREEZE_DEADLINE_HOUR`), so the first live forecasts are frozen at 6 AM on Dec 1 rather than from evening sales on Nov 30.

## Round 3: other Landmark theaters (branch `other-theaters`, local only)

| What | Where | Undo |
|---|---|---|
| Records the other 25 Landmark theaters, films Closter has posted only, one extra API call per run (~0.5-2 s) | `other_theaters.py` (new file) | delete the file |
| One wrapped step in `main()` ("other theaters"), import line, docstring | `recorder.py` | `git checkout main -- recorder.py` |
| README rows + "Other Landmark theaters" section | `README.md` | `git checkout main -- README.md` |
| Local commit | branch `other-theaters` | `git switch main && git branch -D other-theaters` |

Tested on a copy of the data: 2,157 showtimes of 11 Closter films across 23 theaters on the first run, ~257 KB showtimes.csv; full recorder run succeeded with every step. Not pushed: needs your OK (it starts writing a new data folder on every bot run, roughly 2-4 MB a month in git).
