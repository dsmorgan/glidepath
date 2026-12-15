"""Back up the SQLite database with the online backup API.

Usage:
    python manage.py backup_db
    python manage.py backup_db --dest /backups --keep-daily 14 --keep-monthly 12
"""
import os
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from glidepath_app import backup


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        raise CommandError(f"{name} must be a whole number, got {raw!r}.")


def _check_minimum(value: int, minimum: int, flag: str, env: str) -> int:
    if value < minimum:
        raise CommandError(
            f"{flag} ({env}) must be at least {minimum}, got {value}.")
    return value


class Command(BaseCommand):
    help = (
        "Write a verified, timestamped copy of the database to "
        "GLIDEPATH_BACKUP_DIR (or --dest) and delete old copies."
    )

    def add_arguments(self, parser):
        parser.add_argument("--dest", help="Backup directory (default: GLIDEPATH_BACKUP_DIR).")
        parser.add_argument("--keep-daily", type=int, default=None,
                            help="Days to keep one backup for, at least 1 "
                                 "(default: GLIDEPATH_BACKUP_KEEP_DAILY or 14).")
        parser.add_argument("--keep-monthly", type=int, default=None,
                            help="Months to keep one backup for, 0 or more "
                                 "(default: GLIDEPATH_BACKUP_KEEP_MONTHLY or 12).")

    def handle(self, *args, **options):
        dest = options["dest"] or os.environ.get("GLIDEPATH_BACKUP_DIR", "").strip()
        if not dest:
            raise CommandError("Set GLIDEPATH_BACKUP_DIR or pass --dest.")
        keep_daily = _check_minimum(
            options["keep_daily"] if options["keep_daily"] is not None
            else _env_int("GLIDEPATH_BACKUP_KEEP_DAILY", 14),
            1, "--keep-daily", "GLIDEPATH_BACKUP_KEEP_DAILY")
        keep_monthly = _check_minimum(
            options["keep_monthly"] if options["keep_monthly"] is not None
            else _env_int("GLIDEPATH_BACKUP_KEEP_MONTHLY", 12),
            0, "--keep-monthly", "GLIDEPATH_BACKUP_KEEP_MONTHLY")

        source = Path(settings.DATABASES["default"]["NAME"])
        if not source.is_file():
            env = os.environ.get("GLIDEPATH_DB_PATH")
            how = (f"GLIDEPATH_DB_PATH is {env!r}" if env and env.strip()
                   else "GLIDEPATH_DB_PATH is not set or empty, so the default applies")
            raise CommandError(
                f"Database file {source.absolute()} does not exist ({how}). Check "
                "GLIDEPATH_DB_PATH and that the database volume is mounted.")
        try:
            written = backup.create_backup(source, dest)
            deleted = backup.apply_retention(dest, keep_daily, keep_monthly, protect=written)
        except (backup.BackupError, OSError) as exc:
            raise CommandError(str(exc))

        size = written.stat().st_size
        self.stdout.write(self.style.SUCCESS(
            f"Backup written: {written} ({size} bytes, integrity ok)."))
        if deleted:
            self.stdout.write(f"Retention removed {len(deleted)} old backup(s).")
