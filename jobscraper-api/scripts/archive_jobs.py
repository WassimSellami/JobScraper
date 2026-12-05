"""Archive jobs older than the retention window and delete them from Neon.

The export is written as a gzip-compressed CSV in the archive directory. Rows are
deleted only after the file is written and the row count is verified.

Run from the app directory:
    python -m scripts.archive_jobs --days 30 --archive-dir /app/archive
"""

import argparse
import csv
import gzip
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.database import get_pool

LOG = logging.getLogger("jobs_archive")
LOCK_ID = 742301
DEFAULT_ARCHIVE_DIR = "/app/archive"
DEFAULT_RETENTION_DAYS = 30


def _cutoff(days: int) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=days)


def _export(connection, path: Path, cutoff: datetime) -> None:
    # The cutoff is generated internally, never user input.
    stamp = cutoff.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S%z")
    statement = (
        "COPY (SELECT * FROM jobs "
        f"WHERE updated_at < '{stamp}' ORDER BY id) "
        "TO STDOUT WITH (FORMAT csv, HEADER true)"
    )
    with gzip.open(path, "wb") as handle:
        with connection.cursor() as cursor:
            with cursor.copy(statement) as copy:
                for chunk in copy:
                    handle.write(chunk)


def _count_exported(path: Path) -> int:
    with gzip.open(path, "rt", encoding="utf-8", newline="") as handle:
        reader = csv.reader(handle)
        next(reader, None)
        return sum(1 for _ in reader)


def archive_old_jobs(
    days: int = DEFAULT_RETENTION_DAYS,
    archive_dir: str = DEFAULT_ARCHIVE_DIR,
    dry_run: bool = False,
) -> Path | None:
    archive_path = Path(archive_dir)
    archive_path.mkdir(parents=True, exist_ok=True)

    cutoff = _cutoff(days)
    pool = get_pool()

    with pool.connection() as connection:
        connection.autocommit = True
        locked = False

        try:
            lock_row = connection.execute(
                "SELECT pg_try_advisory_lock(%s) AS locked", (LOCK_ID,)
            ).fetchone()
            locked = bool(lock_row and lock_row["locked"])
            if not locked:
                LOG.info("Another archive run is already active; skipping")
                return None

            count_row = connection.execute(
                "SELECT count(*) AS count FROM jobs WHERE updated_at < %s", (cutoff,)
            ).fetchone()
            count = int(count_row["count"])
            if count == 0:
                LOG.info("No rows older than %s; nothing to archive", cutoff.isoformat())
                return None

            if dry_run:
                LOG.info("Dry run: would archive %s rows older than %s", count, cutoff.isoformat())
                return None

            filename = f"jobs_before_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.csv.gz"
            output = archive_path / filename

            try:
                _export(connection, output, cutoff)
                exported = _count_exported(output)
                if exported != count:
                    output.unlink(missing_ok=True)
                    raise RuntimeError(
                        f"Archive row count mismatch: exported={exported}, expected={count}"
                    )
            except Exception:
                output.unlink(missing_ok=True)
                raise

            with connection.transaction():
                deleted = connection.execute(
                    "DELETE FROM jobs WHERE updated_at < %s", (cutoff,)
                ).rowcount

            LOG.info(
                "Archived %s rows to %s and deleted %s rows from Neon",
                exported,
                output,
                deleted,
            )
            result = output
        finally:
            if locked:
                connection.execute("SELECT pg_advisory_unlock(%s)", (LOCK_ID,))

    # VACUUM runs outside the block above so the connection is not in a
    # transaction. Neon's autovacuum will also reclaim space over time.
    with pool.connection() as connection:
        connection.autocommit = True
        connection.execute("VACUUM (ANALYZE) jobs")

    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--days",
        type=int,
        default=int(os.getenv("JOBS_RETENTION_DAYS", DEFAULT_RETENTION_DAYS)),
        help="Keep jobs updated within this many days (default: 30)",
    )
    parser.add_argument(
        "--archive-dir",
        default=os.getenv("JOBS_ARCHIVE_DIR", DEFAULT_ARCHIVE_DIR),
        help="Directory for the compressed CSV archives",
    )
    parser.add_argument("--dry-run", action="store_true", help="Count only; write and delete nothing")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    archive_old_jobs(days=args.days, archive_dir=args.archive_dir, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
