import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase

from glidepath_app import backup


def make_db(path, rows=3, wal=True):
    conn = sqlite3.connect(str(path))
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE IF NOT EXISTS thing (id INTEGER PRIMARY KEY, name TEXT)")
    conn.executemany("INSERT INTO thing (name) VALUES (?)", [(f"n{i}",) for i in range(rows)])
    conn.commit()
    return conn  # left open on purpose: WAL content may not be checkpointed


class BackupTests(SimpleTestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)
        self.db = self.tmp / "live.sqlite3"
        self.dest = self.tmp / "backups"

    def test_backup_while_open_in_wal_mode_has_all_rows(self):
        conn = make_db(self.db, rows=5)
        self.addCleanup(conn.close)
        written = backup.create_backup(self.db, self.dest)
        self.assertTrue(written.name.startswith("glidepath-"))
        self.assertEqual(oct(written.stat().st_mode & 0o777), "0o600")
        self.assertEqual(backup.table_counts(written)["thing"], 5)
        self.assertEqual([p.name for p in self.dest.iterdir()], [written.name])  # no partial

    @unittest.skipIf(os.name != "posix", "POSIX modes only")
    def test_new_dir_is_0700_and_file_0600_under_permissive_umask(self):
        make_db(self.db).close()
        old = os.umask(0o022)
        try:
            written = backup.create_backup(self.db, self.dest / "nested")
            saved = backup.restore_backup(written, self.db)
        finally:
            os.umask(old)
        self.assertEqual((self.dest / "nested").stat().st_mode & 0o777, 0o700)
        self.assertEqual(written.stat().st_mode & 0o777, 0o600)
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)

    @unittest.skipIf(os.name != "posix", "POSIX modes only")
    def test_existing_dir_mode_unchanged_and_warns_if_writable(self):
        self.dest.mkdir()
        os.chmod(self.dest, 0o775)
        with self.assertLogs("glidepath_app.backup", level="WARNING"):
            backup.ensure_private_dir(self.dest)
        self.assertEqual(self.dest.stat().st_mode & 0o777, 0o775)

    def test_missing_source_raises_and_leaves_no_file(self):
        with self.assertRaises(backup.BackupError):
            backup.create_backup(self.tmp / "nope.sqlite3", self.dest)
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_integrity_check_rejects_corrupt_file(self):
        bad = self.tmp / "bad.sqlite3"
        bad.write_bytes(b"not a database" * 100)
        with self.assertRaises(backup.BackupError):
            backup.integrity_check(bad)

    def test_retention_keeps_daily_monthly_and_new_file(self):
        base = datetime(2026, 12, 14, 2, 30, tzinfo=timezone.utc)
        self.dest.mkdir()
        names = []
        for days_back in range(0, 120):
            # two backups on the newest day to check one-per-day
            stamp = base - timedelta(days=days_back)
            names.append(self.dest / backup.backup_filename(stamp))
        extra = self.dest / backup.backup_filename(base - timedelta(hours=1))
        names.append(extra)
        for p in names:
            p.write_bytes(b"x")
        stray = self.dest / "notes.txt"
        stray.write_text("keep me")
        newest = self.dest / backup.backup_filename(base)

        deleted = backup.apply_retention(self.dest, keep_daily=7, keep_monthly=3, protect=newest)

        remaining = {p.name for p in self.dest.iterdir()}
        self.assertIn(newest.name, remaining)
        self.assertNotIn(extra.name, remaining)  # older same-day copy dropped
        self.assertIn("notes.txt", remaining)
        daily = {n for n in remaining if n != "notes.txt"}
        # 7 daily + month-newest for Nov, Oct (Dec is already covered)
        self.assertEqual(len(daily), 7 + 2)
        self.assertIn(backup.backup_filename(datetime(2026, 11, 30, 2, 30, tzinfo=timezone.utc)), remaining)
        self.assertEqual(len(deleted), len(names) - 9)

    def test_retention_never_deletes_protected_file(self):
        self.dest.mkdir()
        base = datetime(2026, 12, 14, 2, 30, tzinfo=timezone.utc)
        files = [self.dest / backup.backup_filename(base - timedelta(days=d)) for d in range(3)]
        for p in files:
            p.write_bytes(b"x")
        backup.apply_retention(self.dest, 1, 0, protect=files[2])
        self.assertEqual(sorted(p.name for p in self.dest.iterdir()),
                         sorted([files[0].name, files[2].name]))

    def test_retention_rejects_counts_that_would_delete_everything(self):
        self.dest.mkdir()
        for daily, monthly in ((0, 0), (-1, 5), (1, -1)):
            with self.assertRaises(ValueError):
                backup.apply_retention(self.dest, daily, monthly)

    def test_stale_partials_are_swept_fresh_ones_kept(self):
        self.dest.mkdir()
        name = backup.backup_filename(datetime(2026, 12, 13, 2, 30, tzinfo=timezone.utc))
        stale = [self.dest / f"{name}.partial", self.dest / f"{name}.partial-journal"]
        fresh = self.dest / (backup.backup_filename(datetime(2026, 12, 14, tzinfo=timezone.utc))
                             + ".partial")
        other = self.dest / "notes.partial"
        old = datetime.now().timestamp() - 2 * 3600
        for p in (*stale, fresh, other):
            p.write_bytes(b"x")
        for p in (*stale, other):
            os.utime(p, (old, old))
        make_db(self.db).close()
        with self.assertLogs("glidepath_app.backup", level="WARNING") as logs:
            backup.create_backup(self.db, self.dest)
        remaining = {p.name for p in self.dest.iterdir()}
        for p in stale:
            self.assertNotIn(p.name, remaining)
        self.assertIn(fresh.name, remaining)  # may belong to a running backup
        self.assertIn(other.name, remaining)  # not ours
        self.assertIn("stale partial", "\n".join(logs.output))

    def record_sqlite_opens(self):
        opened = []
        real_connect = sqlite3.connect

        def connect(target, *args, **kwargs):
            opened.append(str(target))
            return real_connect(target, *args, **kwargs)

        patcher = mock.patch.object(backup.sqlite3, "connect", side_effect=connect)
        patcher.start()
        self.addCleanup(patcher.stop)
        return opened

    def test_sqlite_never_opens_files_in_backup_dir(self):
        conn = make_db(self.db, rows=4)
        self.addCleanup(conn.close)
        opened = self.record_sqlite_opens()
        written = backup.create_backup(self.db, self.dest)
        self.assertTrue(opened)
        for target in opened:
            self.assertNotIn(str(self.dest), target)
            self.assertNotIn(self.dest.name + "/", target)
        # The staging snapshot next to the database is gone afterward.
        self.assertEqual([p.name for p in self.tmp.iterdir() if ".staging" in p.name], [])
        self.assertEqual(written.stat().st_mode & 0o777, 0o600)
        self.assertEqual(sqlite3.connect(str(written)).execute(
            "SELECT COUNT(*) FROM thing").fetchone()[0], 4)

    def test_copy_mismatch_fails_and_cleans_up(self):
        make_db(self.db).close()
        hashes = iter(["aaa", "bbb"])
        with mock.patch.object(backup, "_sha256", side_effect=lambda p: next(hashes)):
            with self.assertRaisesMessage(backup.BackupError, "does not match"):
                backup.create_backup(self.db, self.dest)
        self.assertEqual(list(self.dest.iterdir()), [])
        self.assertEqual([p.name for p in self.tmp.iterdir()
                          if ".staging" in p.name or ".partial" in p.name], [])

    def test_stale_staging_files_are_swept(self):
        make_db(self.db).close()
        name = backup.backup_filename(datetime(2026, 12, 13, 2, 30, tzinfo=timezone.utc))
        stale = [self.tmp / f"{name}.staging", self.tmp / f"{name}.staging-journal"]
        fresh = self.tmp / (backup.backup_filename(datetime(2026, 12, 14, tzinfo=timezone.utc))
                            + ".staging")
        old = datetime.now().timestamp() - 2 * 3600
        for p in (*stale, fresh):
            p.write_bytes(b"x")
        for p in stale:
            os.utime(p, (old, old))
        with self.assertLogs("glidepath_app.backup", level="WARNING") as logs:
            backup.create_backup(self.db, self.dest)
        remaining = {p.name for p in self.tmp.iterdir()}
        for p in stale:
            self.assertNotIn(p.name, remaining)
        self.assertIn(fresh.name, remaining)
        self.assertIn("stale backup staging file", "\n".join(logs.output))

    def test_restore_never_opens_backup_file_with_sqlite(self):
        make_db(self.db, rows=3).close()
        written = backup.create_backup(self.db, self.dest)
        target = self.tmp / "restored" / "db.sqlite3"
        opened = self.record_sqlite_opens()
        backup.restore_backup(written, target)
        for path in opened:
            self.assertNotIn(str(self.dest), path)
        self.assertEqual(backup.table_counts(target), {"thing": 3})
        self.assertEqual(sorted(p.name for p in target.parent.iterdir()), ["db.sqlite3"])

    def test_paths_with_uri_special_characters(self):
        odd = self.tmp / "we?ird #dir %41"
        odd.mkdir()
        db = odd / "db?.sqlite3"
        make_db(db, rows=2).close()
        written = backup.create_backup(db, odd / "bk")
        self.assertEqual(backup.table_counts(written), {"thing": 2})
        backup.integrity_check(written)
        self.assertTrue(backup.read_only_uri(db).endswith("%3F.sqlite3?mode=ro"))
        # The read-only URI must not have created a stray file named "we".
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["we?ird #dir %41"])

    def test_backup_restore_roundtrip_into_fresh_path(self):
        conn = make_db(self.db, rows=7)
        self.addCleanup(conn.close)
        written = backup.create_backup(self.db, self.dest)
        scratch = self.tmp / "scratch" / "db.sqlite3"
        saved = backup.restore_backup(written, scratch)
        self.assertIsNone(saved)  # nothing to save for a fresh path
        self.assertEqual(backup.table_counts(scratch), {"thing": 7})
        backup.integrity_check(scratch)

    def test_restore_keeps_copy_of_current_and_removes_stale_wal(self):
        make_db(self.db, rows=2).close()
        written = backup.create_backup(self.db, self.dest)
        live = self.tmp / "live2.sqlite3"
        conn = make_db(live, rows=9)
        self.addCleanup(conn.close)
        stale = Path(str(live) + "-wal")
        saved = backup.restore_backup(written, live)
        self.assertEqual(backup.table_counts(saved)["thing"], 9)
        self.assertEqual(backup.table_counts(live)["thing"], 2)

    def test_restore_rejects_corrupt_backup_and_leaves_target(self):
        make_db(self.db, rows=4).close()
        bad = self.tmp / "bad.sqlite3"
        bad.write_bytes(b"garbage" * 500)
        with self.assertRaises(backup.BackupError):
            backup.restore_backup(bad, self.db)
        self.assertEqual(backup.table_counts(self.db)["thing"], 4)

    def test_restore_over_wal_database_with_snapshot_drops_raw_sidecars(self):
        make_db(self.db, rows=2).close()
        written = backup.create_backup(self.db, self.dest)
        live = self.tmp / "live2.sqlite3"
        conn = make_db(live, rows=5)
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("INSERT INTO thing (name) VALUES ('in wal')")
        conn.commit()
        conn.close()
        saved = backup.restore_backup(written, live)
        self.assertEqual(backup.table_counts(saved)["thing"], 6)
        self.assertFalse(Path(str(saved) + "-wal").exists())
        self.assertFalse(Path(str(saved) + ".snapshot").exists())

    def test_database_in_use_detects_open_writer(self):
        conn = make_db(self.db)
        conn.execute("BEGIN IMMEDIATE")
        self.addCleanup(conn.close)
        self.assertTrue(backup.database_in_use(self.db))
        conn.rollback()
        conn.close()
        self.assertFalse(backup.database_in_use(self.db))


def corrupt_variants(good_bytes):
    """Damaged copies of a database file, the way disks and bad copies break them."""
    return {
        "garbage": b"this is not a database\n" * 400,
        "truncated": good_bytes[:len(good_bytes) // 2],
        "zeroed header": b"\0" * 100 + good_bytes[100:],
    }


class CorruptTargetTests(SimpleTestCase):
    """restore_db must be able to replace a corrupt database: that is when
    people need it most."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)
        src = self.tmp / "src.sqlite3"
        make_db(src, rows=40, wal=False).close()
        conn = sqlite3.connect(str(src))
        conn.executemany("INSERT INTO thing (name) VALUES (?)",
                         [("x" * 500,) for _ in range(200)])
        conn.commit()
        conn.close()
        self.good_bytes = src.read_bytes()
        self.backup_file = backup.create_backup(src, self.tmp / "bk")

    def write_target(self, label, content):
        target = self.tmp / label.replace(" ", "-") / "db.sqlite3"
        target.parent.mkdir()
        target.write_bytes(content)
        return target

    def test_in_use_check_reports_unknown_and_changes_nothing(self):
        variants = {**corrupt_variants(self.good_bytes),
                    "damaged page": self.good_bytes[:8192] + b"\xff" * 4096
                    + self.good_bytes[12288:]}
        for label, content in variants.items():
            with self.subTest(label):
                target = self.write_target(label, content)
                wal = Path(str(target) + "-wal")
                wal.write_bytes(b"leftover wal bytes")
                with self.assertLogs("glidepath_app.backup", level="WARNING"):
                    self.assertIs(backup.database_in_use(target), backup.STATE_UNKNOWN)
                # A read-write probe would have truncated the -wal on close.
                self.assertEqual(target.read_bytes(), content)
                self.assertEqual(wal.read_bytes(), b"leftover wal bytes")

    def test_restore_db_requires_force_then_restores_and_keeps_raw_bytes(self):
        for label, content in corrupt_variants(self.good_bytes).items():
            with self.subTest(label):
                target = self.write_target(label, content)
                wal = Path(str(target) + "-wal")
                wal.write_bytes(b"leftover wal bytes")
                with self.assertRaisesMessage(CommandError, "--force"), \
                        self.assertLogs("glidepath_app.backup", level="WARNING"):
                    call_command("restore_db", source=str(self.backup_file),
                                 target=str(target), stdout=StringIO())
                self.assertEqual(target.read_bytes(), content)  # untouched
                self.assertEqual(wal.read_bytes(), b"leftover wal bytes")
                out = StringIO()
                with self.assertLogs("glidepath_app.backup", level="WARNING"):
                    call_command("restore_db", source=str(self.backup_file),
                                 target=str(target), force=True, stdout=out)
                self.assertIn("Restored", out.getvalue())
                self.assertEqual(backup.table_counts(target), {"thing": 240})
                backup.integrity_check(target)
                self.assertFalse(wal.exists())
                saved = next(target.parent.glob("db.sqlite3.pre-restore-*Z"))
                self.assertEqual(saved.read_bytes(), content)
                self.assertEqual(Path(str(saved) + "-wal").read_bytes(), b"leftover wal bytes")
                for p in (saved, Path(str(saved) + "-wal")):
                    self.assertEqual(p.stat().st_mode & 0o777, 0o600)
                leftovers = [p.name for p in target.parent.iterdir()
                             if p.name.endswith((".snapshot", ".restoring", "-journal"))]
                self.assertEqual(leftovers, [])

    @unittest.skipIf(os.name != "posix", "POSIX modes only")
    def test_raw_copy_is_private_under_permissive_umask(self):
        target = self.write_target("garbage", b"junk" * 1000)
        old = os.umask(0o000)
        try:
            with self.assertLogs("glidepath_app.backup", level="WARNING"):
                saved = backup.restore_backup(self.backup_file, target)
        finally:
            os.umask(old)
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        self.assertEqual(saved.read_bytes(), b"junk" * 1000)


class CommandTests(SimpleTestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)
        self.db = self.tmp / "live.sqlite3"
        make_db(self.db, rows=6).close()
        patcher = mock.patch.dict(
            "django.conf.settings.DATABASES",
            {"default": {**__import__("django.conf").conf.settings.DATABASES["default"],
                         "NAME": str(self.db)}})
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_cmd(self, *args, **kw):
        out = StringIO()
        call_command(*args, stdout=out, **kw)
        return out.getvalue()

    def test_backup_db_requires_destination(self):
        with mock.patch.dict(os.environ, {"GLIDEPATH_BACKUP_DIR": ""}):
            with self.assertRaisesMessage(CommandError, "GLIDEPATH_BACKUP_DIR"):
                self.run_cmd("backup_db")

    def test_backup_db_uses_env_dir_and_fails_on_missing_db(self):
        dest = self.tmp / "b"
        with mock.patch.dict(os.environ, {"GLIDEPATH_BACKUP_DIR": str(dest)}):
            out = self.run_cmd("backup_db")
            self.assertIn("Backup written", out)
            self.assertEqual(len(list(dest.iterdir())), 1)
            self.db.unlink()
            with self.assertRaises(CommandError):
                self.run_cmd("backup_db")

    def test_bad_retention_env_is_an_error(self):
        with mock.patch.dict(os.environ, {"GLIDEPATH_BACKUP_KEEP_DAILY": "abc"}):
            with self.assertRaises(CommandError):
                self.run_cmd("backup_db", dest=str(self.tmp / "b"))

    def test_retention_minimums_for_env_and_flags(self):
        dest = str(self.tmp / "b")
        for env in ({"GLIDEPATH_BACKUP_KEEP_DAILY": "0"},
                    {"GLIDEPATH_BACKUP_KEEP_DAILY": "-3"},
                    {"GLIDEPATH_BACKUP_KEEP_MONTHLY": "-1"}):
            with self.subTest(env), mock.patch.dict(os.environ, env):
                with self.assertRaisesMessage(CommandError, "must be at least"):
                    self.run_cmd("backup_db", dest=dest)
        for flags in ({"keep_daily": 0}, {"keep_monthly": -1}):
            with self.subTest(flags):
                with self.assertRaisesMessage(CommandError, "must be at least"):
                    self.run_cmd("backup_db", dest=dest, **flags)
        self.assertFalse((self.tmp / "b").exists())  # failed before writing
        self.run_cmd("backup_db", dest=dest, keep_daily=1, keep_monthly=0)

    def test_missing_database_names_path_and_variable(self):
        missing = self.tmp / "nowhere" / "db.sqlite3"
        with mock.patch.dict("django.conf.settings.DATABASES",
                             {"default": {"NAME": str(missing)}}), \
                mock.patch.dict(os.environ, {"GLIDEPATH_DB_PATH": ""}):
            with self.assertRaises(CommandError) as ctx:
                self.run_cmd("backup_db", dest=str(self.tmp / "b"))
        message = str(ctx.exception)
        self.assertIn(str(missing), message)
        self.assertIn("GLIDEPATH_DB_PATH", message)

    def test_full_restore_into_scratch_database(self):
        dest = self.tmp / "b"
        self.run_cmd("backup_db", dest=str(dest))
        backup_file = next(dest.iterdir())
        scratch = self.tmp / "scratch.sqlite3"
        out = self.run_cmd("restore_db", source=str(backup_file), target=str(scratch))
        self.assertIn("thing=6", out)
        self.assertIn("Stop the web and scheduler containers", out)
        self.assertIn("migrate", out)
        self.assertEqual(backup.table_counts(scratch), {"thing": 6})

    @unittest.skipIf(os.name != "posix" or os.geteuid() == 0, "needs a non-root POSIX user")
    def test_restore_into_read_only_directory_says_permissions_not_corrupt(self):
        dest = self.tmp / "b"
        self.run_cmd("backup_db", dest=str(dest))
        backup_file = next(dest.iterdir())
        locked = self.tmp / "locked"
        locked.mkdir()
        target = locked / "db.sqlite3"
        make_db(target, rows=2, wal=False).close()
        os.chmod(locked, 0o555)
        self.addCleanup(os.chmod, locked, 0o755)
        for force in (False, True):
            with self.subTest(force=force):
                with self.assertRaises(CommandError) as ctx:
                    self.run_cmd("restore_db", source=str(backup_file),
                                 target=str(target), force=force)
                message = str(ctx.exception)
                self.assertIn("not writable", message)
                self.assertNotIn("corrupt", message)
        self.assertEqual(backup.table_counts(target), {"thing": 2})

    def test_restore_refuses_when_in_use_unless_forced(self):
        dest = self.tmp / "b"
        self.run_cmd("backup_db", dest=str(dest))
        backup_file = next(dest.iterdir())
        target = self.tmp / "target.sqlite3"
        conn = make_db(target, rows=1)
        self.addCleanup(conn.close)
        conn.execute("BEGIN IMMEDIATE")
        with self.assertRaisesMessage(CommandError, "looks in use"):
            self.run_cmd("restore_db", source=str(backup_file), target=str(target))
        with mock.patch.object(backup, "database_in_use", return_value=True):
            out = self.run_cmd("restore_db", source=str(backup_file),
                               target=str(self.tmp / "other.sqlite3"), force=True)
        self.assertIn("Restored", out)
