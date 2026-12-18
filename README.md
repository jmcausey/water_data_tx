# water_data_tx

A Python collector for reservoir-level readings published by
[Water Data for Texas](https://www.waterdatafortexas.org/). It stores
instantaneous readings, daily statewide storage totals, and daily
individual-reservoir history in SQLite. The project uses only the Python
standard library; Python 3.10+ is recommended.

## Quick start

```bash
python3 texas_reservoirs.py init
python3 texas_reservoirs.py fetch
python3 texas_reservoirs.py list
```

The default database is `data/texas_reservoirs.sqlite3`. To choose another
database path, pass `--db` before the subcommand:

```bash
python3 texas_reservoirs.py --db data/reservoirs.sqlite3 fetch
```

## Instantaneous reservoir readings

| Command | Purpose |
| --- | --- |
| `init` | Create the core database schema |
| `fetch` | Download current GeoJSON readings and save observations |
| `list` | List reservoirs and their latest stored water levels |
| `show SLUG_OR_NAME` | Show the latest reading and source properties |
| `history SLUG_OR_NAME --limit 20` | Show recent instantaneous observations |

Examples:

```bash
python3 texas_reservoirs.py show amistad
python3 texas_reservoirs.py history amistad --limit 50
```

The instantaneous endpoint is sampled by the hourly scheduler. Historical
coverage in the `observations` table therefore depends on how frequently the
collector runs.

## Daily statewide history

The statewide CSV files contain **aggregate daily data for Texas**, not
individual-lake records. They provide:

- `date`
- `reservoir_storage` (acre-feet)
- `conservation_storage` (acre-feet)
- `percent_full`
- `conservation_capacity` (acre-feet)

Import the full available history once:

```bash
python3 statewide_history.py import --period-of-record
```

Or import the rolling one-year and 30-day datasets:

```bash
python3 statewide_history.py import --one-year
python3 statewide_history.py import --30-day
python3 statewide_history.py summary
```

Rows are stored in `statewide_daily_observations`, keyed by date. Re-imports
update existing dates if TWDB revises a value. Attempts are logged in
`statewide_import_runs`. The hourly scheduler refreshes the rolling 30-day
file each cycle.

## Individual-reservoir daily history

TWDB publishes a separate daily CSV for each reservoir. The records include
water level (feet), surface area (acres), reservoir storage, conservation
storage, percent full, conservation capacity, and dead-pool capacity. Blank
measurements are stored as SQL `NULL`, not as zero.

First update the reservoir catalog, then import the full available daily
history for every known reservoir:

```bash
python3 texas_reservoirs.py fetch
python3 individual_history.py import --all --period-of-record
```

The one-year and 30-day options are also available:

```bash
python3 individual_history.py import --all --one-year
python3 individual_history.py import --all --30-day
```

To import a single reservoir, use its TWDB URL slug:

```bash
python3 individual_history.py import --reservoir b-a-steinhagen --30-day
python3 individual_history.py import --reservoir amistad --period-of-record
python3 individual_history.py history --reservoir b-a-steinhagen --limit 30
```

The importer associates data with the existing `reservoirs` row by its
`lake_url_name` slug. It does not create unknown reservoirs or associate
records by display name. Daily observations are stored in
`reservoir_daily_observations`, uniquely keyed by reservoir and date.
Re-imports update existing rows while preserving their original import time.
Each attempt is recorded in `reservoir_daily_import_runs`.

The all-reservoir command makes one HTTP request per reservoir and continues
after individual failures. Run the period-of-record import manually for the
initial backfill; the scheduler refreshes only the smaller rolling 30-day file.

### Initial historical backfill and routine updates

For a new database, retrieve the full history that TWDB currently publishes
before relying on the trend reports. The statewide history is one aggregate
dataset; the individual history import retrieves a separate dataset for each
reservoir in the local catalog:

```bash
# Refresh the catalog so all currently known reservoir slugs are available.
python3 texas_reservoirs.py fetch

# Download the statewide period of record.
python3 statewide_history.py import --period-of-record

# Download the period of record for every known individual reservoir.
python3 individual_history.py import --all --period-of-record
```

The all-reservoir backfill can take a while because it makes one request per
reservoir. A reservoir may not have a period-of-record feed; unavailable feeds
are recorded and skipped. The importers are repeatable: importing again updates
existing reservoir/date rows when TWDB revises historical values rather than
creating duplicates.

After the initial backfill, refresh the rolling datasets when you want to
bring the local database up to date manually:

```bash
# Refresh current instantaneous readings and the reservoir catalog.
python3 texas_reservoirs.py fetch

# Refresh the latest 30 days of statewide daily history.
python3 statewide_history.py import --30-day

# Refresh the latest 30 days for all known individual reservoirs.
python3 individual_history.py import --all --30-day
```

The scheduler performs these routine updates automatically: instantaneous
readings and statewide 30-day history are refreshed hourly, while individual
reservoir 30-day history is refreshed once per day by default. It does not
repeat the full period-of-record backfill. Use the manual commands above if
you want to refresh a historical period explicitly.

## Unified lake and statewide reporting

Once both daily datasets have been imported, compare an individual lake's
storage and water level with statewide storage and percent-full trends:

```bash
python3 unified_report.py compare amistad
python3 unified_report.py compare 'Cedar Creek Lake'
python3 unified_report.py search cedar creek
python3 unified_report.py compare b-a-steinhagen --limit 90
python3 unified_report.py compare amistad --start 2025-01-01 --end 2025-12-31
```

The report accepts a TWDB slug or a lake name (including an unambiguous partial name), and joins lake and statewide observations on calendar date. It displays
lake water level, lake storage and percent full alongside statewide storage
and percent full, plus the lake's storage as a percentage of statewide
reservoir storage. That last figure is a simple scale comparison, not a
separate TWDB metric. Missing statewide dates remain visible as blank values
rather than being silently dropped.

The default is the latest 30 dates available for that lake. Use
`--limit 0` to include every date in the requested range. For scripting or
spreadsheet work, select CSV output:

```bash
python3 unified_report.py compare amistad --start 2020-01-01 --limit 0 --format csv
```



### Trend analysis

The `trend` command summarizes a selected period, compares its storage
movement with the preceding equal-length period, and adds trailing 7-day and
30-day calendar averages:

```bash
python3 unified_report.py trend cedar-creek
python3 unified_report.py trend amistad --days 90
python3 unified_report.py trend cedar-creek --start 2026-01-01 --end 2026-12-17
python3 unified_report.py trend cedar-creek --days 90 --format csv
python3 unified_report.py trend cedar-creek --days 90 --chart charts/cedar-creek.svg
```

The optional `--chart PATH` writes a standalone SVG with three panels:
lake storage and its 7-/30-day averages, statewide storage and its 7-day
average, and lake water level. Open the SVG in a web browser or image viewer.
The chart can be generated alongside either the terminal report or CSV output.
The date-range options apply to the chart as well.

By default, the report covers the latest 30 calendar days available for the
reservoir. Specify either `--days` or both `--start` and `--end` for a
custom period. The report also examines the immediately preceding period of
the same calendar length. Rolling averages use trailing calendar-day windows;
missing dates and NULL measurements are not treated as zero. An asterisk in
the table marks a rolling average with fewer observations than the full
window. CSV output contains the daily observations and calculated rolling
averages. The command reads the local database and does not fetch data.

The report reads the local database only; it does not download data. For
the longest available comparison, first import the statewide and individual
lake period-of-record datasets. For example, after the all-reservoir backfill
above, plot the full Cedar Creek history currently stored locally:

```bash
python3 unified_report.py trend cedar-creek \
  --start 1900-01-01 --end 2026-12-17 \
  --chart charts/cedar-creek-all-history.svg
```

Replace the end date with the latest date you want included. The early start
date is simply a way to include all available dates; the actual start of the
chart is the earliest date TWDB provides for that reservoir. To refresh first,
run the statewide and individual `--period-of-record` imports again, or use
the routine 30-day update commands in the preceding section. A shorter recent
view is also useful:

```bash
python3 unified_report.py trend cedar-creek --days 90 \
  --chart charts/cedar-creek-90day.svg
python3 unified_report.py trend cedar-creek --days 90 --format csv
```

## Automated tests

Run the standard-library test suite from the repository root:

```bash
python3 -m unittest discover -s tests -v
```

Tests cover statewide and individual CSV comment/BOM handling, schema and
measurement validation, missing individual measurements, reservoir
association, initial imports, repeat imports, and revised historical values.
They do not make network requests.

## Hourly and daily scheduler

Start the scheduler manually:

```bash
python3 scheduler.py
```

It fetches instantaneous GeoJSON readings and refreshes statewide daily
history hourly. It refreshes individual-reservoir 30-day history once per day
by default. The two intervals and HTTP timeouts are configurable:

```bash
python3 scheduler.py --interval 3600
python3 scheduler.py --timeout 30 --history-timeout 90
python3 scheduler.py --reservoir-history-interval 86400
python3 scheduler.py --no-run-on-start
python3 scheduler.py --log-level DEBUG
```

The default timeouts are 30 seconds for instantaneous GeoJSON and 60 seconds
for daily CSV feeds. The per-reservoir refresh makes one request per known
reservoir; if that takes too long, increase the history timeout or set a
longer `--reservoir-history-interval`.

The scheduler attempts each source independently, so a failure in one feed
does not suppress attempts to collect the others. It handles SIGINT and
SIGTERM and skips missed hourly slots rather than launching overlapping
catch-up runs.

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

Check status and follow logs:

```bash
systemctl --user status texas-reservoirs.service
journalctl --user -u texas-reservoirs.service -f
```

Stop or disable the service:

```bash
systemctl --user stop texas-reservoirs.service
systemctl --user disable texas-reservoirs.service
```

The service normally runs while the user is logged in. To keep it running
after logout, optionally enable lingering:

```bash
sudo loginctl enable-linger "$USER"
```

## Database tables

| Table | Contents |
| --- | --- |
| `reservoirs` | Reservoir names, TWDB URL slug, coordinates, datum, first/last seen |
| `observations` | Timestamped instantaneous measurements and source properties JSON |
| `fetch_runs` | Status and counts for instantaneous GeoJSON fetches |
| `reservoirs` | Independent TWDB reservoir catalog (metadata and URL slug) |
| `statewide_daily_observations` | Statewide daily storage totals, keyed by date |
| `statewide_import_runs` | Status and row counts for statewide CSV imports |
| `reservoir_daily_observations` | Individual-reservoir daily measurements, keyed by reservoir and date |
| `reservoir_daily_import_runs` | Status and row counts for individual-reservoir CSV imports |

## Data sources and methodology

- Instantaneous feed: `https://www.waterdatafortexas.org/reservoirs/api/instantaneous`
- Statewide period of record: `https://www.waterdatafortexas.org/reservoirs/statewide.csv`
- Individual-reservoir CSVs: `https://www.waterdatafortexas.org/reservoirs/individual/{slug}.csv`
- [TWDB download documentation](https://www.waterdatafortexas.org/reservoirs/download)
- [TWDB methodology](https://www.waterdatafortexas.org/reservoirs/methodology)

TWDB daily values are estimates and may be provisional or revised. Its
methodology describes how missing source readings may be estimated. Treat
historical daily values as the agency's best estimates, not as unqualified
instrument measurements.
