"""Hashed, expiring, revocable bookmarklet import tokens (#104).

- Creates ImportToken: a SHA-256 of each token, its scope, expiry, last use,
  and revocation. The plaintext is never stored.
- Drops User.import_token, which held tokens in plaintext. Existing tokens
  are not carried over: database backups taken before this release still
  hold them, so they must stop working. Users create a new token on the
  Import 529 page and drag the Send bookmarklet again (README release note).
"""

import django.db.models.deletion
import django.utils.timezone
import uuid
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('glidepath_app', '0039_django_auth'),
    ]

    operations = [
        migrations.CreateModel(
            name='ImportToken',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('token_hash', models.CharField(max_length=64, unique=True)),
                ('hint', models.CharField(max_length=8)),
                ('scope', models.CharField(choices=[('nysaves_import', 'NYSaves holdings import')], default='nysaves_import', max_length=32)),
                ('created_at', models.DateTimeField(default=django.utils.timezone.now)),
                ('expires_at', models.DateTimeField()),
                ('last_used_at', models.DateTimeField(blank=True, null=True)),
                ('revoked_at', models.DateTimeField(blank=True, null=True)),
                ('created_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
                ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='import_tokens', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'ordering': ['-created_at'],
            },
        ),
        migrations.RemoveConstraint(
            model_name='user',
            name='unique_import_token',
        ),
        migrations.RemoveField(
            model_name='user',
            name='import_token',
        ),
    ]
