import argparse
import os
import re
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

# This runner only ever works in the sched environment, whatever APP_ENV says,
# so a wrongly configured task can never touch dev, test or prod.
os.environ["APP_ENV"] = "sched"

from db import connect, get_environment  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DAILY_DIR = PROJECT_ROOT / "data" / "daily"
LOG_DIR = PROJECT_ROOT / "logs"
INGEST = PROJECT_ROOT / "src" / "ingest_daily.py"
TARGET = "transactions_hist"
FILE_DATE = re.compile(r"transactions_(\d{4}-\d{2}-\d{2})\.csv$")
EXIT_FAILED = 1
EXIT_NO_DATA = 2

CREATE_JOB_RUNS = """
CREATE TABLE IF NOT EXISTS job_runs (
    job_run_id  INT AUTO_INCREMENT PRIMARY KEY,
    run_key     VARCHAR(20)  NOT NULL,
    step        VARCHAR(20)  NOT NULL,
    target_date DATE,
    status      VARCHAR(10)  NOT NULL,
    message     VARCHAR(500),
    logged_ts   DATETIME     NOT NULL
)
"""


class StopRun(Exception):
    def __init__(self, exit_code, status, message):
        super().__init__(message)
        self.exit_code = exit_code
        self.status = status


class RunLog:
    """Writes every step to the screen, to a log file and to the job_runs table."""

    def __init__(self, conn, run_key):
        self.conn = conn
        self.run_key = run_key
        LOG_DIR.mkdir(exist_ok=True)
        self.path = LOG_DIR / f"run_daily_{run_key}.log"

    def line(self, text):
        entry = f"{datetime.now():%Y-%m-%d %H:%M:%S} {text}"
        print(entry)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(entry + "\n")

    def step(self, step, status, message, target_date=None):
        self.line(f"{step} {status}: {message}")
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO job_runs (run_key, step, target_date, status, message, logged_ts) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (self.run_key, step, target_date, status, message[:500], datetime.now()))


def parse_args():
    parser = argparse.ArgumentParser(description="Load the next expected daily file (sched environment only)")
    parser.add_argument("--date", help="load this date (YYYY-MM-DD) instead of the next expected one")
    parser.add_argument("--first-date", default="2026-12-01",
                        help="date to start with when no daily file has been loaded yet")
    parser.add_argument("--retries", type=int, default=3, help="how many times to wait for a missing file")
    parser.add_argument("--delay", type=int, default=10, help="seconds to wait between retries")
    args = parser.parse_args()
    for value in (args.date, args.first_date):
        if value:
            try:
                date.fromisoformat(value)
            except ValueError:
                parser.error(f"{value} is not a date in the form YYYY-MM-DD")
    return args


def latest_loaded_date(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT source_file FROM ingestion_audit "
                    "WHERE target_table = %s AND status = 'SUCCESS'", (TARGET,))
        dates = [m.group(1) for (name,) in cur.fetchall() if (m := FILE_DATE.search(name))]
    return max(dates) if dates else None


def max_audit_id(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT COALESCE(MAX(audit_id), 0) FROM ingestion_audit")
        return cur.fetchone()[0]


def audit_result(conn, before_id, file_name):
    with conn.cursor() as cur:
        cur.execute("SELECT status, message FROM ingestion_audit "
                    "WHERE audit_id > %s AND target_table = %s AND source_file = %s "
                    "ORDER BY audit_id DESC LIMIT 1", (before_id, TARGET, file_name))
        return cur.fetchone()


def run(conn, log, args):
    # 1. Which file is due?
    if args.date:
        target, reason = args.date, "given with --date"
    else:
        latest = latest_loaded_date(conn)
        if latest:
            target = (date.fromisoformat(latest) + timedelta(days=1)).isoformat()
            reason = f"the day after the latest loaded file ({latest})"
        else:
            target, reason = args.first_date, "no daily file loaded yet, using --first-date"
    log.step("EXPECT", "OK", f"due date {target} ({reason})", target)

    # 2. Wait for it, with retries.
    path = DAILY_DIR / f"transactions_{target}.csv"
    attempt = 0
    while not path.exists() and attempt < args.retries:
        attempt += 1
        log.step("WAIT", "RETRY",
                 f"{path.name} not there yet, attempt {attempt} of {args.retries}, "
                 f"waiting {args.delay}s", target)
        time.sleep(args.delay)
    if not path.exists():
        message = f"no data available: {path.name} did not arrive after {args.retries} retries"
        log.step("WAIT", "NO_DATA", message, target)
        raise StopRun(EXIT_NO_DATA, "NO_DATA", message)
    log.step("WAIT", "OK", f"{path.name} found", target)

    # 3. Load it with the existing loader, in its own process.
    before = max_audit_id(conn)
    try:
        proc = subprocess.run([sys.executable, str(INGEST), str(path)], capture_output=True,
                              text=True, encoding="utf-8", errors="replace",
                              cwd=PROJECT_ROOT, timeout=300)
    except subprocess.TimeoutExpired:
        message = "ingest_daily.py did not finish within 300 seconds"
        log.step("LOAD", "FAILED", message, target)
        raise StopRun(EXIT_FAILED, "FAILED", message)
    for out_line in (proc.stdout + proc.stderr).splitlines():
        log.line(f"  ingest> {out_line}")
    if proc.returncode != 0:
        message = f"ingest_daily.py exited with code {proc.returncode}"
        log.step("LOAD", "FAILED", message, target)
        raise StopRun(EXIT_FAILED, "FAILED", message)
    log.step("LOAD", "OK", "ingest_daily.py exited with code 0", target)

    # 4. Do not trust the exit code alone: check the audit row the loader wrote.
    result = audit_result(conn, before, path.name)
    if result is None:
        message = "the loader wrote no audit row for this file"
        log.step("VERIFY", "FAILED", message, target)
        raise StopRun(EXIT_FAILED, "FAILED", message)
    status, audit_message = result
    if status != "SUCCESS":
        message = f"audit row says {status}: {audit_message}"
        log.step("VERIFY", "FAILED", message, target)
        raise StopRun(EXIT_FAILED, "FAILED", message)
    log.step("VERIFY", "OK", f"audit says: {audit_message}", target)


def main():
    args = parse_args()
    env = get_environment()
    conn = connect()
    conn.autocommit(True)
    with conn.cursor() as cur:
        cur.execute(CREATE_JOB_RUNS)
        cur.execute("SELECT DATABASE()")
        db_name = cur.fetchone()[0]
    run_key = datetime.now().strftime("%Y%m%d_%H%M%S")
    log = RunLog(conn, run_key)
    log.line(f"Run {run_key} in {env} database {db_name} (log file {log.path.name})")
    try:
        run(conn, log, args)
        final = ("SUCCESS", "all steps completed", 0)
    except StopRun as stop:
        final = (stop.status, str(stop), stop.exit_code)
    except Exception as exc:
        final = ("FAILED", f"unexpected error: {exc}", EXIT_FAILED)
    log.step("RUN", final[0], final[1])
    conn.close()
    sys.exit(final[2])


if __name__ == "__main__":
    main()
