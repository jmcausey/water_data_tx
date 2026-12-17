#!/usr/bin/env python3
"""Run the Texas reservoir collector once per hour.

The first fetch runs immediately by default. Subsequent fetches are scheduled
one interval apart, measured from the scheduler start time. If a fetch takes
longer than the interval, missed runs are skipped rather than queued.
"""
from __future__ import annotations

import argparse
import logging
import signal
import threading
import time
from pathlib import Path

from texas_reservoirs import DEFAULT_DB, connect_db, do_fetch
from statewide_history import fetch_and_import as fetch_statewide_history

LOG = logging.getLogger("water_data_tx.scheduler")
STOP = threading.Event()


def request_stop(signum: int, _frame: object) -> None:
    """Ask the scheduler to stop after the current fetch finishes."""
    LOG.info("Received signal %s; stopping after the current fetch.", signum)
    STOP.set()


def run_scheduler(db_path: Path, interval: int, timeout: int,
                  run_immediately: bool = True) -> None:
    """Run fetches on a fixed interval until interrupted."""
    if interval < 1:
        raise ValueError("interval must be at least one second")
    if timeout < 1:
        raise ValueError("timeout must be at least one second")

    next_run = time.monotonic() if run_immediately else time.monotonic() + interval

    while not STOP.is_set():
        delay = max(0.0, next_run - time.monotonic())
        if STOP.wait(delay):
            break

        started = time.monotonic()
        LOG.info("Starting reservoir fetch (database: %s).", db_path)
        try:
            with connect_db(db_path) as db:
                result = do_fetch(db, timeout)
            if result == 0:
                LOG.info("Reservoir instantaneous fetch completed successfully.")
            else:
                LOG.error("Reservoir instantaneous fetch failed (exit status %s).", result)

            # The rolling 30-day file is small; refreshing it each cycle
            # captures new daily values and recent TWDB revisions without
            # repeatedly downloading the full period-of-record archive.
            history_result = fetch_statewide_history(db, "30-day", timeout)
            if history_result == 0:
                LOG.info("Statewide daily history refreshed.")
            else:
                LOG.error("Statewide daily history refresh failed (exit status %s).",
                          history_result)
        except Exception:
            LOG.exception("Unexpected error while running reservoir fetch.")

        # Keep the schedule anchored to the original cadence. Skip missed
        # slots rather than launching a burst of catch-up fetches.
        next_run += interval
        finished = time.monotonic()
        if next_run <= finished:
            missed = int((finished - next_run) // interval) + 1
            next_run += missed * interval
            LOG.warning("Fetch exceeded the schedule; skipped %s interval(s).", missed)

        LOG.info("Next fetch in approximately %.0f seconds.",
                 max(0.0, next_run - time.monotonic()))

    LOG.info("Scheduler stopped.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB,
                        help=f"SQLite database path (default: {DEFAULT_DB})")
    parser.add_argument("--interval", type=int, default=3600,
                        help="seconds between scheduled fetches (default: 3600)")
    parser.add_argument("--timeout", type=int, default=30,
                        help="HTTP request timeout in seconds (default: 30)")
    parser.add_argument("--no-run-on-start", action="store_true",
                        help="wait one full interval before the first fetch")
    parser.add_argument("--log-level", choices=("DEBUG", "INFO", "WARNING", "ERROR"),
                        default="INFO")
    args = parser.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)

    try:
        run_scheduler(args.db, args.interval, args.timeout,
                      run_immediately=not args.no_run_on_start)
    except ValueError as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
