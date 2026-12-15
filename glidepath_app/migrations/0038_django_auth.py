"""Move users onto django.contrib.auth (ADR-0008).

glidepath_app.User becomes AUTH_USER_MODEL in place: same table, UUID key,
and foreign keys, so no rows are copied. The models now point their user
foreign keys at settings.AUTH_USER_MODEL, which names this same table, so the
schema of those five tables does not change.

- Adds User.last_login.
- Replaces empty passwords (users who only sign in through an identity
  provider) with unusable ones. Existing hashes came from make_password and
  carry over unchanged, so local users keep their passwords.
- Replaces the provider's endpoint URLs and identity path with an issuer URL:
  Authlib reads the endpoints and signing keys from the issuer's discovery
  document, and users are matched on the ID token's sub claim. Existing
  providers stay disabled for sign-in until an admin enters the issuer.
- Creates SignInDeviceFailure and StepUpFailure (login throttling counters,
  glidepath_app/throttle.py and auth.py).
- Deletes every session. Old sessions lack Django's auth keys, so nobody is
  signed in by them anyway; deleting them also drops the usernames and email
  addresses the old login code cached there.
"""

import uuid

import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.db import migrations, models


def set_unusable_passwords(apps, schema_editor):
    User = apps.get_model('glidepath_app', 'User')
    for user in User.objects.filter(password=''):
        user.password = make_password(None)
        user.save(update_fields=['password'])


def clear_unusable_passwords(apps, schema_editor):
    User = apps.get_model('glidepath_app', 'User')
    User.objects.filter(password__startswith='!').update(password='')


def delete_sessions(apps, schema_editor):
    apps.get_model('sessions', 'Session').objects.all().delete()


class Migration(migrations.Migration):

    dependencies = [
        ('glidepath_app', '0037_backfill_upload_as_of_and_accounts'),
        ('sessions', '0001_initial'),
    ]

    operations = [
        migrations.AddField(
            model_name='user',
            name='last_login',
            field=models.DateTimeField(blank=True, null=True, verbose_name='last login'),
        ),
        migrations.RunPython(set_unusable_passwords, clear_unusable_passwords),
        migrations.AddField(
            model_name='identityprovider',
            name='issuer',
            field=models.URLField(blank=True, help_text='OIDC issuer URL; its /.well-known/openid-configuration document names the endpoints and signing keys'),
        ),
        # Defaults first, so unapplying re-adds the columns with '' on
        # existing provider rows instead of failing on NOT NULL.
        migrations.AlterField(
            model_name='identityprovider',
            name='authorization_url',
            field=models.URLField(default=''),
        ),
        migrations.AlterField(
            model_name='identityprovider',
            name='identity_path',
            field=models.CharField(default='', help_text='JSON path to user identity in provider response', max_length=200),
        ),
        migrations.AlterField(
            model_name='identityprovider',
            name='redirect_url',
            field=models.URLField(blank=True, default=''),
        ),
        migrations.AlterField(
            model_name='identityprovider',
            name='token_url',
            field=models.URLField(default=''),
        ),
        migrations.RemoveField(
            model_name='identityprovider',
            name='authorization_url',
        ),
        migrations.RemoveField(
            model_name='identityprovider',
            name='identity_path',
        ),
        migrations.RemoveField(
            model_name='identityprovider',
            name='redirect_url',
        ),
        migrations.RemoveField(
            model_name='identityprovider',
            name='token_url',
        ),
        migrations.CreateModel(
            name='StepUpFailure',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('attempts', models.PositiveIntegerField(default=0)),
                ('last_attempt', models.DateTimeField(db_index=True, default=django.utils.timezone.now)),
                ('session', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='+', to='sessions.session')),
                ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='+', to=settings.AUTH_USER_MODEL)),
            ],
        ),
        migrations.CreateModel(
            name='SignInDeviceFailure',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('nonce', models.CharField(db_index=True, max_length=64)),
                ('attempt_time', models.DateTimeField(db_index=True, default=django.utils.timezone.now)),
                ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='+', to=settings.AUTH_USER_MODEL)),
            ],
        ),
        migrations.RunPython(delete_sessions, migrations.RunPython.noop),
    ]
