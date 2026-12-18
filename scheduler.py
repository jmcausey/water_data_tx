#!/usr/bin/env python3
"""Run Texas reservoir collectors on hourly and daily schedules."""
from __future__ import annotations

import argparse
import logging
import signal
import threading
import time
from pathlib import Path

from individual_history import fetch_and_import_all as fetch_individual_history
from reservoir_catalog import sync_catalog
from texas_reservoirs import DEFAULT_DB, connect_db, do_fetch
from statewide_history import fetch_and_import as fetch_statewide_history

LOG = logging.getLogger("water_data_tx.scheduler")
STOP = threading.Event()


def request_stop(signum: int, _frame: object) -> None:
    LOG.info("Received signal %s; stopping after the current reservoir import.", signum)
    STOP.set()


def run_scheduler(
    db_path: Path,
    interval: int,
    timeout: int,
    run_immediately: bool = True,
    history_timeout: int = 60,
    reservoir_history_interval: int = 86400,
) -> None:
    if min(interval, timeout, history_timeout, reservoir_history_interval) < 1:
        raise ValueError("intervals and timeouts must be at least one second")

    now = time.monotonic()
    next_run = now if run_immediately else now + interval
    next_reservoir_history = now

    while not STOP.is_set():
        if STOP.wait(max(0.0, next_run - time.monotonic())):
            break

        LOG.info("Starting reservoir collection cycle (database: %s).", db_path)

        # The catalog is refreshed independently of measurement feeds.
        try:
            db = connect_db(db_path)
            try:
                added, updated = sync_catalog(db, history_timeout)
            finally:
                db.close()
            LOG.info("Reservoir catalog synchronized: %s added, %s updated.", added, updated)
        except Exception:
            LOG.exception("Reservoir catalog synchronization failed.")

        # Attempt each measurement source independently. Connections are closed.
        try:
            db = connect_db(db_path)
            try:
                result = do_fetch(db, timeout)
            finally:
                db.close()
            if result == 0:
                LOG.info("Instantaneous reservoir fetch completed.")
            else:
                LOG.error("Instantaneous reservoir fetch failed (status %s).", result)
        except Exception:
            LOG.exception("Unexpected error during instantaneous reservoir fetch.")

        try:
            db = connect_db(db_path)
            try:
                result = fetch_statewide_history(db, "30-day", history_timeout)
            finally:
                db.close()
            if result == 0:
                LOG.info("Statewide daily history refreshed.")
            else:
                LOG.error("Statewide daily history refresh failed (status %s).", result)
        except Exception:
            LOG.exception("Unexpected error during statewide daily history refresh.")

        if time.monotonic() >= next_reservoir_history:
            LOG.info("Starting daily individual-reservoir history refresh (stop is checked between reservoirs).")
            try:
                db = connect_db(db_path)
                try:
                    succeeded, failed = fetch_individual_history(
                        db, "30-day", history_timeout, stop_event=STOP
                    )
                finally:
                    db.close()
                if failed:
                    LOG.warning(
                        "Individual-reservoir history refresh: %s succeeded, %s failed.",
                        succeeded, failed,
                    )
                else:
                    LOG.info(
                        "Individual-reservoir history refreshed for %s reservoirs.",
                        succeeded,
                    )
            except Exception:
                LOG.exception("Unexpected error during individual-reservoir history refresh.")
            next_reservoir_history = time.monotonic() + reservoir_history_interval

        next_run += interval
        finished = time.monotonic()
        if next_run <= finished:
            missed = int((finished - next_run) // interval) + 1
            next_run += missed * interval
            LOG.warning("Collection cycle exceeded schedule; skipped %s interval(s).", missed)
        LOG.info("Next collection cycle in approximately %.0f seconds.",
                 max(0.0, next_run - time.monotonic()))

    LOG.info("Scheduler stopped.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB,
                        help=f"SQLite database path (default: {DEFAULT_DB})")
    parser.add_argument("--interval", type=int, default=3600,
                        help="seconds between hourly collection cycles (default: 3600)")
    parser.add_argument("--timeout", type=int, default=30,
                        help="HTTP timeout for instantaneous GeoJSON (default: 30)")
    parser.add_argument("--history-timeout", type=int, default=60,
                        help="HTTP timeout for daily CSV feeds (default: 60)")
    parser.add_argument("--reservoir-history-interval", type=int, default=86400,
                        help="seconds between all-reservoir daily-history refreshes (default: 86400)")
    parser.add_argument("--no-run-on-start", action="store_true",
                        help="wait one full interval before the first hourly cycle")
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
        run_scheduler(
            args.db, args.interval, args.timeout,
            run_immediately=not args.no_run_on_start,
            history_timeout=args.history_timeout,
            reservoir_history_interval=args.reservoir_history_interval,
        )
    except ValueError as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
