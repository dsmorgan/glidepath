"""Fill the AccountPosition Decimal columns from the stored text.

Self-contained: the parser below is a frozen copy of money.parse_amount as of
this migration, so later changes to that module cannot change what this
migration does. Text that is blank or not a number (``--``, ``n/a``) stays
NULL, never 0, so analysis can flag the row.

Reads the table in primary-key order in batches of BATCH_SIZE and updates only
rows with at least one parseable amount, so memory stays flat on a large
database.
"""

from decimal import Decimal, InvalidOperation

from django.db import migrations

BATCH_SIZE = 1000
_LIMIT = Decimal(10) ** 14  # max_digits=20, decimal_places=6


def _parse(text):
    if text is None:
        return None
    s = str(text).strip()
    negative = False
    if s.startswith('(') and s.endswith(')'):
        negative = True
        s = s[1:-1]
    s = s.replace('−', '-').replace('$', '').replace(',', '').replace(' ', '')
    if not s:
        return None
    try:
        value = Decimal(s)
    except InvalidOperation:
        return None
    if negative:
        if value < 0:
            return None
        value = -value
    if not value.is_finite() or abs(value) >= _LIMIT:
        return None
    return value


def fill_amounts(apps, schema_editor):
    AccountPosition = apps.get_model('glidepath_app', 'AccountPosition')
    connection = schema_editor.connection
    meta = AccountPosition._meta
    qn = schema_editor.quote_name
    columns = [meta.get_field(name).column for name in
               ('quantity_decimal', 'last_price_decimal', 'current_value_decimal')]
    # One parameterized UPDATE per changed row, sent with executemany: much
    # faster on SQLite than bulk_update's CASE expressions.
    sql = 'UPDATE {} SET {} WHERE {} = %s'.format(
        qn(meta.db_table), ', '.join(f'{qn(c)} = %s' for c in columns), qn(meta.pk.column))
    rows = (AccountPosition.objects.using(connection.alias).order_by('pk')
            .values_list('pk', 'quantity', 'last_price', 'current_value'))
    last_pk = None
    with connection.cursor() as cursor:
        while True:
            page = rows if last_pk is None else rows.filter(pk__gt=last_pk)
            page = list(page[:BATCH_SIZE])
            if not page:
                break
            last_pk = page[-1][0]
            params = []
            for pk, quantity, last_price, current_value in page:
                parsed = [_parse(quantity), _parse(last_price), _parse(current_value)]
                if any(v is not None for v in parsed):
                    params.append([
                        connection.ops.adapt_decimalfield_value(v) for v in parsed
                    ] + [meta.pk.get_db_prep_value(pk, connection)])
            if params:
                cursor.executemany(sql, params)


class Migration(migrations.Migration):

    dependencies = [
        ('glidepath_app', '0033_accountposition_decimal_amounts'),
    ]

    operations = [
        # Reversing drops nothing here; reversing 0033 drops the columns.
        migrations.RunPython(fill_amounts, migrations.RunPython.noop),
    ]
