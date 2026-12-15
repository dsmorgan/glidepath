"""Tests for encrypted stored secrets (issue #104).

Every value below is a made-up placeholder; no real credentials.
"""
import base64
import importlib
from io import StringIO
from types import SimpleNamespace

from cryptography.fernet import Fernet
from django.apps import apps as django_apps
from django.core.exceptions import ImproperlyConfigured
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from . import encryption
from .forms import APISettingsForm, IdentityProviderForm
from .models import APISettings, IdentityProvider, User
from .test_config import PROD_ENV, load_settings
from .ticker_service import query_ticker, redact_secret

KEY_A = base64.urlsafe_b64encode(b'\x0a' * 32).decode()
KEY_B = base64.urlsafe_b64encode(b'\x0b' * 32).decode()

API_KEY = 'placeholder-alpha-key-123'
CLIENT_SECRET = 'placeholder-client-secret-456'

API_FIELDS = ('alpha_vantage_api_key', 'finnhub_api_key', 'polygon_api_key', 'eodhd_api_key')


def raw_column(model, field_name, pk):
    """Read a column straight from SQLite, as a copy of the database file would."""
    meta = model._meta
    quote = connection.ops.quote_name
    with connection.cursor() as cursor:
        cursor.execute(
            f'SELECT {quote(meta.get_field(field_name).column)} FROM {quote(meta.db_table)} '
            f'WHERE {quote(meta.pk.column)} = %s',
            [meta.pk.get_db_prep_value(pk, connection)],
        )
        return cursor.fetchone()[0]


def write_raw_column(model, field_name, pk, value):
    meta = model._meta
    quote = connection.ops.quote_name
    with connection.cursor() as cursor:
        cursor.execute(
            f'UPDATE {quote(meta.db_table)} SET {quote(meta.get_field(field_name).column)} = %s '
            f'WHERE {quote(meta.pk.column)} = %s',
            [value, meta.pk.get_db_prep_value(pk, connection)],
        )


def make_provider(**kwargs):
    fields = dict(
        name='Example IdP', client_id='placeholder-client-id', client_secret=CLIENT_SECRET,
        authorization_url='https://idp.example.com/authorize', token_url='https://idp.example.com/token',
        identity_path='sub', email_path='email', scopes='openid email',
    )
    fields.update(kwargs)
    return IdentityProvider.objects.create(**fields)


@override_settings(ENCRYPTION_KEYS=[KEY_A])
class EncryptedFieldStorageTests(TestCase):
    def test_database_copy_holds_no_usable_credentials(self):
        settings_row = APISettings.get_settings()
        for name in API_FIELDS:
            setattr(settings_row, name, f'{API_KEY}-{name}')
        settings_row.save()
        provider = make_provider()

        for name in API_FIELDS:
            stored = raw_column(APISettings, name, settings_row.pk)
            self.assertTrue(stored.startswith('enc:'))
            self.assertNotIn(API_KEY, stored)
        stored_secret = raw_column(IdentityProvider, 'client_secret', provider.pk)
        self.assertTrue(stored_secret.startswith('enc:'))
        self.assertNotIn(CLIENT_SECRET, stored_secret)

        # The app itself still reads the plaintext.
        self.assertEqual(APISettings.get_settings().finnhub_api_key, f'{API_KEY}-finnhub_api_key')
        self.assertEqual(IdentityProvider.objects.get(pk=provider.pk).client_secret, CLIENT_SECRET)

    def test_empty_value_stays_empty(self):
        settings_row = APISettings.get_settings()
        self.assertEqual(raw_column(APISettings, 'polygon_api_key', settings_row.pk), '')
        self.assertEqual(APISettings.get_settings().polygon_api_key, '')

    def test_each_save_uses_a_fresh_token(self):
        provider = make_provider()
        first = raw_column(IdentityProvider, 'client_secret', provider.pk)
        provider.save()
        self.assertNotEqual(first, raw_column(IdentityProvider, 'client_secret', provider.pk))

    def test_repr_hides_the_secret(self):
        provider = IdentityProvider.objects.get(pk=make_provider().pk)
        self.assertIsInstance(provider.client_secret, encryption.Secret)
        self.assertNotIn(CLIENT_SECRET, repr(provider.client_secret))
        self.assertNotIn(CLIENT_SECRET, repr({'client_secret': provider.client_secret}))
        self.assertNotIn(CLIENT_SECRET, repr(provider))
        # str() still gives the real value for the token exchange.
        self.assertEqual(str(provider.client_secret), CLIENT_SECRET)

    def test_wrong_key_reads_as_unreadable_and_keeps_ciphertext(self):
        provider = make_provider()
        stored = raw_column(IdentityProvider, 'client_secret', provider.pk)
        with override_settings(ENCRYPTION_KEYS=[KEY_B]), self.assertLogs('glidepath_app.encryption', 'ERROR') as logs:
            loaded = IdentityProvider.objects.get(pk=provider.pk)
            self.assertIsInstance(loaded.client_secret, encryption.UnreadableSecret)
            self.assertEqual(loaded.client_secret, '')
            loaded.name = 'Renamed IdP'
            loaded.save()
        self.assertNotIn(CLIENT_SECRET, ''.join(logs.output))
        # Saving under the wrong key did not destroy the stored secret.
        self.assertEqual(raw_column(IdentityProvider, 'client_secret', provider.pk), stored)
        self.assertEqual(IdentityProvider.objects.get(pk=provider.pk).client_secret, CLIENT_SECRET)

    def test_legacy_plaintext_is_readable_and_logged(self):
        provider = make_provider()
        write_raw_column(IdentityProvider, 'client_secret', provider.pk, CLIENT_SECRET)
        with self.assertLogs('glidepath_app.encryption', 'WARNING') as logs:
            self.assertEqual(IdentityProvider.objects.get(pk=provider.pk).client_secret, CLIENT_SECRET)
        self.assertIn('IdentityProvider.client_secret', logs.output[0])
        self.assertNotIn(CLIENT_SECRET, logs.output[0])

    def test_any_listed_key_decrypts_and_first_key_encrypts(self):
        provider = make_provider()  # encrypted with KEY_A
        with override_settings(ENCRYPTION_KEYS=[KEY_B, KEY_A]):
            self.assertEqual(IdentityProvider.objects.get(pk=provider.pk).client_secret, CLIENT_SECRET)
            provider.save()  # re-encrypts with KEY_B
        with override_settings(ENCRYPTION_KEYS=[KEY_B]):
            self.assertEqual(IdentityProvider.objects.get(pk=provider.pk).client_secret, CLIENT_SECRET)

    @override_settings(ENCRYPTION_KEYS=[])
    def test_development_fallback_encrypts_and_warns(self):
        encryption._warned_development_key = False
        with self.assertLogs('glidepath_app.encryption', 'WARNING') as logs:
            provider = make_provider()
        self.assertIn('GLIDEPATH_ENCRYPTION_KEY is not set', logs.output[0])
        stored = raw_column(IdentityProvider, 'client_secret', provider.pk)
        # Its own prefix: development-key data must not pass for real ciphertext.
        self.assertTrue(stored.startswith('enc-dev:'))
        self.assertNotIn(CLIENT_SECRET, stored)
        self.assertEqual(IdentityProvider.objects.get(pk=provider.pk).client_secret, CLIENT_SECRET)

    def test_development_key_value_is_unreadable_once_a_real_key_is_set(self):
        with override_settings(ENCRYPTION_KEYS=[]):
            provider = make_provider()
        stored = raw_column(IdentityProvider, 'client_secret', provider.pk)
        with self.assertLogs('glidepath_app.encryption', 'ERROR') as logs:
            loaded = IdentityProvider.objects.get(pk=provider.pk)
        self.assertIsInstance(loaded.client_secret, encryption.UnreadableSecret)
        self.assertIn('reencrypt_secrets --from-development-key', logs.output[0])
        loaded.save()
        self.assertEqual(raw_column(IdentityProvider, 'client_secret', provider.pk), stored)

    def test_loaded_value_saves_back_unchanged(self):
        provider = make_provider()
        stored = raw_column(IdentityProvider, 'client_secret', provider.pk)
        loaded = IdentityProvider.objects.get(pk=provider.pk)
        loaded.name = 'Renamed IdP'
        loaded.save()
        self.assertEqual(raw_column(IdentityProvider, 'client_secret', provider.pk), stored)

    def test_looks_like_token_separates_tokens_from_plaintext(self):
        token = Fernet(KEY_A).encrypt(b'x').decode()
        self.assertTrue(encryption.looks_like_token(token))
        for body in ('', 'notatoken', 'placeholder-secret', token[:-8], 'AAAA' + token[4:], token + '!'):
            self.assertFalse(encryption.looks_like_token(body), body)


@override_settings(ENCRYPTION_KEYS=[KEY_A])
class SerializationTests(TestCase):
    def test_dumpdata_writes_ciphertext_not_plaintext(self):
        provider = make_provider()
        stored = raw_column(IdentityProvider, 'client_secret', provider.pk)
        out = StringIO()
        call_command('dumpdata', 'glidepath_app.identityprovider', stdout=out)
        self.assertNotIn(CLIENT_SECRET, out.getvalue())
        self.assertIn(stored, out.getvalue())

    def test_dumpdata_keeps_unreadable_ciphertext(self):
        provider = make_provider()
        stored = raw_column(IdentityProvider, 'client_secret', provider.pk)
        out = StringIO()
        with override_settings(ENCRYPTION_KEYS=[KEY_B]), self.assertLogs('glidepath_app.encryption', 'ERROR'):
            call_command('dumpdata', 'glidepath_app.identityprovider', stdout=out)
        self.assertIn(stored, out.getvalue())

    def test_loaddata_keeps_stored_ciphertext(self):
        import json
        import os
        import tempfile
        provider = make_provider()
        stored = raw_column(IdentityProvider, 'client_secret', provider.pk)
        out = StringIO()
        call_command('dumpdata', 'glidepath_app.identityprovider', stdout=out)
        pk = provider.pk
        provider.delete()  # resets provider.pk
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'idp.json')
            with open(path, 'w') as fixture:
                json.dump(json.loads(out.getvalue()), fixture)
            call_command('loaddata', path, verbosity=0)
        # Not encrypted a second time: the same ciphertext, same plaintext.
        self.assertEqual(raw_column(IdentityProvider, 'client_secret', pk), stored)
        self.assertEqual(IdentityProvider.objects.get(pk=pk).client_secret, CLIENT_SECRET)

    def test_typed_value_starting_with_prefix_is_encrypted(self):
        form = IdentityProviderForm(data={
            'name': 'Example IdP', 'type': '0', 'client_id': 'placeholder-client-id',
            'client_secret': 'enc:placeholder', 'authorization_url': 'https://idp.example.com/authorize',
            'token_url': 'https://idp.example.com/token', 'identity_path': 'sub',
            'email_path': 'email', 'name_path': '', 'scopes': 'openid email',
        })
        self.assertTrue(form.is_valid(), form.errors)
        provider = form.save()
        self.assertNotEqual(raw_column(IdentityProvider, 'client_secret', provider.pk), 'enc:placeholder')
        self.assertEqual(IdentityProvider.objects.get(pk=provider.pk).client_secret, 'enc:placeholder')


@override_settings(ENCRYPTION_KEYS=[KEY_A])
class ReencryptCommandTests(TestCase):
    def test_rotation_moves_every_secret_to_the_new_key(self):
        settings_row = APISettings.get_settings()
        settings_row.eodhd_api_key = API_KEY
        settings_row.save()
        provider = make_provider()
        with override_settings(ENCRYPTION_KEYS=[KEY_B, KEY_A]):
            out = StringIO()
            call_command('reencrypt_secrets', stdout=out)
            self.assertIn('Re-encrypted 2', out.getvalue())
        with override_settings(ENCRYPTION_KEYS=[KEY_B]):
            self.assertEqual(APISettings.get_settings().eodhd_api_key, API_KEY)
            self.assertEqual(IdentityProvider.objects.get(pk=provider.pk).client_secret, CLIENT_SECRET)

    def test_plaintext_gets_encrypted(self):
        provider = make_provider()
        write_raw_column(IdentityProvider, 'client_secret', provider.pk, CLIENT_SECRET)
        call_command('reencrypt_secrets', stdout=StringIO())
        self.assertTrue(raw_column(IdentityProvider, 'client_secret', provider.pk).startswith('enc:'))

    def test_from_development_key_moves_values_to_real_key(self):
        with override_settings(ENCRYPTION_KEYS=[]):
            provider = make_provider()
        with self.assertRaisesMessage(CommandError, '--from-development-key'):
            call_command('reencrypt_secrets', stdout=StringIO())
        self.assertTrue(raw_column(IdentityProvider, 'client_secret', provider.pk).startswith('enc-dev:'))
        call_command('reencrypt_secrets', '--from-development-key', stdout=StringIO())
        self.assertTrue(raw_column(IdentityProvider, 'client_secret', provider.pk).startswith('enc:'))
        self.assertEqual(IdentityProvider.objects.get(pk=provider.pk).client_secret, CLIENT_SECRET)

    @override_settings(ENCRYPTION_KEYS=[])
    def test_from_development_key_needs_a_real_key(self):
        with self.assertRaisesMessage(CommandError, 'Set GLIDEPATH_ENCRYPTION_KEY first'):
            call_command('reencrypt_secrets', '--from-development-key', stdout=StringIO())

    def test_legacy_plaintext_with_prefix_gets_encrypted(self):
        provider = make_provider()
        write_raw_column(IdentityProvider, 'client_secret', provider.pk, 'enc:placeholder-plaintext')
        call_command('reencrypt_secrets', stdout=StringIO())
        stored = raw_column(IdentityProvider, 'client_secret', provider.pk)
        self.assertNotIn('placeholder-plaintext', stored)
        self.assertEqual(IdentityProvider.objects.get(pk=provider.pk).client_secret, 'enc:placeholder-plaintext')

    def test_all_or_nothing(self):
        settings_row = APISettings.get_settings()
        settings_row.eodhd_api_key = API_KEY
        settings_row.save()  # readable under KEY_A
        readable = raw_column(APISettings, 'eodhd_api_key', settings_row.pk)
        provider = make_provider()
        write_raw_column(  # a token under a key that is not configured
            IdentityProvider, 'client_secret', provider.pk, 'enc:' + Fernet(KEY_B).encrypt(b'x').decode(),
        )
        with override_settings(ENCRYPTION_KEYS=[KEY_A, base64.urlsafe_b64encode(b'\x0c' * 32).decode()]):
            with self.assertRaisesMessage(CommandError, 'Nothing was changed'):
                call_command('reencrypt_secrets', stdout=StringIO())
        self.assertEqual(raw_column(APISettings, 'eodhd_api_key', settings_row.pk), readable)

    def test_unreadable_secret_fails_and_is_left_alone(self):
        provider = make_provider()
        stored = raw_column(IdentityProvider, 'client_secret', provider.pk)
        with override_settings(ENCRYPTION_KEYS=[KEY_B]):
            with self.assertRaisesMessage(CommandError, 'IdentityProvider.client_secret'):
                call_command('reencrypt_secrets', stdout=StringIO())
        self.assertEqual(raw_column(IdentityProvider, 'client_secret', provider.pk), stored)


@override_settings(ENCRYPTION_KEYS=[KEY_A])
class EncryptExistingSecretsMigrationTests(TestCase):
    migration = importlib.import_module('glidepath_app.migrations.0032_encrypt_existing_secrets')
    schema_editor = SimpleNamespace(connection=connection)

    def setUp(self):
        self.settings_row = APISettings.get_settings()
        self.provider = make_provider()
        # The state before the migration: plaintext columns.
        write_raw_column(APISettings, 'alpha_vantage_api_key', self.settings_row.pk, API_KEY)
        write_raw_column(IdentityProvider, 'client_secret', self.provider.pk, CLIENT_SECRET)

    def test_forward_encrypts_plaintext_and_is_idempotent(self):
        self.migration.encrypt_plaintext(django_apps, self.schema_editor)
        stored_key = raw_column(APISettings, 'alpha_vantage_api_key', self.settings_row.pk)
        stored_secret = raw_column(IdentityProvider, 'client_secret', self.provider.pk)
        self.assertTrue(stored_key.startswith('enc:'))
        self.assertNotIn(API_KEY, stored_key)
        self.assertNotIn(CLIENT_SECRET, stored_secret)
        self.assertEqual(raw_column(APISettings, 'finnhub_api_key', self.settings_row.pk), '')

        # A second run changes nothing (no double encryption).
        self.migration.encrypt_plaintext(django_apps, self.schema_editor)
        self.assertEqual(raw_column(APISettings, 'alpha_vantage_api_key', self.settings_row.pk), stored_key)
        self.assertEqual(APISettings.get_settings().alpha_vantage_api_key, API_KEY)
        self.assertEqual(IdentityProvider.objects.get(pk=self.provider.pk).client_secret, CLIENT_SECRET)

    def test_migration_freezes_the_same_development_key(self):
        self.assertEqual(self.migration.DEVELOPMENT_KEY, encryption.DEVELOPMENT_KEY)
        self.assertEqual(self.migration.PREFIX, encryption.PREFIX)
        self.assertEqual(self.migration.DEVELOPMENT_PREFIX, encryption.DEVELOPMENT_PREFIX)

    def test_forward_without_key_uses_development_prefix(self):
        with override_settings(ENCRYPTION_KEYS=[]), self.assertLogs('glidepath_app.migrations', 'WARNING'):
            self.migration.encrypt_plaintext(django_apps, self.schema_editor)
            self.assertEqual(IdentityProvider.objects.get(pk=self.provider.pk).client_secret, CLIENT_SECRET)
        self.assertTrue(raw_column(IdentityProvider, 'client_secret', self.provider.pk).startswith('enc-dev:'))

    def test_forward_encrypts_legacy_plaintext_with_prefix(self):
        write_raw_column(IdentityProvider, 'client_secret', self.provider.pk, 'enc:placeholder-plaintext')
        self.migration.encrypt_plaintext(django_apps, self.schema_editor)
        self.assertNotIn('placeholder-plaintext', raw_column(IdentityProvider, 'client_secret', self.provider.pk))
        self.assertEqual(
            IdentityProvider.objects.get(pk=self.provider.pk).client_secret, 'enc:placeholder-plaintext',
        )

    def test_reverse_restores_plaintext(self):
        self.migration.encrypt_plaintext(django_apps, self.schema_editor)
        self.migration.decrypt_to_plaintext(django_apps, self.schema_editor)
        self.assertEqual(raw_column(APISettings, 'alpha_vantage_api_key', self.settings_row.pk), API_KEY)
        self.assertEqual(raw_column(IdentityProvider, 'client_secret', self.provider.pk), CLIENT_SECRET)

    def test_reverse_with_wrong_key_changes_nothing(self):
        self.migration.encrypt_plaintext(django_apps, self.schema_editor)
        stored_key = raw_column(APISettings, 'alpha_vantage_api_key', self.settings_row.pk)
        with override_settings(ENCRYPTION_KEYS=[KEY_B]):
            with self.assertRaises(RuntimeError):
                self.migration.decrypt_to_plaintext(django_apps, self.schema_editor)
        self.assertEqual(raw_column(APISettings, 'alpha_vantage_api_key', self.settings_row.pk), stored_key)


class EncryptionKeySettingsTests(SimpleTestCase):
    def test_production_requires_a_key(self):
        env = {k: v for k, v in PROD_ENV.items() if k != 'GLIDEPATH_ENCRYPTION_KEY'}
        with self.assertRaisesMessage(ImproperlyConfigured, 'GLIDEPATH_ENCRYPTION_KEY must be set'):
            load_settings(env)

    def test_invalid_key_is_rejected_without_echoing_it(self):
        bad = 'not-a-real-fernet-key'
        with self.assertRaises(ImproperlyConfigured) as ctx:
            load_settings({**PROD_ENV, 'GLIDEPATH_ENCRYPTION_KEY': f'{KEY_A},{bad}'})
        self.assertIn('entry 2', str(ctx.exception))
        self.assertNotIn(bad, str(ctx.exception))

    def test_comma_separated_keys_in_order(self):
        s = load_settings({**PROD_ENV, 'GLIDEPATH_ENCRYPTION_KEY': f' {KEY_B} , {KEY_A} '})
        self.assertEqual(s['ENCRYPTION_KEYS'], [KEY_B, KEY_A])

    def test_development_needs_no_key(self):
        self.assertEqual(load_settings({})['ENCRYPTION_KEYS'], [])

    def test_generation_command_in_docs_makes_a_valid_key(self):
        Fernet(base64.urlsafe_b64encode(b'\x00' * 32).decode())  # same shape as os.urandom(32)


@override_settings(ENCRYPTION_KEYS=[KEY_A])
class SecretFormTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create(username='adm', email='adm@example.com', role=0)
        session = self.client.session
        session['user_id'] = str(self.admin.id)
        session['is_admin'] = True
        session.save()
        self.settings_row = APISettings.get_settings()
        self.settings_row.alpha_vantage_api_key = API_KEY
        self.settings_row.save()

    def post_api(self, **data):
        payload = {'api_settings_submit': '1', **{name: '' for name in API_FIELDS}, **data}
        return self.client.post(reverse('settings'), payload)

    def test_settings_page_never_renders_stored_key(self):
        resp = self.client.get(reverse('settings'))
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, API_KEY)
        self.assertContains(resp, 'Not set')
        self.assertContains(resp, 'name="clear_alpha_vantage_api_key"')

    def test_empty_submission_keeps_stored_key(self):
        resp = self.post_api()
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, API_KEY)
        self.assertEqual(APISettings.get_settings().alpha_vantage_api_key, API_KEY)

    def test_new_value_replaces_and_is_not_echoed(self):
        resp = self.post_api(alpha_vantage_api_key='placeholder-new-key', finnhub_api_key='placeholder-fh')
        self.assertNotContains(resp, 'placeholder-new-key')
        row = APISettings.get_settings()
        self.assertEqual(row.alpha_vantage_api_key, 'placeholder-new-key')
        self.assertEqual(row.finnhub_api_key, 'placeholder-fh')

    def test_clear_empties_stored_key(self):
        self.post_api(clear_alpha_vantage_api_key='on')
        self.assertEqual(APISettings.get_settings().alpha_vantage_api_key, '')
        self.assertEqual(raw_column(APISettings, 'alpha_vantage_api_key', self.settings_row.pk), '')

    def test_new_value_and_clear_together_is_an_error(self):
        resp = self.post_api(alpha_vantage_api_key='placeholder-new-key', clear_alpha_vantage_api_key='on')
        self.assertContains(resp, 'not both')
        self.assertNotContains(resp, 'placeholder-new-key')
        self.assertEqual(APISettings.get_settings().alpha_vantage_api_key, API_KEY)

    def test_bound_form_never_renders_values(self):
        form = APISettingsForm({'alpha_vantage_api_key': 'placeholder-typed'}, instance=self.settings_row)
        html = str(form['alpha_vantage_api_key'])
        self.assertNotIn('placeholder-typed', html)
        self.assertNotIn(API_KEY, str(APISettingsForm(instance=self.settings_row)))
        self.assertIsNone(APISettingsForm(instance=self.settings_row)['alpha_vantage_api_key'].value())

    def test_identity_provider_page_never_renders_secret(self):
        provider = make_provider()
        resp = self.client.get(reverse('identity_provider_edit', args=[provider.id]))
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, CLIENT_SECRET)
        self.assertContains(resp, 'Stored encrypted')

    def _provider_post(self, **overrides):
        data = {
            'name': 'Example IdP', 'type': '0', 'client_id': 'placeholder-client-id',
            'client_secret': '', 'authorization_url': 'https://idp.example.com/authorize',
            'token_url': 'https://idp.example.com/token', 'identity_path': 'sub',
            'email_path': 'email', 'name_path': '', 'scopes': 'openid email',
        }
        data.update(overrides)
        return data

    def test_identity_provider_edit_with_empty_secret_keeps_it(self):
        provider = make_provider()
        resp = self.client.post(
            reverse('identity_provider_edit', args=[provider.id]),
            self._provider_post(name='Renamed IdP'),
        )
        self.assertEqual(resp.status_code, 302)
        provider.refresh_from_db()
        self.assertEqual(provider.name, 'Renamed IdP')
        self.assertEqual(provider.client_secret, CLIENT_SECRET)

    def test_identity_provider_edit_replaces_secret(self):
        provider = make_provider()
        self.client.post(
            reverse('identity_provider_edit', args=[provider.id]),
            self._provider_post(client_secret='placeholder-rotated'),
        )
        provider.refresh_from_db()
        self.assertEqual(provider.client_secret, 'placeholder-rotated')

    def test_new_identity_provider_requires_secret(self):
        resp = self.client.post(reverse('identity_provider_add'), self._provider_post())
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'This field is required.')
        self.assertFalse(IdentityProvider.objects.exists())

    def test_invalid_identity_provider_post_does_not_echo_secret(self):
        resp = self.client.post(
            reverse('identity_provider_add'),
            self._provider_post(client_secret='placeholder-typed-secret', token_url='not a url'),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, 'placeholder-typed-secret')

    def test_unreadable_secret_is_flagged_and_kept(self):
        provider = make_provider()
        stored = raw_column(IdentityProvider, 'client_secret', provider.pk)
        with override_settings(ENCRYPTION_KEYS=[KEY_B]), self.assertLogs('glidepath_app.encryption', 'ERROR'):
            form = IdentityProviderForm(instance=IdentityProvider.objects.get(pk=provider.pk))
            self.assertEqual(form.secret_states['client_secret'], 'unreadable')
            resp = self.client.post(
                reverse('identity_provider_edit', args=[provider.id]),
                self._provider_post(name='Renamed IdP'),
            )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(raw_column(IdentityProvider, 'client_secret', provider.pk), stored)

    def test_no_development_key_warning_with_a_real_key(self):
        self.assertNotContains(self.client.get(reverse('settings')), 'Development encryption key in use')

    @override_settings(ENCRYPTION_KEYS=[])
    def test_warning_while_running_without_a_key(self):
        resp = self.client.get(reverse('settings'))
        self.assertContains(resp, 'Development encryption key in use')
        self.assertContains(resp, 'is not set')

    def test_warning_while_development_key_values_remain(self):
        with override_settings(ENCRYPTION_KEYS=[]):
            make_provider()
        with self.assertLogs('glidepath_app.encryption', 'ERROR'):
            resp = self.client.get(reverse('settings'))
        self.assertContains(resp, 'Development encryption key in use')
        self.assertContains(resp, 'reencrypt_secrets --from-development-key')

    def test_non_admin_sees_only_set_state(self):
        member = User.objects.create(username='mem', email='mem@example.com', role=1)
        session = self.client.session
        session['user_id'] = str(member.id)
        session['is_admin'] = False
        session.save()
        resp = self.client.get(reverse('settings'))
        self.assertNotContains(resp, API_KEY)
        self.assertNotContains(resp, 'name="alpha_vantage_api_key"')


class TickerErrorRedactionTests(SimpleTestCase):
    def test_redact_secret_removes_raw_and_url_encoded_forms(self):
        key = 'placeholder key/+1'
        message = f'401 for url: https://api.example.com/q?apikey=placeholder+key%2F%2B1 ({key})'
        redacted = redact_secret(message, key)
        self.assertNotIn(key, redacted)
        self.assertNotIn('placeholder+key%2F%2B1', redacted)

    def test_query_ticker_redacts_key_from_errors(self):
        from unittest import mock
        api_settings = SimpleNamespace(alpha_vantage_api_key=API_KEY)
        failure = {'success': False, 'error': f'Error querying Alpha Vantage: 500 for url: ?apikey={API_KEY}'}
        with mock.patch('glidepath_app.ticker_service.query_alpha_vantage', return_value=failure):
            result = query_ticker('vti', 'alpha_vantage', api_settings)
        self.assertNotIn(API_KEY, result['error'])
        self.assertIn('[redacted]', result['error'])
