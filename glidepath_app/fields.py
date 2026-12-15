"""Model fields for Glidepath."""
from django.db import models

from . import encryption


class EncryptedTextField(models.TextField):
    """Text stored encrypted with GLIDEPATH_ENCRYPTION_KEY (see encryption.py).

    Python code sees plaintext (as ``encryption.Secret``); the column holds
    ``enc:<Fernet token>``, or ``''`` for an empty value. Lookups on the value
    never match because every encryption uses a fresh IV, so don't filter on it.
    The form layer, not this field, limits plaintext length.
    """

    description = 'Text encrypted at rest'

    def _label(self) -> str:
        model = getattr(self, 'model', None)
        return f'{model.__name__}.{self.name}' if model else self.name or 'secret'

    def from_db_value(self, value, expression, connection):
        if value is None:
            return value
        return encryption.decrypt(value, label=self._label())

    def get_prep_value(self, value):
        if isinstance(value, encryption.UnreadableSecret):
            # Keep ciphertext that the current key can't read instead of
            # overwriting it with an empty value.
            return value.stored
        value = super().get_prep_value(value)
        if value is None:
            return None
        return encryption.encrypt(value)
