"""Restore the database from a backup made by backup_db.

Usage:
    python manage.py restore_db --from /backups/glidepath-20261214T023000Z.sqlite3
    python manage.py restore_db --from FILE --to /tmp/scratch.sqlite3   # rehearsal

Stop the web container and the scheduler first: the command can't detect an
app that is running but idle. It keeps a copy of the current database as
<name>.pre-restore-<time>Z before it replaces anything.
"""
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from glidepath_app import backup

STOP_FIRST = (
    "Stop the web and scheduler containers before you restore: restore_db "
    "can't tell a stopped app from one that is running but idle."
)


class Command(BaseCommand):
    help = "Verify a backup file and restore it over the database."

    def add_arguments(self, parser):
        parser.add_argument("--from", dest="source", required=True, help="Backup file to restore.")
        parser.add_argument("--to", dest="target",
                            help="Database file to replace (default: the configured database).")
        parser.add_argument("--force", action="store_true",
                            help="Restore even if the database looks in use or can't be "
                                 "opened (for example, because it is corrupt).")

    def handle(self, *args, **options):
        target = Path(options["target"] or settings.DATABASES["default"]["NAME"])
        source = Path(options["source"])
        if source.resolve() == target.resolve():
            raise CommandError("The backup file and the target are the same file.")
        self.stdout.write(STOP_FIRST)

        problem = backup.access_problem(target)
        if problem:
            raise CommandError(
                f"Can't restore to {target}: {problem}. Run restore_db as the "
                "user that owns the database (in the containers, use the "
                "scheduler service), or fix the permissions.")

        if not options["force"]:
            state, reason = backup.probe_database(target)
            if state is backup.STATE_UNKNOWN:
                raise CommandError(
                    f"{target} can't be checked ({reason}); it may be corrupt, so "
                    "restore_db can't tell whether it is in use. Stop the web and "
                    "scheduler containers, then run again with --force. restore_db "
                    "then keeps the current file's raw bytes (and any -wal/-shm "
                    "files) as <name>.pre-restore-<time>Z.")
            if state:
                raise CommandError(
                    f"{target} looks in use. Stop the web and scheduler containers "
                    "first, or pass --force if you are sure they are stopped.")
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
        self.stdout.write(
            "Next: run `python manage.py migrate` (needed when the backup is from "
            "an older release), then start the containers.")
