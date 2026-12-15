# Account entity and parsed upload as-of dates (#109, ADR-0012). 0037 backfills.

import django.db.models.deletion
import django.utils.timezone
import uuid
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('glidepath_app', '0035_parse_accountposition_amounts'),
    ]

    operations = [
        migrations.AddField(
            model_name='accountupload',
            name='as_of',
            field=models.DateTimeField(db_index=True, default=django.utils.timezone.now, help_text="When the holdings were valued: the file's own date, or the upload time when the file has none (see as_of_source). Current holdings per account come from the upload with the latest as_of."),
        ),
        migrations.AddField(
            model_name='accountupload',
            name='as_of_source',
            field=models.CharField(choices=[('file', 'File date'), ('upload', 'Upload time (the source has no file date)'), ('unparsed', 'Upload time (file date not recognized)')], default='upload', max_length=20),
        ),
        migrations.CreateModel(
            name='Account',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('account_number', models.CharField(max_length=50)),
                ('name', models.CharField(blank=True, help_text='Account name from the newest snapshot.', max_length=200)),
                ('institution', models.CharField(choices=[('fidelity', 'Fidelity'), ('etrade', 'E-Trade'), ('nysaves', 'NY 529 (NYSaves)')], help_text='Where the holdings come from (the upload type).', max_length=50)),
                ('account_type', models.CharField(choices=[('retirement', 'Retirement'), ('education', 'Education / 529'), ('general', 'General')], default='retirement', max_length=20)),
                ('tax_type', models.CharField(blank=True, choices=[('', 'Not set'), ('taxable', 'Taxable'), ('traditional', 'Traditional (tax-deferred)'), ('roth', 'Roth'), ('hsa', 'HSA'), ('529', '529 plan')], max_length=20)),
                ('beneficiary', models.CharField(blank=True, help_text='529 beneficiary, when known.', max_length=200)),
                ('last_as_of', models.DateTimeField(blank=True, help_text='as_of of the newest upload holding this account; null when no upload holds it any more.', null=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='accounts', to='glidepath_app.user')),
            ],
            options={
                'ordering': ['account_number'],
                'constraints': [models.UniqueConstraint(fields=('user', 'account_number'), name='unique_account_per_user')],
            },
        ),
    ]
