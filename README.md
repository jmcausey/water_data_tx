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

## Daily statewide history

The statewide CSV files contain **aggregate daily data for Texas**, not
individual-lake records. They provide five fields:

- `date`
- `reservoir_storage` (acre-feet)
- `conservation_storage` (acre-feet)
- `percent_full`
- `conservation_capacity` (acre-feet)

The importer stores these in a separate `statewide_daily_observations` table.
It does not mix statewide totals into the per-reservoir `observations` table.
Repeated imports are safe: rows are keyed by date and updated if TWDB revises
a historical value. Import runs are recorded in `statewide_import_runs`.

Import the full available history once to backfill the database:

```bash
python3 statewide_history.py import --period-of-record
```

You can instead import the rolling one-year or 30-day files:

```bash
python3 statewide_history.py import --one-year
python3 statewide_history.py import --30-day
python3 statewide_history.py summary
```

The hourly scheduler also refreshes the rolling 30-day CSV on each run. This
captures new daily observations and recent revisions without downloading the
entire period-of-record file every hour. The instantaneous GeoJSON request
uses a 30-second timeout by default; the daily CSV request has a separate
60-second timeout. Configure them with `--timeout` and `--history-timeout`.

TWDB describes these as estimated daily average values. Its methodology notes
that missing daily reservoir values may be estimated by interpolation or by
carrying forward the last valid reading; values are provisional and may be
revised. See the [TWDB methodology](https://www.waterdatafortexas.org/reservoirs/methodology)
and [download documentation](https://www.waterdatafortexas.org/reservoirs/download).

## Individual-reservoir daily history

TWDB also publishes a separate daily CSV for each reservoir. These records
include water level (feet), surface area (acres), reservoir storage,
conservation storage, percent full, conservation capacity, and dead-pool
capacity. The importer stores them in `reservoir_daily_observations`, keyed
by reservoir and date, with nullable measurements retained as SQL `NULL`.
Import attempts are logged in `reservoir_daily_import_runs`.

First collect the reservoir catalog with the instantaneous feed, then import
the complete daily history for every known reservoir:

```bash
python3 texas_reservoirs.py fetch
python3 individual_history.py import --all --period-of-record
```

You can import the rolling one-year or 30-day data instead:

```bash
python3 individual_history.py import --all --one-year
python3 individual_history.py import --all --30-day
```

To import one reservoir, use its TWDB URL slug (for example,
`b-a-steinhagen`):

```bash
python3 individual_history.py import --reservoir b-a-steinhagen --30-day
python3 individual_history.py import --reservoir amistad --period-of-record
```

The importer uses the existing `reservoirs` catalog. It does not create
unknown reservoirs or silently associate history by display name. Re-imports
update existing dates, preserving the original import timestamp while
recording the latest fetch time and dataset.

The hourly scheduler refreshes statewide daily history hourly and individual
reservoir 30-day history once per day. The latter is a separate configurable
interval because it makes one HTTP request per known reservoir:

```bash
python3 scheduler.py --reservoir-history-interval 86400 --history-timeout 90
```

## Automated tests

Run the standard-library test suite from the repository root:

```bash
python3 -m unittest discover -s tests -v
```

The tests cover statewide CSV comment/BOM handling, validation, initial imports,
repeat imports, revised values, nullable individual measurements, and reservoir
association. They do not make network
requests.

## Hourly scheduler

Start the scheduler manually with:

```bash
python3 scheduler.py
```

It fetches immediately, then runs once every 3,600 seconds. The scheduler
handles SIGINT and SIGTERM and finishes the current fetch before exiting.

### Run continuously with systemd (Linux)

The repository includes a systemd **user** service. The unit assumes the
repository is checked out at
`~/dev/git/jmcausey/water_data_tx`. If yours is elsewhere, edit
`WorkingDirectory` and `ExecStart` in
`systemd/texas-reservoirs.service` before installing it.

From the repository directory:

```bash
mkdir -p ~/.config/systemd/user
cp systemd/texas-reservoirs.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now texas-reservoirs.service
```

Check its status and follow the logs:

```bash
systemctl --user status texas-reservoirs.service
journalctl --user -u texas-reservoirs.service -f
```

Stop it or prevent it from starting at login:

```bash
systemctl --user stop texas-reservoirs.service
systemctl --user disable texas-reservoirs.service
```

The service starts the scheduler immediately and keeps it running in the
background. It is enabled for the current user and normally starts at login.
To keep it running after logging out, enable lingering for your account with
`sudo loginctl enable-linger "$USER"` (optional).

Scheduler options for manual runs:

```bash
python3 scheduler.py --db data/reservoirs.sqlite3
python3 scheduler.py --no-run-on-start
python3 scheduler.py --interval 1800
python3 scheduler.py --timeout 30 --history-timeout 90 --log-level DEBUG
```

The default interval is one hour (3,600 seconds). The two data sources are
attempted independently, so a failure in one does not prevent an attempt to
fetch the other. If a collection cycle runs longer than the interval, the
scheduler skips missed slots instead of starting overlapping or catch-up runs.

## Database

- `reservoirs`: reservoir names, URL slug, coordinates, vertical datum,
  and first/last-seen timestamps.
- `observations`: source observation timestamp, selected numeric measurements,
  fetch timestamp, and the complete source properties JSON.
- `fetch_runs`: success/failure history and counts for each fetch.

Observations are unique by reservoir and source timestamp. Re-fetching the same
source timestamp refreshes that row rather than creating a duplicate. This feed
is an instantaneous/current-data endpoint; historical depth depends on how
frequently the collector is run. Run the included hourly scheduler to build a
long-term local history.

# One optional consideration: By default, a systemd user service runs while you're logged in. 
# If you want collection to continue even after logging out, run:
```
sudo loginctl enable-linger "$USER"
```

## Data source

`https://www.waterdatafortexas.org/reservoirs/api/instantaneous`

The source API may change its schema or availability. The complete GeoJSON
properties object is retained in each observation to preserve fields beyond
the numeric columns exposed by the CLI.

