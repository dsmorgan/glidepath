"""Bookmarklet import tokens (#104): hashed at rest, expiring, revocable,
scoped to the NYSaves import, created with step-up, shown once.

Every value here is a made-up placeholder.
"""
import hashlib
import io
import json
import re
import time
from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.contrib.auth import SESSION_KEY
from django.contrib.auth.hashers import PBKDF2PasswordHasher
from django.contrib.sessions.models import Session
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import import_tokens
from .auth import SIGNED_IN_AT_KEY
from .bookmarklet_testing import code_string, page_code
from .models import AccountUpload, ImportToken, User
from .test_auth import BASE_URL, PASSWORD, local_user
from .test_config import load_settings
from .views import IMPORT_TOKEN_REJECTED

SUBMIT_URL = BASE_URL + "/import/nysaves/submit/"
POSITIONS = [{"portfolio_name": "Income Portfolio", "units": "1",
              "unit_price": "10", "current_value": "10"}]


def submit(client, token, positions=POSITIONS, account_number="A1"):
    return client.post(reverse("nysaves_import_submit"), content_type="text/plain",
                       data=json.dumps({"token": token, "account_number": account_number,
                                        "account_name": "Sample Kid", "positions": positions}))


def bookmarklet_token(html):
    """The token the Send bookmarklet carries (escapejs-encoded in the page)."""
    return code_string(page_code(html, "bm-post-code"), "T")


def every_stored_value():
    """Every text value in every table: what a copy of the database file holds."""
    values = []
    with connection.cursor() as cursor:
        tables = connection.introspection.table_names(cursor)
        for table in tables:
            cursor.execute(f"SELECT * FROM {connection.ops.quote_name(table)}")
            for row in cursor.fetchall():
                values.extend(str(v) for v in row if v is not None)
    return values


class IssueTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="bm", email="bm@example.com")

    def test_database_holds_only_a_hash(self):
        row, token = import_tokens.issue(self.user, created_by=self.user, scope=ImportToken.SCOPE_NYSAVES_IMPORT)
        self.assertTrue(token.startswith(import_tokens.TOKEN_PREFIX))
        self.assertGreaterEqual(len(token), 40)
        self.assertEqual(row.token_hash, hashlib.sha256(token.encode()).hexdigest())
        self.assertEqual(row.hint, token[len(import_tokens.TOKEN_PREFIX):][:import_tokens.HINT_LENGTH])
        secret_part = token[len(import_tokens.TOKEN_PREFIX):]
        for value in every_stored_value():
            self.assertNotIn(secret_part, value)

    @override_settings(IMPORT_TOKEN_DAYS=30)
    def test_expiry_follows_the_setting(self):
        row, _token = import_tokens.issue(self.user, created_by=self.user, scope=ImportToken.SCOPE_NYSAVES_IMPORT)
        self.assertEqual(row.expires_at - row.created_at, timedelta(days=30))
        self.assertEqual(row.scope, ImportToken.SCOPE_NYSAVES_IMPORT)
        self.assertIsNone(row.last_used_at)
        self.assertIsNone(row.revoked_at)

    def test_issue_replaces_the_old_token(self):
        _old, old_token = import_tokens.issue(self.user, created_by=self.user, scope=ImportToken.SCOPE_NYSAVES_IMPORT)
        _new, new_token = import_tokens.issue(self.user, created_by=self.user, scope=ImportToken.SCOPE_NYSAVES_IMPORT)
        self.assertNotEqual(old_token, new_token)
        self.assertEqual(ImportToken.objects.filter(user=self.user).count(), 1)
        self.assertIsNone(import_tokens.authenticate(old_token, ImportToken.SCOPE_NYSAVES_IMPORT))
        self.assertEqual(import_tokens.authenticate(new_token, ImportToken.SCOPE_NYSAVES_IMPORT),
                         self.user)

    def test_tokens_are_per_user(self):
        other = User.objects.create(username="other", email="other@example.com")
        _row, mine = import_tokens.issue(self.user, created_by=self.user, scope=ImportToken.SCOPE_NYSAVES_IMPORT)
        import_tokens.issue(other, created_by=other, scope=ImportToken.SCOPE_NYSAVES_IMPORT)
        self.assertEqual(import_tokens.authenticate(mine, ImportToken.SCOPE_NYSAVES_IMPORT), self.user)


class TokenDaysSettingTests(SimpleTestCase):
    def test_default_and_range(self):
        self.assertEqual(load_settings({})["IMPORT_TOKEN_DAYS"], 90)
        self.assertEqual(load_settings({"GLIDEPATH_IMPORT_TOKEN_DAYS": "7"})["IMPORT_TOKEN_DAYS"], 7)
        for bad in ("0", "366"):
            with self.subTest(bad=bad), \
                    self.assertRaisesMessage(ImproperlyConfigured, "GLIDEPATH_IMPORT_TOKEN_DAYS"):
                load_settings({"GLIDEPATH_IMPORT_TOKEN_DAYS": bad})


class SubmitEndpointTests(TestCase):
    """The bookmarklet's POST: every rejected token gets the same 401."""

    def setUp(self):
        self.user = User.objects.create(username="bm", email="bm@example.com")
        self.row, self.token = import_tokens.issue(self.user, created_by=self.user, scope=ImportToken.SCOPE_NYSAVES_IMPORT)

    def assertRejected(self, token):
        resp = submit(self.client, token)
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.json(), {"ok": False, "error": IMPORT_TOKEN_REJECTED})
        self.assertEqual(resp["Access-Control-Allow-Origin"], "*")
        self.assertFalse(AccountUpload.objects.exists())

    def test_valid_token_imports_and_records_last_use(self):
        resp = submit(self.client, self.token)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(AccountUpload.objects.get(id=resp.json()["upload_id"]).user, self.user)
        self.row.refresh_from_db()
        self.assertAlmostEqual(self.row.last_used_at, timezone.now(), delta=timedelta(minutes=1))

    def test_surrounding_whitespace_is_ignored(self):
        self.assertEqual(submit(self.client, f"  {self.token}\n").status_code, 200)

    def test_expired_token_is_rejected(self):
        ImportToken.objects.filter(pk=self.row.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
        with self.assertLogs("glidepath_app.import_tokens", "WARNING") as logs:
            self.assertRejected(self.token)
        self.assertIn("expired", logs.output[0])
        self.row.refresh_from_db()
        self.assertIsNone(self.row.last_used_at)

    def test_revoked_token_is_rejected(self):
        import_tokens.revoke(self.user, revoked_by=self.user, scope=ImportToken.SCOPE_NYSAVES_IMPORT)
        self.assertRejected(self.token)

    def test_token_for_another_scope_is_rejected(self):
        ImportToken.objects.filter(pk=self.row.pk).update(scope="other")
        with self.assertLogs("glidepath_app.import_tokens", "WARNING") as logs:
            self.assertRejected(self.token)
        self.assertIn("wrong scope", logs.output[0])

    def test_inactive_user_is_rejected(self):
        self.user.disabled = True
        self.user.save(update_fields=["disabled"])
        self.assertRejected(self.token)

    def test_unknown_malformed_and_missing_tokens_are_rejected(self):
        for token in (import_tokens.TOKEN_PREFIX + "x" * 43, "x" * 47, self.row.token_hash,
                      "", None, 123, ["x"], {"a": 1}, import_tokens.TOKEN_PREFIX + "x" * 200):
            with self.subTest(token=token):
                self.assertRejected(token)

    def test_unknown_and_malformed_tokens_log_only_at_debug(self):
        # Anyone can send these; at INFO they could flood the container log.
        with self.assertNoLogs("glidepath_app.import_tokens", "INFO"):
            submit(self.client, import_tokens.TOKEN_PREFIX + "x" * 43)
            submit(self.client, "not-a-token")
        with self.assertLogs("glidepath_app.import_tokens", "DEBUG") as logs:
            submit(self.client, import_tokens.TOKEN_PREFIX + "x" * 43)
        self.assertIn("unknown", logs.output[0])

    def test_logs_carry_ids_never_token_text(self):
        ImportToken.objects.filter(pk=self.row.pk).update(expires_at=timezone.now() - timedelta(days=1))
        with self.assertLogs("glidepath_app", "DEBUG") as logs:
            submit(self.client, self.token)
            submit(self.client, import_tokens.TOKEN_PREFIX + "x" * 43)
            import_tokens.issue(self.user, created_by=self.user, scope=ImportToken.SCOPE_NYSAVES_IMPORT)
            import_tokens.revoke(self.user, revoked_by=self.user, scope=ImportToken.SCOPE_NYSAVES_IMPORT)
        output = "\n".join(logs.output)
        secret = self.token[len(import_tokens.TOKEN_PREFIX):]
        self.assertNotIn(secret[:import_tokens.HINT_LENGTH], output)
        self.assertNotIn(self.row.token_hash, output)
        self.assertNotIn("bm@example.com", output)
        self.assertNotIn("Sample Kid", output)
        self.assertIn(str(self.row.pk), output)
        self.assertIn(str(self.user.pk), output)


@override_settings(BASE_URL=BASE_URL)
class ImportPageTests(TestCase):
    def setUp(self):
        self.user = local_user()
        self.client.force_login(self.user)
        self.url = reverse("nysaves_import")

    def create(self, password=PASSWORD, client=None):
        return (client or self.client).post(self.url, {"create": "1", "current_password": password})

    def test_page_without_a_token(self):
        resp = self.client.get(self.url)
        self.assertContains(resp, "No token yet.")
        self.assertContains(resp, "Create token")
        self.assertNotContains(resp, 'id="bm-post"')
        self.assertContains(resp, 'id="bm-post-missing"')
        self.assertContains(resp, 'id="bm-csv"')  # the CSV bookmarklet needs no token

    def test_create_shows_the_token_once(self):
        resp = self.create()
        self.assertEqual(resp.status_code, 200)
        self.assertIn("no-store", resp["Cache-Control"])
        token = bookmarklet_token(resp.content.decode())
        row = ImportToken.objects.get(user=self.user)
        self.assertEqual(row.token_hash, import_tokens.hash_token(token))
        self.assertEqual(row.created_by, self.user)
        self.assertContains(resp, 'id="new-token-notice"')
        self.assertContains(resp, "Replace token")

        later = self.client.get(self.url).content.decode()
        secret = token[len(import_tokens.TOKEN_PREFIX):]
        self.assertNotIn(secret, later)
        self.assertNotIn('id="bm-post"', later)
        self.assertIn(import_tokens.TOKEN_PREFIX + row.hint, later)
        self.assertIn("Active", later)
        self.assertIn("Never", later)  # last used
        # Not kept in the session either.
        for session in Session.objects.all():
            self.assertNotIn(secret, json.dumps(session.get_decoded()))

    def test_submit_url_comes_from_base_url(self):
        # GLIDEPATH_BASE_URL plus the path, never the request's Host or scheme
        # (ADR-0008); https, or the NYSaves page blocks the POST as mixed content.
        with self.settings(ALLOWED_HOSTS=["testserver", "evil.example"]):
            body = self.client.post(self.url, {"create": "1", "current_password": PASSWORD},
                                    HTTP_HOST="evil.example").content.decode()
        self.assertEqual(code_string(page_code(body, "bm-post-code"), "U"), SUBMIT_URL)
        self.assertNotIn("evil.example", body)

    def test_create_needs_the_current_password(self):
        for password in ("", "wrong-placeholder"):
            with self.subTest(password=password):
                resp = self.create(password)
                self.assertEqual(resp.status_code, 200)
                self.assertContains(resp, 'id="token-message"')
                self.assertIsNone(bookmarklet_token(resp.content.decode()))
        self.assertFalse(ImportToken.objects.exists())

    def test_repeated_wrong_passwords_sign_the_session_out(self):
        # A different address each time, so the session limit trips, not
        # axes' username + IP lock.
        for n in range(5):
            resp = self.client.post(self.url, {"create": "1", "current_password": "wrong-placeholder"},
                                    REMOTE_ADDR=f"192.0.2.{n + 1}")
        self.assertRedirects(resp, reverse("login"), fetch_redirect_response=False)
        self.assertNotIn(SESSION_KEY, self.client.session)
        self.assertFalse(ImportToken.objects.exists())

    def test_user_without_a_password_needs_a_recent_sign_in(self):
        self.user.set_unusable_password()
        self.user.save()
        self.client.force_login(self.user)
        session = self.client.session
        session[SIGNED_IN_AT_KEY] = time.time() - 3600
        session.save()
        resp = self.client.get(self.url)
        self.assertNotContains(resp, 'name="current_password"')
        self.assertContains(resp, "sign in again first")
        self.create("")
        self.assertFalse(ImportToken.objects.exists())

        session = self.client.session
        session[SIGNED_IN_AT_KEY] = time.time()
        session.save()
        self.assertIsNotNone(bookmarklet_token(self.create("").content.decode()))

    def test_replace_retires_the_old_bookmarklet(self):
        old = bookmarklet_token(self.create().content.decode())
        new = bookmarklet_token(self.create().content.decode())
        self.assertNotEqual(old, new)
        self.assertEqual(submit(self.client, old).status_code, 401)
        self.assertEqual(submit(self.client, new).status_code, 200)

    def test_revoke_needs_no_step_up(self):
        token = bookmarklet_token(self.create().content.decode())
        resp = self.client.post(self.url, {"revoke": "1"})
        self.assertRedirects(resp, self.url, fetch_redirect_response=False)
        self.assertEqual(submit(self.client, token).status_code, 401)
        page = self.client.get(self.url)
        self.assertContains(page, "Revoked")
        self.assertNotContains(page, "Revoke token")
        self.assertContains(page, "Create token")

    def test_expiring_and_expired_tokens_are_flagged(self):
        self.create()
        row = ImportToken.objects.get()
        row.expires_at = timezone.now() + timedelta(days=5)
        row.save()
        self.assertContains(self.client.get(self.url), "Expires soon")
        row.expires_at = timezone.now() - timedelta(days=1)
        row.save()
        page = self.client.get(self.url)
        self.assertContains(page, "Expired")
        self.assertContains(page, "Create token")
        self.assertNotContains(page, "Revoke token")

    def test_admin_acting_as_a_user_creates_that_users_token(self):
        # Imports land in the account the admin is working in, like a CSV
        # upload; the step-up is the admin's own password.
        admin = local_user(username="admin2", email="admin2@example.com", role=User.ROLE_ADMIN)
        target = User.objects.create(username="target", email="target@example.com")
        self.client.force_login(admin)
        session = self.client.session
        session["selected_user_id"] = str(target.id)
        session.save()
        resp = self.create()
        self.assertContains(resp, "Import token for target")
        token = bookmarklet_token(resp.content.decode())
        row = ImportToken.objects.get()
        self.assertEqual((row.user, row.created_by), (target, admin))
        body = submit(self.client, token).json()
        self.assertEqual(AccountUpload.objects.get(id=body["upload_id"]).user, target)
        self.assertFalse(ImportToken.objects.filter(user=admin).exists())

    def test_end_to_end_with_the_sample_page(self):
        """Create a token on the page, take it from the Send bookmarklet, and
        import what the bookmarklet reads from the sanitized sample page."""
        token = bookmarklet_token(self.create().content.decode())
        src = (settings.BASE_DIR / "sample_input" / "sample-nysaves-account.html").read_text()
        data = json.loads(re.search(r'ko component:\s*(\{"name".*?\}\})\s*-->', src, re.S).group(1))
        account = re.search(r'unite-header-account-number">([^<]+)<', src).group(1).strip()
        positions = []
        for item in data["params"]["list"]:
            name = re.sub("<[^>]+>", "", item["item"]["toggleTitle"]).strip()
            values = {v["type"].strip(): v["definition"][0] for v in item["item"]["values"]}
            positions.append({"portfolio_name": name, "units": values["Units"],
                              "unit_price": values["Price"], "current_value": values["Current Value"]})
        resp = submit(self.client.__class__(), token, positions, account)  # no session cookie
        body = resp.json()
        self.assertTrue(body["ok"], body)
        self.assertEqual(body["matched"], 5)
        self.assertEqual(AccountUpload.objects.get(id=body["upload_id"]).user, self.user)
        self.assertIsNotNone(ImportToken.objects.get().last_used_at)
        self.assertIn("Last used", self.client.get(self.url).content.decode())


class DelegatedTokenTests(TestCase):
    """A token an admin created while acting as another user works only while
    that admin exists, is active, and is still an admin."""

    def setUp(self):
        self.admin = User.objects.create(username="adm", email="adm@example.com",
                                         role=User.ROLE_ADMIN)
        self.target = User.objects.create(username="kid", email="kid@example.com")
        _row, self.delegated = import_tokens.issue(self.target, created_by=self.admin, scope=ImportToken.SCOPE_NYSAVES_IMPORT)

    def assertRefused(self, token, reason):
        with self.assertLogs("glidepath_app.import_tokens", "WARNING") as logs:
            self.assertEqual(submit(self.client, token).status_code, 401)
        self.assertIn(reason, logs.output[0])
        self.assertNotIn("adm@example.com", logs.output[0])

    def test_works_while_the_creator_is_an_active_admin(self):
        self.assertEqual(submit(self.client, self.delegated).status_code, 200)

    def test_demoted_creator(self):
        self.admin.role = User.ROLE_USER
        self.admin.save()
        self.assertIsNotNone(ImportToken.objects.get(user=self.target).revoked_at)
        self.assertRefused(self.delegated, "revoked")

    def test_deactivated_creator(self):
        self.admin.disabled = True
        self.admin.save(update_fields=["disabled"])
        self.assertIsNotNone(ImportToken.objects.get(user=self.target).revoked_at)
        self.assertRefused(self.delegated, "revoked")

    def test_creator_changed_without_save_is_still_refused(self):
        # Queryset updates skip User.save(); authenticate() checks anyway.
        User.objects.filter(pk=self.admin.pk).update(role=User.ROLE_USER)
        self.assertRefused(self.delegated, "creator no longer an active admin")
        User.objects.filter(pk=self.admin.pk).update(role=User.ROLE_ADMIN, disabled=True)
        self.assertRefused(self.delegated, "creator no longer an active admin")

    def test_deleted_creator(self):
        self.admin.delete()
        self.assertIsNone(ImportToken.objects.get(user=self.target).created_by)
        self.assertRefused(self.delegated, "creator no longer an active admin")

    def test_own_tokens_are_unaffected(self):
        other = User.objects.create(username="other", email="other@example.com")
        _row, own = import_tokens.issue(other, created_by=other, scope=ImportToken.SCOPE_NYSAVES_IMPORT)
        _row, admins_own = import_tokens.issue(self.admin, created_by=self.admin, scope=ImportToken.SCOPE_NYSAVES_IMPORT)
        self.admin.role = User.ROLE_USER
        self.admin.save()
        self.assertEqual(submit(self.client, own).status_code, 200)
        self.assertEqual(submit(self.client, admins_own).status_code, 200)
        self.assertIsNone(ImportToken.objects.get(user=self.admin).revoked_at)

    def test_unrelated_saves_leave_tokens_alone(self):
        self.admin.name = "Renamed"
        self.admin.save()
        self.target.save()
        self.assertEqual(submit(self.client, self.delegated).status_code, 200)


class PasswordChangeRevokesTests(TestCase):
    """A password change or reset ends the user's own token and the tokens
    the user created for others as an admin; nobody else's."""

    NEW_PASSWORD = "Another-placeholder-pw-5531"

    def setUp(self):
        self.admin = local_user(username="adm", email="adm@example.com", role=User.ROLE_ADMIN)
        self.target = User.objects.create(username="kid", email="kid@example.com")
        self.bystander = User.objects.create(username="other", email="other@example.com")
        _row, self.admins_own = import_tokens.issue(self.admin, created_by=self.admin, scope=ImportToken.SCOPE_NYSAVES_IMPORT)
        _row, self.delegated = import_tokens.issue(self.target, created_by=self.admin, scope=ImportToken.SCOPE_NYSAVES_IMPORT)
        _row, self.unrelated = import_tokens.issue(self.bystander, created_by=self.bystander, scope=ImportToken.SCOPE_NYSAVES_IMPORT)

    def assertStatuses(self, own, delegated):
        self.assertEqual(submit(self.client, self.admins_own).status_code, own)
        self.assertEqual(submit(self.client, self.delegated).status_code, delegated)
        self.assertEqual(submit(Client(), self.unrelated).status_code, 200)

    def test_password_change_in_settings(self):
        self.client.force_login(self.admin)
        with self.assertLogs("glidepath_app.import_tokens", "INFO") as logs:
            resp = self.client.post(reverse("settings"), {
                "password_change_submit": "1", "old_password": PASSWORD,
                "new_password1": self.NEW_PASSWORD, "new_password2": self.NEW_PASSWORD})
        self.assertContains(resp, "Password changed")
        self.assertIn(f"password change of user {self.admin.pk}", logs.output[0])
        self.assertStatuses(401, 401)

    def test_failed_password_change_revokes_nothing(self):
        self.client.force_login(self.admin)
        self.client.post(reverse("settings"), {
            "password_change_submit": "1", "old_password": "wrong-placeholder",
            "new_password1": self.NEW_PASSWORD, "new_password2": self.NEW_PASSWORD})
        self.assertStatuses(200, 200)

    def test_admin_reset_in_the_user_form(self):
        other_admin = local_user(username="adm2", email="adm2@example.com", role=User.ROLE_ADMIN)
        self.client.force_login(other_admin)
        self.client.post(reverse("user_edit", args=[self.admin.id]), {
            "username": self.admin.username, "email": self.admin.email, "name": "",
            "role": str(User.ROLE_ADMIN), "password": self.NEW_PASSWORD})
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.check_password(self.NEW_PASSWORD))
        self.assertStatuses(401, 401)

    def test_user_form_without_a_new_password_revokes_nothing(self):
        other_admin = local_user(username="adm2", email="adm2@example.com", role=User.ROLE_ADMIN)
        self.client.force_login(other_admin)
        self.client.post(reverse("user_edit", args=[self.admin.id]), {
            "username": self.admin.username, "email": self.admin.email, "name": "Renamed",
            "role": str(User.ROLE_ADMIN), "password": ""})
        self.assertStatuses(200, 200)

    def test_manage_user_reset(self):
        with mock.patch("getpass.getpass", return_value=self.NEW_PASSWORD):
            call_command("manage_user", "--username", self.admin.username, "--email",
                         self.admin.email, "--role", "admin", stdout=io.StringIO())
        self.assertStatuses(401, 401)

    def test_django_changepassword_command(self):
        with mock.patch("getpass.getpass", return_value=self.NEW_PASSWORD):
            call_command("changepassword", self.admin.username, stdout=io.StringIO())
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.check_password(self.NEW_PASSWORD))
        self.assertStatuses(401, 401)

    def test_hash_upgrade_at_sign_in_revokes_nothing(self):
        # A hash with fewer PBKDF2 iterations than the current default gets
        # re-hashed when the password is checked; that isn't a change.
        hasher = PBKDF2PasswordHasher()
        old_hash = hasher.encode(PASSWORD, hasher.salt(), iterations=1000)
        User.objects.filter(pk=self.admin.pk).update(password=old_hash)
        resp = Client().post(reverse("login"), {"username": self.admin.username,
                                                "password": PASSWORD})
        self.assertEqual(resp.status_code, 302)
        self.admin.refresh_from_db()
        self.assertNotEqual(self.admin.password, old_hash)  # upgraded
        self.assertStatuses(200, 200)

    def test_other_saves_revoke_nothing(self):
        self.admin.name = "Renamed"
        self.admin.save()
        self.assertStatuses(200, 200)

    def test_page_says_a_password_change_revokes_the_token(self):
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse("nysaves_import")),
                            "Changing your password revokes")


class LegacyTokenMigrationTests(TransactionTestCase):
    """0040 drops the plaintext User.import_token: old tokens stop working."""

    before = [("glidepath_app", "0039_django_auth")]
    after = [("glidepath_app", "0040_import_tokens")]

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())

    def test_old_tokens_are_dropped_and_rejected(self):
        executor = MigrationExecutor(connection)
        executor.migrate(self.before)
        apps = executor.loader.project_state(self.before).apps
        OldUser = apps.get_model("glidepath_app", "User")
        legacy = "legacy-placeholder-token-1234"
        OldUser.objects.create(username="a", email="a@example.com", import_token=legacy)
        OldUser.objects.create(username="b", email="b@example.com", import_token="")

        executor = MigrationExecutor(connection)
        executor.migrate(self.after)
        with connection.cursor() as cursor:
            columns = [c.name for c in connection.introspection.get_table_description(
                cursor, "glidepath_app_user")]
        self.assertNotIn("import_token", columns)
        self.assertFalse(any(legacy in value for value in every_stored_value()))
        self.assertEqual(submit(self.client, legacy).status_code, 401)

        # And back: the column returns empty (unique only for non-blank values).
        executor = MigrationExecutor(connection)
        executor.migrate(self.before)
        apps = executor.loader.project_state(self.before).apps
        self.assertEqual(
            list(apps.get_model("glidepath_app", "User").objects.values_list("import_token", flat=True)),
            ["", ""])
