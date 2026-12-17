# water_data_tx

A small Python collector for reservoir-level readings published by
[Water Data for Texas](https://www.waterdatafortexas.org/).

The collector downloads the instantaneous GeoJSON feed and stores reservoir
metadata and timestamped observations in SQLite. It uses only the Python
standard library; Python 3.10+ is recommended.

## Quick start

```bash
python3 texas_reservoirs.py init
python3 texas_reservoirs.py fetch
python3 texas_reservoirs.py list
```

The default database is created at `data/texas_reservoirs.sqlite3`.
To choose another database path:

```bash
python3 texas_reservoirs.py --db data/reservoirs.sqlite3 fetch
```

## Commands

| Command | Purpose |
| --- | --- |
| `init` | Create the database schema |
| `fetch` | Download the current GeoJSON feed and save observations |
| `list` | List reservoirs and their latest stored water levels |
| `show SLUG_OR_NAME` | Show the latest reading and all source properties |
| `history SLUG_OR_NAME --limit 20` | Show recent stored observations |

For example:

```bash
python3 texas_reservoirs.py show amistad
python3 texas_reservoirs.py history amistad --limit 50
```

## Hourly scheduler

Start the scheduler with:

```bash
python3 scheduler.py
```

It fetches immediately, then runs once every 3,600 seconds. Leave the process
running in a terminal, or configure it as a user/system service for unattended
collection. Stop it with Ctrl-C. It also handles SIGTERM and finishes the
current fetch before exiting.

Options:

```bash
python3 scheduler.py --db data/reservoirs.sqlite3
python3 scheduler.py --no-run-on-start
python3 scheduler.py --interval 1800
python3 scheduler.py --timeout 60 --log-level DEBUG
```

The default interval is one hour (3,600 seconds). If a fetch runs longer than
the interval, the scheduler skips missed slots instead of starting overlapping
or catch-up runs.

## Database

- `reservoirs`: reservoir names, URL slug, coordinates, vertical datum,
  and first/last-seen timestamps.
- `observations`: source observation timestamp, selected numeric measurements,
  fetch timestamp, and the complete source properties JSON.
- `fetch_runs`: success/failure history and counts for each fetch.

Observations are unique by reservoir and source timestamp. Re-fetching the same
source timestamp refreshes that row rather than creating a duplicate. This feed
is an instantaneous/current-data endpoint; historical depth depends on how
frequently the collector is run. Run the included hourly scheduler to build a long-term local history. It runs
one fetch immediately at startup, then maintains an hourly cadence. Missed
intervals are skipped rather than queued.

## Data source

`https://www.waterdatafortexas.org/reservoirs/api/instantaneous`

The source API may change its schema or availability. The complete GeoJSON
properties object is retained in each observation to preserve fields beyond
the numeric columns exposed by the CLI.
