"""SQLite online backup, retention, and restore helpers.

The backup uses ``sqlite3.Connection.backup()``, which copies a consistent
snapshot while the app keeps writing (safe with WAL). Management commands
``backup_db`` and ``restore_db`` wrap these functions.
"""
import logging
import os
import re
import sqlite3
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

PREFIX = "glidepath-"
SUFFIX = ".sqlite3"
_NAME_RE = re.compile(r"^glidepath-(\d{8})T(\d{6})Z\.sqlite3$")


class BackupError(Exception):
    """A backup or restore step failed."""


def backup_filename(now: datetime) -> str:
    return f"{PREFIX}{now.astimezone(timezone.utc):%Y%m%dT%H%M%S}Z{SUFFIX}"


def parse_backup_time(name: str):
    """Return the UTC datetime encoded in a backup file name, or None."""
    match = _NAME_RE.match(name)
    if not match:
        return None
    return datetime.strptime(match.group(1) + match.group(2), "%Y%m%d%H%M%S")


def integrity_check(path) -> None:
    """Raise BackupError unless ``PRAGMA integrity_check`` returns ``ok``."""
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            rows = conn.execute("PRAGMA integrity_check").fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise BackupError(f"{path} is not a readable SQLite database: {exc}") from exc
    if rows != [("ok",)]:
        detail = "; ".join(str(r[0]) for r in rows[:5])
        raise BackupError(f"Integrity check failed for {path}: {detail}")


def _fsync_dir(directory: Path) -> None:
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def snapshot(source, dest) -> None:
    """Copy ``source`` to ``dest`` with the online backup API.

    ``dest`` ends as a single self-contained file (rollback journal, no -wal).
    """
    if not Path(source).is_file():
        raise BackupError(f"Database file not found: {source}")
    # Tighten the umask so the copy and its -journal/-wal/-shm sidecars are
    # never readable by other users, not even briefly.
    old_umask = os.umask(0o077)
    try:
        _snapshot(source, dest)
    finally:
        os.umask(old_umask)
    os.chmod(dest, 0o600)
    with open(dest, "rb") as fh:
        os.fsync(fh.fileno())


def _snapshot(source, dest) -> None:
    src = sqlite3.connect(str(source), timeout=20)
    try:
        dst = sqlite3.connect(str(dest))
        try:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")
        finally:
            dst.close()
        # Switching out of WAL can leave an empty -shm file behind.
        for suffix in ("-wal", "-shm"):
            Path(str(dest) + suffix).unlink(missing_ok=True)
    except sqlite3.Error as exc:
        raise BackupError(f"Backup failed: {exc}") from exc
    finally:
        src.close()


def ensure_private_dir(path, warn: bool = True) -> None:
    """Create ``path`` with mode 0700 if missing; warn if an existing one is
    group- or world-writable. An existing directory's mode is left alone (it
    may be a NAS mount)."""
    path = Path(path)
    if path.exists():
        if warn and path.stat().st_mode & 0o022:
            logger.warning("Backup directory %s is group- or world-writable.", path)
        return
    old_umask = os.umask(0o077)
    try:
        path.mkdir(parents=True, mode=0o700)
    finally:
        os.umask(old_umask)
    os.chmod(path, 0o700)


def create_backup(source, dest_dir, now=None) -> Path:
    """Write a verified, timestamped backup of ``source`` into ``dest_dir``."""
    now = now or datetime.now(timezone.utc)
    dest_dir = Path(dest_dir)
    ensure_private_dir(dest_dir)
    final = dest_dir / backup_filename(now)
    partial = dest_dir / (final.name + ".partial")
    try:
        snapshot(source, partial)
        integrity_check(partial)
        os.replace(partial, final)
    except BaseException:
        for leftover in (partial, *(Path(str(partial) + x) for x in ("-journal", "-wal", "-shm"))):
            leftover.unlink(missing_ok=True)
        raise
    _fsync_dir(dest_dir)
    return final


def apply_retention(dest_dir, keep_daily: int, keep_monthly: int, protect=None):
    """Delete old backups; return the deleted paths.

    Keeps the newest backup of each of the ``keep_daily`` most recent days and
    of each of the ``keep_monthly`` most recent months, plus ``protect``. Only
    files that match the backup naming pattern are considered.
    """
    dest_dir = Path(dest_dir)
    dated = []
    for entry in dest_dir.iterdir():
        stamp = parse_backup_time(entry.name)
        if stamp and entry.is_file():
            dated.append((stamp, entry))
    dated.sort(reverse=True)  # newest first

    newest_per_day = OrderedDict()
    newest_per_month = OrderedDict()
    for stamp, path in dated:
        newest_per_day.setdefault(stamp.date(), path)
        newest_per_month.setdefault((stamp.year, stamp.month), path)

    keep = set(list(newest_per_day.values())[:max(keep_daily, 0)])
    keep |= set(list(newest_per_month.values())[:max(keep_monthly, 0)])
    if protect is not None:
        keep.add(Path(protect))

    deleted = []
    for _, path in dated:
        if path not in keep:
            path.unlink()
            deleted.append(path)
    return deleted


def table_counts(path) -> dict:
    """Row count for every user table in the database at ``path``."""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        return {t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                for t in tables}
    finally:
        conn.close()


def database_in_use(path) -> bool:
    """Best-effort check for a running app holding the database open.

    A WAL database that another process has open keeps ``-wal``/``-shm``
    files, and a checkpoint that truncates the log cannot finish while readers
    exist. An idle app that closed all connections is not detectable, so the
    docs also tell you to stop the app first.
    """
    path = Path(path)
    if not path.exists():
        return False
    try:
        conn = sqlite3.connect(str(path), timeout=1)
        try:
            row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if row and row[0] == 1:  # busy: a writer or reader blocks it
                return True
            conn.execute("BEGIN EXCLUSIVE")
            conn.execute("ROLLBACK")
        finally:
            conn.close()
    except sqlite3.OperationalError:
        return True
    return False


def restore_backup(backup_file, target, now=None, keep_current=True):
    """Replace the database at ``target`` with ``backup_file``.

    Verifies the backup first. If ``target`` exists and ``keep_current`` is
    true, saves a consistent copy next to it as ``<name>.pre-restore-<time>``.
    Returns the path of that copy, or None.
    """
    backup_file, target = Path(backup_file), Path(target)
    if not backup_file.is_file():
        raise BackupError(f"Backup file not found: {backup_file}")
    integrity_check(backup_file)
    now = now or datetime.now(timezone.utc)
    ensure_private_dir(target.parent, warn=False)

    saved = None
    if keep_current and target.exists():
        saved = target.with_name(f"{target.name}.pre-restore-{now:%Y%m%dT%H%M%S}Z")
        snapshot(target, saved)

    staged = target.with_name(target.name + ".restoring")
    try:
        snapshot(backup_file, staged)
        integrity_check(staged)
        # Stale WAL/SHM files from the old database would corrupt the new one.
        for suffix in ("-wal", "-shm"):
            Path(str(target) + suffix).unlink(missing_ok=True)
        os.replace(staged, target)
    finally:
        staged.unlink(missing_ok=True)
        Path(str(staged) + "-journal").unlink(missing_ok=True)
    _fsync_dir(target.parent)
    return saved
