"""Back up the SQLite database with the online backup API.

Usage:
    python manage.py backup_db
    python manage.py backup_db --dest /backups --keep-daily 14 --keep-monthly 12
"""
import os

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from glidepath_app import backup


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise CommandError(f"{name} must be a whole number, got {raw!r}.")
    if value < 0:
        raise CommandError(f"{name} must not be negative.")
    return value


class Command(BaseCommand):
    help = (
        "Write a verified, timestamped copy of the database to "
        "GLIDEPATH_BACKUP_DIR (or --dest) and delete old copies."
    )

    def add_arguments(self, parser):
        parser.add_argument("--dest", help="Backup directory (default: GLIDEPATH_BACKUP_DIR).")
        parser.add_argument("--keep-daily", type=int, default=None,
                            help="Days to keep one backup for (default: GLIDEPATH_BACKUP_KEEP_DAILY or 14).")
        parser.add_argument("--keep-monthly", type=int, default=None,
                            help="Months to keep one backup for (default: GLIDEPATH_BACKUP_KEEP_MONTHLY or 12).")

    def handle(self, *args, **options):
        dest = options["dest"] or os.environ.get("GLIDEPATH_BACKUP_DIR", "").strip()
        if not dest:
            raise CommandError("Set GLIDEPATH_BACKUP_DIR or pass --dest.")
        keep_daily = (options["keep_daily"] if options["keep_daily"] is not None
                      else _env_int("GLIDEPATH_BACKUP_KEEP_DAILY", 14))
        keep_monthly = (options["keep_monthly"] if options["keep_monthly"] is not None
                        else _env_int("GLIDEPATH_BACKUP_KEEP_MONTHLY", 12))

        source = settings.DATABASES["default"]["NAME"]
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
