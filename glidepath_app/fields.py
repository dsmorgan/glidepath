"""Model fields for Glidepath."""
from django.apps import apps
from django.db import connection, models

from . import encryption


class EncryptedTextField(models.TextField):
    """Text stored encrypted with GLIDEPATH_ENCRYPTION_KEY (see encryption.py).

    Python code sees plaintext (as ``encryption.Secret``); the column holds
    ``enc:<Fernet token>`` (``enc-dev:`` under the development key), or ``''``
    for an empty value.

    - A value read from the database is written back as the same ciphertext;
      only a newly assigned value is encrypted (with a fresh IV). Key rotation
      therefore goes through ``manage.py reencrypt_secrets``.
    - ``dumpdata`` writes the stored ciphertext, never plaintext, and
      ``loaddata`` keeps an ``enc:``/``enc-dev:`` value as-is instead of
      encrypting it again.
    - Lookups on the value never match (fresh IV per write); don't filter on it.
    - The form layer, not this field, limits plaintext length.
    """

    description = 'Text encrypted at rest'

    def _label(self) -> str:
        model = getattr(self, 'model', None)
        return f'{model.__name__}.{self.name}' if model else self.name or 'secret'

    def from_db_value(self, value, expression, connection):
        if value is None:
            return value
        return encryption.decrypt(value, label=self._label())

    def to_python(self, value):
        # Deserializers (loaddata) pass the stored column value through here.
        # Wrap ciphertext so get_prep_value writes it back unchanged. Values
        # from forms arrive as Secret (forms.SecretField) and pass through.
        if (
            isinstance(value, str)
            and not isinstance(value, (encryption.Secret, encryption.UnreadableSecret))
            and encryption.is_encrypted(value)
        ):
            return encryption.decrypt(value, label=self._label())
        return super().to_python(value)

    def get_prep_value(self, value):
        stored = getattr(value, 'stored', None)
        if isinstance(value, encryption.UnreadableSecret):
            # Keep ciphertext that the current key can't read instead of
            # overwriting it with an empty value.
            return stored
        if isinstance(value, encryption.Secret) and encryption.is_encrypted(stored):
            return stored
        value = super().get_prep_value(value)
        if value is None:
            return None
        return encryption.encrypt(value)

    def value_to_string(self, obj):
        # Serializers (dumpdata) call this: emit ciphertext, never plaintext.
        return self.get_prep_value(self.value_from_object(obj))


def encrypted_fields():
    """Yield (model, [EncryptedTextField, ...]) for every model that has some."""
    for model in apps.get_app_config('glidepath_app').get_models():
        fields = [f for f in model._meta.concrete_fields if isinstance(f, EncryptedTextField)]
        if fields:
            yield model, fields


def development_key_values_exist() -> bool:
    """True if any secret is stored under the public development key."""
    quote = connection.ops.quote_name
    with connection.cursor() as cursor:
        for model, fields in encrypted_fields():
            condition = ' OR '.join(f'{quote(f.column)} LIKE %s' for f in fields)
            cursor.execute(
                f'SELECT 1 FROM {quote(model._meta.db_table)} WHERE {condition} LIMIT 1',
                [encryption.DEVELOPMENT_PREFIX + '%'] * len(fields),
            )
            if cursor.fetchone():
                return True
    return False
