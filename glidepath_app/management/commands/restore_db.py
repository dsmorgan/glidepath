"""Restore the database from a backup made by backup_db.

Usage:
    python manage.py restore_db --from /backups/glidepath-20261214T023000Z.sqlite3
    python manage.py restore_db --from FILE --to /tmp/scratch.sqlite3   # rehearsal

Stop the web container first. The command keeps a copy of the current
database as <name>.pre-restore-<time>Z before it replaces anything.
"""
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from glidepath_app import backup


class Command(BaseCommand):
    help = "Verify a backup file and restore it over the database."

    def add_arguments(self, parser):
        parser.add_argument("--from", dest="source", required=True, help="Backup file to restore.")
        parser.add_argument("--to", dest="target",
                            help="Database file to replace (default: the configured database).")
        parser.add_argument("--force", action="store_true",
                            help="Restore even if the database looks in use.")

    def handle(self, *args, **options):
        target = Path(options["target"] or settings.DATABASES["default"]["NAME"])
        source = Path(options["source"])
        if source.resolve() == target.resolve():
            raise CommandError("The backup file and the target are the same file.")
        if backup.database_in_use(target) and not options["force"]:
            raise CommandError(
                f"{target} looks in use. Stop the app (and the scheduler) first, "
                "or pass --force if you are sure it is stopped.")
        try:
            saved = backup.restore_backup(source, target)
            counts = backup.table_counts(target)
        except (backup.BackupError, OSError) as exc:
            raise CommandError(str(exc))

        self.stdout.write(self.style.SUCCESS(f"Restored {source} to {target} (integrity ok)."))
        if saved:
            self.stdout.write(f"Previous database saved as {saved}.")
        shown = {k: v for k, v in counts.items() if not k.startswith("django_")}
        self.stdout.write("Row counts: " + ", ".join(f"{k}={v}" for k, v in shown.items()))
