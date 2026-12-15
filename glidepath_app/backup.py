"""SQLite online backup, retention, and restore helpers.

The backup uses ``sqlite3.Connection.backup()``, which copies a consistent
snapshot while the app keeps writing (safe with WAL). Management commands
``backup_db`` and ``restore_db`` wrap these functions.
"""
import hashlib
import logging
import os
import re
import sqlite3
import time
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

PREFIX = "glidepath-"
SUFFIX = ".sqlite3"
_NAME_RE = re.compile(r"^glidepath-(\d{8})T(\d{6})Z\.sqlite3$")
# Leftovers of a backup run that was killed before it could clean up.
_PARTIAL_RE = re.compile(
    r"^glidepath-\d{8}T\d{6}Z\.sqlite3\.partial(-journal|-wal|-shm)?$")
# Snapshots taken next to the database before they are copied to the share.
_STAGING_RE = re.compile(
    r"^glidepath-\d{8}T\d{6}Z\.sqlite3\.staging(-journal|-wal|-shm)?$")
STALE_PARTIAL_SECONDS = 3600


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


def read_only_uri(path) -> str:
    """A ``file:`` URI that opens ``path`` read-only.

    ``Path.as_uri()`` percent-encodes characters such as ``?``, ``#``, and
    ``%`` that would otherwise end or change the file name in the URI.
    """
    return Path(path).absolute().as_uri() + "?mode=ro"


def integrity_check(path) -> None:
    """Raise BackupError unless ``PRAGMA integrity_check`` returns ``ok``."""
    try:
        conn = sqlite3.connect(read_only_uri(path), uri=True)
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


def _sweep(directory, pattern, label, max_age, now):
    now = time.time() if now is None else now
    deleted = []
    directory = Path(directory)
    if not directory.is_dir():
        return deleted
    for entry in directory.iterdir():
        if not pattern.match(entry.name) or not entry.is_file():
            continue
        try:
            if now - entry.stat().st_mtime < max_age:
                continue
            entry.unlink()
        except FileNotFoundError:
            continue
        logger.warning("Removed stale %s %s.", label, entry)
        deleted.append(entry)
    return deleted


def sweep_stale_partials(dest_dir, max_age=STALE_PARTIAL_SECONDS, now=None):
    """Delete ``.partial`` files that a killed backup run left behind.

    Each one can be a full copy of the data. Only files named like this
    module's partials and older than ``max_age`` seconds are removed, so a
    backup running at the same moment keeps its file. Returns the deleted paths.
    """
    return _sweep(dest_dir, _PARTIAL_RE, "partial backup", max_age, now)


def sweep_stale_staging(db_dir, max_age=STALE_PARTIAL_SECONDS, now=None):
    """Delete ``.staging`` snapshots that a killed backup run left next to the
    database. Same rules as ``sweep_stale_partials``."""
    return _sweep(db_dir, _STAGING_RE, "backup staging file", max_age, now)


def _remove_with_sidecars(path: Path) -> None:
    for leftover in (path, *(Path(str(path) + x) for x in ("-journal", "-wal", "-shm"))):
        leftover.unlink(missing_ok=True)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def copy_verified(source: Path, dest: Path) -> None:
    """Copy ``source`` to a new private file ``dest``, fsync it, then read it
    back and compare size and SHA-256. Raises BackupError on a mismatch."""
    old_umask = os.umask(0o077)
    try:
        _raw_copy(source, dest)
    finally:
        os.umask(old_umask)
    want_size, got_size = source.stat().st_size, dest.stat().st_size
    if want_size != got_size:
        raise BackupError(
            f"Copy to {dest} is {got_size} bytes, expected {want_size}.")
    if _sha256(source) != _sha256(dest):
        raise BackupError(f"Copy to {dest} does not match the verified snapshot.")


def create_backup(source, dest_dir, now=None) -> Path:
    """Write a verified, timestamped backup of ``source`` into ``dest_dir``.

    SQLite never opens a file in ``dest_dir`` (often a NAS share, where SQLite
    locking can fail): the snapshot and its integrity check happen in a
    ``.staging`` file next to the database, and only its bytes are copied to
    ``<name>.partial`` in ``dest_dir``, verified, and renamed into place.
    """
    now = now or datetime.now(timezone.utc)
    source, dest_dir = Path(source), Path(dest_dir)
    ensure_private_dir(dest_dir)
    sweep_stale_partials(dest_dir)
    sweep_stale_staging(source.parent)
    final = dest_dir / backup_filename(now)
    partial = dest_dir / (final.name + ".partial")
    staging = source.parent / (final.name + ".staging")
    try:
        snapshot(source, staging)
        integrity_check(staging)
        copy_verified(staging, partial)
        os.replace(partial, final)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    finally:
        _remove_with_sidecars(staging)
    _fsync_dir(dest_dir)
    return final


def apply_retention(dest_dir, keep_daily: int, keep_monthly: int, protect=None):
    """Delete old backups; return the deleted paths.

    Keeps the newest backup of each of the ``keep_daily`` most recent days and
    of each of the ``keep_monthly`` most recent months, plus ``protect``. Only
    files that match the backup naming pattern are considered. ``keep_daily``
    must be at least 1 and ``keep_monthly`` at least 0.
    """
    if keep_daily < 1:
        raise ValueError(f"keep_daily must be at least 1, got {keep_daily}.")
    if keep_monthly < 0:
        raise ValueError(f"keep_monthly must be at least 0, got {keep_monthly}.")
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

    keep = set(list(newest_per_day.values())[:keep_daily])
    keep |= set(list(newest_per_month.values())[:keep_monthly])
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
    conn = sqlite3.connect(read_only_uri(path), uri=True)
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        return {t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                for t in tables}
    finally:
        conn.close()


# database_in_use() results besides True and False.
STATE_UNKNOWN = None


def _readable(path):
    """Read-only health probe: None if ``PRAGMA quick_check`` passes, else the
    reason. Opening read-only matters: a read-write connection to a corrupt
    database can truncate its ``-wal`` file when it closes, destroying what a
    restore should keep. Raises sqlite3.OperationalError for busy or locked."""
    try:
        conn = sqlite3.connect(read_only_uri(path), uri=True, timeout=1)
        try:
            rows = conn.execute("PRAGMA quick_check").fetchall()
        finally:
            conn.close()
    except sqlite3.OperationalError as exc:
        if _is_busy(exc):
            raise
        return str(exc)
    except sqlite3.DatabaseError as exc:
        # "file is not a database", "database disk image is malformed".
        return str(exc)
    if rows != [("ok",)]:
        return "quick_check: " + "; ".join(str(r[0]) for r in rows[:3])
    return None


def _is_busy(exc) -> bool:
    message = str(exc).lower()
    return "locked" in message or "busy" in message


def access_problem(path):
    """Why this process can't replace the database at ``path``, or None.

    Restoring writes next to the database and replaces it, so the directory
    must be writable and an existing file readable and writable. Checked
    separately from ``database_in_use`` so a healthy database in a read-only
    place isn't reported as possibly corrupt.
    """
    path = Path(path)
    who = f"UID {os.getuid()}" if hasattr(os, "getuid") else "this user"
    directory = path.parent
    if directory.exists() and not os.access(directory, os.W_OK | os.X_OK):
        return f"the directory {directory} is not writable by {who}"
    if path.exists() and not os.access(path, os.R_OK | os.W_OK):
        return f"{path} is not readable and writable by {who}"
    return None


def probe_database(path):
    """``(state, reason)``: ``state`` as returned by ``database_in_use``, and
    the error text when the state is ``STATE_UNKNOWN``."""
    path = Path(path)
    if not path.exists():
        return False, None
    try:
        problem = _readable(path)
        if problem:
            logger.warning("Could not check whether %s is in use: %s", path, problem)
            return STATE_UNKNOWN, problem
        conn = sqlite3.connect(str(path), timeout=1)
        try:
            row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if row and row[0] == 1:  # busy: a writer or reader blocks it
                return True, None
            conn.execute("BEGIN EXCLUSIVE")
            conn.execute("ROLLBACK")
        finally:
            conn.close()
    except sqlite3.OperationalError as exc:
        # Busy or locked means another connection holds the database. Other
        # operational errors (I/O, read-only, can't open) say nothing either way.
        if _is_busy(exc):
            return True, None
        logger.warning("Could not check whether %s is in use: %s", path, exc)
        return STATE_UNKNOWN, str(exc)
    except sqlite3.DatabaseError as exc:
        logger.warning("Could not check whether %s is in use: %s", path, exc)
        return STATE_UNKNOWN, str(exc)
    return False, None


def database_in_use(path):
    """Best-effort check for a running app holding the database open.

    Returns True when another connection blocks a checkpoint or an exclusive
    lock, False when neither is blocked, and ``STATE_UNKNOWN`` (None) when the
    file can't be checked: it isn't a healthy SQLite database (corrupt, not a
    database), or opening it failed for another reason. An unhealthy file is
    only ever opened read-only here.

    A WAL database that another process has open keeps ``-wal``/``-shm``
    files, and a checkpoint that truncates the log cannot finish while readers
    exist. An idle app that closed all connections is not detectable, so the
    docs also tell you to stop the app first.
    """
    return probe_database(path)[0]


def _sidecars(path) -> list:
    return [Path(str(path) + suffix) for suffix in ("-wal", "-shm")]


def _raw_copy(source: Path, dest: Path) -> None:
    """Copy ``source`` byte for byte to a new private file ``dest``."""
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as out, open(source, "rb") as src:
        while chunk := src.read(1024 * 1024):
            out.write(chunk)
        out.flush()
        os.fsync(out.fileno())
    os.chmod(dest, 0o600)


def save_current(target, saved) -> None:
    """Keep a copy of the database at ``target`` as ``saved`` before a restore.

    First copies the raw bytes of the file and of any ``-wal``/``-shm`` files
    (as ``saved``, ``saved-wal`` and ``saved-shm``), before anything opens the
    database. Then tries a consistent copy with the online backup API and, if
    that copy passes the integrity check, keeps it instead of the raw files.
    When the database is corrupt (often the reason for a restore), the backup
    API fails and the raw bytes stay, so nothing that was there is lost.
    """
    target, saved = Path(target), Path(saved)
    raw_files = [(target, saved)] + [
        (sidecar, Path(str(saved) + sidecar.name[len(target.name):]))
        for sidecar in _sidecars(target) if sidecar.is_file()]
    old_umask = os.umask(0o077)
    try:
        for source, dest in raw_files:
            _raw_copy(source, dest)
    finally:
        os.umask(old_umask)

    consistent = saved.with_name(saved.name + ".snapshot")
    try:
        snapshot(target, consistent)
        integrity_check(consistent)
    except BackupError as exc:
        logger.warning(
            "Could not take a consistent copy of %s (%s); kept its raw bytes "
            "as %s instead.", target, exc, saved)
        for leftover in (consistent, *(Path(str(consistent) + x)
                                       for x in ("-journal", "-wal", "-shm"))):
            leftover.unlink(missing_ok=True)
        return
    for _, dest in raw_files[1:]:
        dest.unlink()
    os.replace(consistent, saved)


def restore_backup(backup_file, target, now=None, keep_current=True):
    """Replace the database at ``target`` with ``backup_file``.

    Copies the backup's bytes next to ``target`` first and verifies that copy,
    so SQLite never opens the file on the (possibly network) backup share, and
    a bad backup is refused before anything else happens. If ``target`` exists
    and ``keep_current`` is true, saves a copy next to it as
    ``<name>.pre-restore-<time>Z`` (see ``save_current``). Returns the path of
    that copy, or None.
    """
    backup_file, target = Path(backup_file), Path(target)
    if not backup_file.is_file():
        raise BackupError(f"Backup file not found: {backup_file}")
    now = now or datetime.now(timezone.utc)
    ensure_private_dir(target.parent, warn=False)

    incoming = target.with_name(target.name + ".incoming")
    staged = target.with_name(target.name + ".restoring")
    saved = None
    try:
        _remove_with_sidecars(incoming)
        copy_verified(backup_file, incoming)
        integrity_check(incoming)

        if keep_current and target.exists():
            saved = target.with_name(f"{target.name}.pre-restore-{now:%Y%m%dT%H%M%S}Z")
            save_current(target, saved)

        snapshot(incoming, staged)
        integrity_check(staged)
        # Stale WAL/SHM files from the old database would corrupt the new one.
        for sidecar in _sidecars(target):
            sidecar.unlink(missing_ok=True)
        os.replace(staged, target)
    finally:
        _remove_with_sidecars(incoming)
        _remove_with_sidecars(staged)
    _fsync_dir(target.parent)
    return saved
