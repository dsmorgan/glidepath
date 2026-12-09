from django.apps import AppConfig
from django.db.backends.signals import connection_created


def enable_sqlite_wal(sender, connection, **kwargs):
    """Switch SQLite to write-ahead logging so reads don't block the writer.

    Django 4.2 has no sqlite ``init_command`` option, so this runs on each new
    connection. WAL mode persists in the database file; repeating the pragma is
    a cheap no-op. In-memory databases (the test database) stay in "memory" mode.
    """
    if connection.vendor == "sqlite":
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA journal_mode=WAL")


class GlidepathAppConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "glidepath_app"

    def ready(self):
        connection_created.connect(enable_sqlite_wal, dispatch_uid="glidepath_sqlite_wal")
