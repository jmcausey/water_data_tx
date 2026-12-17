#!/usr/bin/env python3
"""Run the Texas reservoir collector once per hour."""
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
    LOG.info("Received signal %s; stopping after the current cycle.", signum)
    STOP.set()


def run_scheduler(
    db_path: Path, interval: int, timeout: int,
    run_immediately: bool = True, history_timeout: int = 60,
) -> None:
    if interval < 1 or timeout < 1 or history_timeout < 1:
        raise ValueError("interval and both timeouts must be at least one second")

    next_run = time.monotonic() if run_immediately else time.monotonic() + interval
    while not STOP.is_set():
        if STOP.wait(max(0.0, next_run - time.monotonic())):
            break

        LOG.info("Starting reservoir collection cycle (database: %s).", db_path)

        # Treat the two feeds independently: either may fail without suppressing
        # the attempt to collect the other. Explicitly close each DB connection.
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
            history_db = connect_db(db_path)
            try:
                result = fetch_statewide_history(history_db, "30-day", history_timeout)
            finally:
                history_db.close()
            if result == 0:
                LOG.info("Statewide daily history refreshed.")
            else:
                LOG.error("Statewide daily history refresh failed (status %s).", result)
        except Exception:
            LOG.exception("Unexpected error during statewide daily history refresh.")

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
                        help="seconds between cycles (default: 3600)")
    parser.add_argument("--timeout", type=int, default=30,
                        help="HTTP timeout for instantaneous GeoJSON (default: 30)")
    parser.add_argument("--history-timeout", type=int, default=60,
                        help="HTTP timeout for daily CSV (default: 60)")
    parser.add_argument("--no-run-on-start", action="store_true",
                        help="wait one full interval before the first cycle")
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
                      history_timeout=args.history_timeout,
                      run_immediately=not args.no_run_on_start)
    except ValueError as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
