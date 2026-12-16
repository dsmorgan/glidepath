from decimal import Decimal
import uuid
from django.conf import settings
from django.contrib.auth.base_user import AbstractBaseUser, BaseUserManager
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone

from .fields import EncryptedTextField
from .money import AMOUNT_DECIMAL_PLACES, AMOUNT_MAX_DIGITS, parse_amount
from .timeutil import current_calendar_year


# Account types shared across Portfolio, RuleSet, and AccountUpload. Defined once
# here so the choices stay consistent everywhere they are referenced.
ACCOUNT_TYPE_CHOICES = [
    ('retirement', 'Retirement'),
    ('education', 'Education / 529'),
    ('general', 'General'),
]


class RuleSet(models.Model):
    name = models.CharField(max_length=100, unique=True)
    account_type = models.CharField(
        max_length=20, choices=ACCOUNT_TYPE_CHOICES, default='retirement',
        help_text="Which kind of portfolio this rule set applies to. The age-band "
                  "fields are years relative to the milestone (negative = before, "
                  "0 = the milestone, positive = after); for education the milestone "
                  "is college enrollment."
    )
    description = models.TextField(blank=True)

    def __str__(self) -> str:
        return self.name


class AssetClass(models.Model):
    name = models.CharField(max_length=50, unique=True)

    def __str__(self) -> str:
        return self.name


class AssetCategory(models.Model):
    name = models.CharField(max_length=100)
    asset_class = models.ForeignKey(
        AssetClass, on_delete=models.CASCADE, related_name="categories"
    )

    class Meta:
        unique_together = ("name", "asset_class")

    def __str__(self) -> str:
        return f"{self.asset_class.name}: {self.name}"


class GlidepathRule(models.Model):
    ruleset = models.ForeignKey(
        RuleSet, related_name="rules", on_delete=models.CASCADE, null=True
    )
    gt_retire_age = models.IntegerField()
    lt_retire_age = models.IntegerField()

    class Meta:
        unique_together = ("ruleset", "gt_retire_age", "lt_retire_age")
        ordering = ["ruleset", "gt_retire_age", "lt_retire_age"]

    def save(self, *args, **kwargs):
        self.gt_retire_age = max(-100, self.gt_retire_age)
        self.lt_retire_age = min(100, self.lt_retire_age)
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.gt_retire_age} to {self.lt_retire_age}"


class ClassAllocation(models.Model):
    rule = models.ForeignKey(
        GlidepathRule, related_name="class_allocations", on_delete=models.CASCADE
    )
    asset_class = models.ForeignKey(AssetClass, on_delete=models.CASCADE)
    percentage = models.DecimalField(max_digits=5, decimal_places=2)

    class Meta:
        unique_together = ("rule", "asset_class")

    def __str__(self) -> str:
        return f"{self.asset_class.name}: {self.percentage}%"


class CategoryAllocation(models.Model):
    rule = models.ForeignKey(
        GlidepathRule, related_name="category_allocations", on_delete=models.CASCADE
    )
    asset_category = models.ForeignKey(AssetCategory, on_delete=models.CASCADE)
    percentage = models.DecimalField(max_digits=5, decimal_places=2)

    class Meta:
        unique_together = ("rule", "asset_category")

    def __str__(self) -> str:
        return f"{self.asset_category}: {self.percentage}%"


class APISettings(models.Model):
    """Stores API keys and settings for financial data sources.

    The keys are encrypted at rest (EncryptedTextField, GLIDEPATH_ENCRYPTION_KEY).
    """
    # Only one row should exist in this table
    id = models.AutoField(primary_key=True)

    # Alpha Vantage
    alpha_vantage_api_key = EncryptedTextField(blank=True, default='')

    # Finnhub
    finnhub_api_key = EncryptedTextField(blank=True, default='')

    # Polygon.io
    polygon_api_key = EncryptedTextField(blank=True, default='')

    # EODHD
    eodhd_api_key = EncryptedTextField(blank=True, default='')

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "API Settings"
        verbose_name_plural = "API Settings"

    def __str__(self) -> str:
        return "API Settings"

    @classmethod
    def get_settings(cls):
        """Get or create the singleton settings instance."""
        settings, created = cls.objects.get_or_create(pk=1)
        return settings


class Fund(models.Model):
    """Stores investment fund information including ticker, name, and category."""
    ticker = models.CharField(max_length=20, unique=True)
    name = models.CharField(max_length=200)
    category = models.ForeignKey(
        AssetCategory, on_delete=models.CASCADE, related_name="funds",
        null=True, blank=True
    )
    preference = models.IntegerField(
        default=99,
        help_text="Display order and recommendation priority (1-10 = recommended, lower = higher priority)"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["ticker"]

    def __str__(self) -> str:
        return f"{self.ticker} - {self.name}"

    def is_recommended(self):
        """Returns True if this fund is recommended (preference 1-10)."""
        return self.preference is not None and 1 <= self.preference <= 10

    def get_sort_preference(self):
        """Returns the preference value for sorting, treating NULL as 256."""
        return self.preference if self.preference is not None else 256


class FundProvider(models.Model):
    """An institution that offers virtual funds (e.g. a 529 plan)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=200)                       # "NY 529 Direct Plan"
    slug = models.CharField(max_length=50, unique=True)           # "nysaves"
    price_source_url = models.URLField(blank=True)                # Public price page URL
    price_scraper = models.CharField(
        max_length=50, blank=True,
        help_text="Scraper identifier dispatched by scraper_service (e.g. 'nysaves')."
    )
    notes = models.TextField(blank=True)
    last_price_refresh = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name


class VirtualFund(models.Model):
    """A non-publicly-traded fund product (e.g. a NY 529 portfolio)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    provider = models.ForeignKey(
        FundProvider, on_delete=models.CASCADE, related_name="virtual_funds"
    )
    name = models.CharField(max_length=200)        # "NY 529 Growth Stock Index Portfolio"
    slug = models.CharField(max_length=100)        # "growth-stock-index"
    unit_price = models.DecimalField(max_digits=12, decimal_places=4, null=True, blank=True)
    price_as_of = models.DateField(null=True, blank=True)
    is_active = models.BooleanField(default=True)  # Hide retired funds
    notes = models.TextField(blank=True)           # E.g. underlying Vanguard fund name
    # A unit price an admin accepted although it was more than
    # PRICE_CHANGE_LIMIT from holdings' imported prices (ADR-0014). Holdings
    # imported before accepted_price_as_of may use a newer price that is
    # within the limit of this one.
    accepted_unit_price = models.DecimalField(
        max_digits=12, decimal_places=4, null=True, blank=True)
    accepted_price_as_of = models.DateField(null=True, blank=True)
    price_accepted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = ("provider", "slug")
        ordering = ["provider", "name"]

    def __str__(self) -> str:
        return f"{self.provider.name}: {self.name}"

    def composition_total(self) -> Decimal:
        """Sum of the composition percentages for this fund."""
        total = self.composition.aggregate(total=models.Sum("percentage"))["total"]
        return total or Decimal("0")

    @property
    def price_accepted(self) -> bool:
        """True when the current unit price is the one an admin accepted."""
        return (self.accepted_unit_price is not None
                and self.accepted_unit_price == self.unit_price
                and self.accepted_price_as_of == self.price_as_of)


class VirtualFundComposition(models.Model):
    """The asset-category breakdown for a virtual fund. Percentages must sum to 100."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    virtual_fund = models.ForeignKey(
        VirtualFund, on_delete=models.CASCADE, related_name="composition"
    )
    asset_category = models.ForeignKey(AssetCategory, on_delete=models.CASCADE)
    percentage = models.DecimalField(max_digits=5, decimal_places=2)  # e.g. 36.00
    preference = models.IntegerField(
        null=True, blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(10)],
        help_text=(
            "Recommendation rank for this fund within this category "
            "(1-10, lower = preferred). Unranked funds fall back to "
            "composition-percentage order."
        ),
    )

    class Meta:
        unique_together = ("virtual_fund", "asset_category")

    def __str__(self) -> str:
        return f"{self.virtual_fund.name} -> {self.asset_category}: {self.percentage}%"


class IdentityProvider(models.Model):
    """An OpenID Connect provider users can sign in with (ADR-0008).

    Authlib reads the provider's endpoints and signing keys from the discovery
    document under ``issuer``. Users are matched on provider plus the ID
    token's ``sub`` claim only.
    """

    PROVIDER_TYPE_CHOICES = [
        (0, "OAuth2/OIDC"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=100, unique=True)
    type = models.IntegerField(choices=PROVIDER_TYPE_CHOICES, default=0)
    issuer = models.URLField(
        blank=True,
        help_text="OIDC issuer URL; its /.well-known/openid-configuration document "
                  "names the endpoints and signing keys",
    )
    auto_provision_users = models.BooleanField(default=False)
    disabled = models.BooleanField(default=False, help_text="Prevents new logins from this provider")
    client_id = models.CharField(max_length=500)
    client_secret = EncryptedTextField()
    email_path = models.CharField(max_length=200, help_text="JSON path to email in provider response")
    name_path = models.CharField(max_length=200, blank=True, help_text="JSON path to name in provider response")
    scopes = models.CharField(max_length=500, help_text="Space-separated OAuth scopes")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name


class UserManager(BaseUserManager):
    """Creates users for Django's auth tools (createsuperuser, tests)."""

    def create_user(self, username, email, password=None, **extra_fields):
        user = self.model(username=username, email=self.normalize_email(email), **extra_fields)
        # None leaves an unusable password: the user can't sign in locally.
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, username, email, password=None, **extra_fields):
        extra_fields.setdefault("role", User.ROLE_ADMIN)
        return self.create_user(username, email, password, **extra_fields)


class User(AbstractBaseUser):
    """A Glidepath account, and Django's user model (AUTH_USER_MODEL, ADR-0008).

    Keeps its own table, UUID key, ``role`` (ADR-0007), and ``disabled`` flag;
    ``is_active`` is ``not disabled``. A local password is optional: users
    who only sign in through an identity provider have an unusable one.
    """

    ROLE_ADMIN = 0
    ROLE_USER = 1
    ROLE_CHOICES = [
        (ROLE_ADMIN, "Administrator"),
        (ROLE_USER, "User"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    username = models.CharField(max_length=150, unique=True)
    email = models.EmailField(unique=True)
    name = models.CharField(max_length=200, blank=True)
    identity_provider = models.ForeignKey(
        IdentityProvider, on_delete=models.SET_NULL, null=True, blank=True, related_name="users"
    )
    external_provider_id = models.CharField(
        max_length=500,
        blank=True,
        help_text="External user ID from OAuth provider (e.g., sub claim, username)"
    )
    role = models.IntegerField(choices=ROLE_CHOICES, default=1)
    disabled = models.BooleanField(default=False)
    # Overrides AbstractBaseUser.password to keep the existing column. Django
    # password hash; unusable ("!...") for users without a local password.
    password = models.CharField(max_length=255, blank=True, help_text="Only used for internal users")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["username"]
        constraints = [
            models.UniqueConstraint(
                fields=['identity_provider', 'external_provider_id'],
                condition=models.Q(identity_provider__isnull=False, external_provider_id__gt=''),
                name='unique_provider_external_id'
            ),
        ]

    objects = UserManager()

    USERNAME_FIELD = "username"
    EMAIL_FIELD = "email"
    REQUIRED_FIELDS = ["email"]

    def __str__(self) -> str:
        return self.username

    def save(self, *args, **kwargs):
        # set_password() leaves the raw password in _password until the save
        # (which clears it), so this is true exactly when a password was set:
        # Settings, the admin user form, manage_user, `manage.py
        # changepassword`. A hash upgrade at sign-in clears _password before
        # saving, so it doesn't count.
        password_changed = self._password is not None
        super().save(*args, **kwargs)
        if password_changed:
            from .import_tokens import revoke_for_password_change
            revoke_for_password_change(self)
        # An admin's import tokens for other users (created while acting as
        # them) end when the admin is demoted or disabled (#104).
        # import_tokens.authenticate also refuses them, which covers
        # queryset updates and deleted admins.
        update_fields = kwargs.get('update_fields')
        if (not self.is_admin() or self.disabled) and (
                update_fields is None or {'role', 'disabled'} & set(update_fields)):
            ImportToken.objects.filter(created_by=self, revoked_at__isnull=True) \
                .exclude(user=self).update(revoked_at=timezone.now())

    @property
    def is_active(self) -> bool:
        """Django's auth backends refuse inactive users, and
        AuthenticationMiddleware signs them out on their next request."""
        return not self.disabled

    def is_admin(self) -> bool:
        """Check if user is an administrator."""
        return self.role == self.ROLE_ADMIN

    def is_internal_user(self) -> bool:
        """Check if user is an internal (non-identity provider) user."""
        return self.identity_provider is None


class ImportToken(models.Model):
    """A bearer token for a bookmarklet holdings import (#104, #128).

    Only a SHA-256 of the token is stored, so a copy of the database yields
    no usable token; the plaintext is shown once, when it is created. A token
    works only for its scope, one import source's endpoint (ADR-0016), until
    it expires or is revoked, and only while its user is active. Each user
    has at most one per scope; issuing a new one deletes the old. See
    import_tokens.py.
    """
    SCOPE_NYSAVES_IMPORT = 'nysaves_import'
    SCOPE_FIDELITY_IMPORT = 'fidelity_import'
    SCOPE_CHOICES = [
        (SCOPE_NYSAVES_IMPORT, 'NYSaves holdings import'),
        (SCOPE_FIDELITY_IMPORT, 'Fidelity holdings import'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                             related_name='import_tokens')
    # Who created it: the user, or an admin acting as them.
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                                   null=True, blank=True, related_name='+')
    token_hash = models.CharField(max_length=64, unique=True)
    # The first characters after the prefix, so the user can tell tokens apart.
    hint = models.CharField(max_length=8)
    scope = models.CharField(max_length=32, choices=SCOPE_CHOICES, default=SCOPE_NYSAVES_IMPORT)
    created_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(fields=['user', 'scope'], name='one_import_token_per_scope'),
        ]

    def __str__(self) -> str:
        return f'import token {self.pk}'

    def is_usable(self, now=None) -> bool:
        now = now or timezone.now()
        return self.revoked_at is None and self.expires_at > now


class StepUpFailure(models.Model):
    """Wrong current passwords entered in one signed-in session (step-up,
    password change). auth.password_matches reserves an attempt here with an
    atomic increment before it checks the password, so parallel requests
    can't get past SESSION_PASSWORD_FAILURE_LIMIT. The row lives exactly as
    long as its session: deleting the session (logout, a password change
    cycling the key, clearsessions) deletes it, and nothing purges it by age,
    so a stolen long-lived session never gets fresh guesses."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='+')
    session = models.OneToOneField('sessions.Session', on_delete=models.CASCADE, related_name='+')
    attempts = models.PositiveIntegerField(default=0)
    last_attempt = models.DateTimeField(default=timezone.now, db_index=True)


class SignInDeviceFailure(models.Model):
    """A failed local sign-in that carried a valid device cookie
    (auth.DEVICE_COOKIE). throttle.py stops exempting a cookie from the
    username-wide lock after DEVICE_FAILURE_LIMIT of these in the window,
    and prunes older rows."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='+')
    nonce = models.CharField(max_length=64, db_index=True)
    attempt_time = models.DateTimeField(default=timezone.now, db_index=True)

class AccountUpload(models.Model):
    """Stores metadata about uploaded account position CSV files."""

    UPLOAD_TYPE_CHOICES = [
        ('fidelity', 'Fidelity'),
        ('etrade', 'E-Trade'),
        ('nysaves', 'NY 529 (NYSaves)'),
        # future: ('vanguard_529', 'Vanguard 529'), ('fidelity_529', 'Fidelity 529')
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="account_uploads")
    upload_datetime = models.DateTimeField(auto_now_add=True)
    file_datetime = models.CharField(max_length=200, help_text="Raw date/time string from CSV file")
    as_of = models.DateTimeField(
        default=timezone.now, db_index=True,
        help_text="When the holdings were valued: the file's own date, or the "
                  "upload time when the file has none (see as_of_source). Current "
                  "holdings per account come from the upload with the latest as_of."
    )
    as_of_source = models.CharField(
        max_length=20, default='upload',
        choices=[
            ('file', 'File date'),
            ('upload', 'Upload time (the source has no file date)'),
            ('unparsed', 'Upload time (file date not recognized)'),
        ],
    )
    upload_type = models.CharField(max_length=50, choices=UPLOAD_TYPE_CHOICES)
    account_type = models.CharField(
        max_length=20, choices=ACCOUNT_TYPE_CHOICES, default='retirement'
    )
    fund_provider = models.ForeignKey(
        FundProvider, on_delete=models.SET_NULL, null=True, blank=True,
        help_text="Set for virtual-fund uploads (e.g. 529 plans)."
    )
    filename = models.CharField(max_length=255)
    entry_count = models.IntegerField(default=0)

    class Meta:
        ordering = ["-upload_datetime"]

    def __str__(self) -> str:
        return f"{self.user.username} - {self.filename} ({self.upload_datetime})"


class AccountPosition(models.Model):
    """Stores individual position records from account CSV uploads."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    upload = models.ForeignKey(AccountUpload, on_delete=models.CASCADE, related_name="positions")
    virtual_fund = models.ForeignKey(
        VirtualFund, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="positions",
        help_text="Set for virtual-fund (e.g. 529) positions; null for real-ticker positions."
    )
    account_number = models.CharField(max_length=50)
    account_name = models.CharField(max_length=200)
    symbol = models.CharField(max_length=50)  # Normalized symbol (virtual fund slug for 529 positions)
    description = models.CharField(max_length=500)
    quantity = models.CharField(max_length=50, blank=True)
    last_price = models.CharField(max_length=50, blank=True)
    last_price_change = models.CharField(max_length=50, blank=True)
    current_value = models.CharField(max_length=50, blank=True)
    todays_gain_loss_dollar = models.CharField(max_length=50, blank=True)
    todays_gain_loss_percent = models.CharField(max_length=50, blank=True)
    total_gain_loss_dollar = models.CharField(max_length=50, blank=True)
    total_gain_loss_percent = models.CharField(max_length=50, blank=True)
    percent_of_account = models.CharField(max_length=50, blank=True)
    cost_basis_total = models.CharField(max_length=50, blank=True)
    average_cost_basis = models.CharField(max_length=50, blank=True)
    type = models.CharField(max_length=50, blank=True)
    price_as_of = models.DateField(
        null=True, blank=True,
        help_text="Date of the unit price behind current_value when it isn't the "
                  "holdings date: a NYSaves row valued at the fund's stored price. "
                  "NULL means the holdings date (ADR-0014)."
    )

    # Parsed once from quantity / last_price / current_value when the row is
    # saved (see save()). NULL means the text was blank or not a number, so
    # analysis flags the row instead of counting it as $0. The text columns
    # stay as the brokerage's original display/audit copy.
    quantity_decimal = models.DecimalField(
        max_digits=AMOUNT_MAX_DIGITS, decimal_places=AMOUNT_DECIMAL_PLACES,
        null=True, blank=True, editable=False,
    )
    last_price_decimal = models.DecimalField(
        max_digits=AMOUNT_MAX_DIGITS, decimal_places=AMOUNT_DECIMAL_PLACES,
        null=True, blank=True, editable=False,
    )
    current_value_decimal = models.DecimalField(
        max_digits=AMOUNT_MAX_DIGITS, decimal_places=AMOUNT_DECIMAL_PLACES,
        null=True, blank=True, editable=False,
    )

    # text column -> Decimal column parsed from it
    AMOUNT_FIELDS = {
        "quantity": "quantity_decimal",
        "last_price": "last_price_decimal",
        "current_value": "current_value_decimal",
    }

    class Meta:
        ordering = ["upload", "account_number", "symbol"]

    def __str__(self) -> str:
        return f"{self.symbol} - {self.account_number}"

    def save(self, *args, **kwargs):
        # The Decimal columns always mirror the text, so every ORM write path
        # (importers, tests, the shell) keeps them in sync. bulk_create() and
        # QuerySet.update() skip save(): set the Decimal columns yourself there.
        for text_field, decimal_field in self.AMOUNT_FIELDS.items():
            setattr(self, decimal_field, parse_amount(getattr(self, text_field)))
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            extra = [d for t, d in self.AMOUNT_FIELDS.items() if t in update_fields]
            kwargs["update_fields"] = list(update_fields) + extra
        super().save(*args, **kwargs)

    @property
    def is_valued(self) -> bool:
        """False when current_value is blank or could not be read as a number."""
        return self.current_value_decimal is not None


class Account(models.Model):
    """One brokerage or 529 account a user holds, keyed like every other
    account reference in Glidepath: (owner, account number as stored on the
    positions). Holdings still live on AccountPosition; ``sync_accounts`` in
    account_services keeps these rows and ``last_as_of`` in step with the
    uploads."""

    TAX_TYPE_CHOICES = [
        ('', 'Not set'),
        ('taxable', 'Taxable'),
        ('traditional', 'Traditional (tax-deferred)'),
        ('roth', 'Roth'),
        ('hsa', 'HSA'),
        ('529', '529 plan'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="accounts")
    account_number = models.CharField(max_length=50)
    name = models.CharField(max_length=200, blank=True,
                            help_text="Account name from the newest snapshot.")
    institution = models.CharField(
        max_length=50, choices=AccountUpload.UPLOAD_TYPE_CHOICES,
        help_text="Where the holdings come from (the upload type)."
    )
    account_type = models.CharField(
        max_length=20, choices=ACCOUNT_TYPE_CHOICES, default='retirement'
    )
    tax_type = models.CharField(max_length=20, choices=TAX_TYPE_CHOICES, blank=True)
    beneficiary = models.CharField(max_length=200, blank=True,
                                   help_text="529 beneficiary, when known.")
    last_as_of = models.DateTimeField(
        null=True, blank=True,
        help_text="as_of of the newest upload holding this account; null when "
                  "no upload holds it any more."
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "account_number"],
                                    name="unique_account_per_user"),
        ]
        ordering = ["account_number"]

    def __str__(self) -> str:
        return f"{self.user.username} - {self.account_number}"


class Portfolio(models.Model):
    """Stores portfolio configurations for grouping account positions."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="portfolios")
    name = models.CharField(max_length=200)
    ruleset = models.ForeignKey(
        RuleSet, on_delete=models.SET_NULL, null=True, blank=True, related_name="portfolios"
    )
    account_type = models.CharField(
        max_length=20, choices=ACCOUNT_TYPE_CHOICES, default='retirement'
    )
    year_born = models.IntegerField(
        null=True, blank=True,
        help_text="Birth year. Retirement: the saver's; education: the student's."
    )
    retirement_age = models.IntegerField(null=True, blank=True, help_text="Target retirement age for allocation")

    # --- Education-specific fields (null for retirement portfolios) ---
    enrollment_age = models.IntegerField(
        null=True, blank=True,
        help_text="Age at which the student starts college (the glide path's year 0)."
    )
    college_duration_years = models.IntegerField(
        default=4, help_text="Number of years funds will be withdrawn for school"
    )
    annual_withdrawal = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True,
        help_text="Fixed dollar amount withdrawn per year of school"
    )
    annual_contribution = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True,
        help_text="Annual savings contribution to this portfolio (also used by retirement projections)"
    )
    return_assumption = models.DecimalField(
        max_digits=5, decimal_places=2, null=True, blank=True,
        help_text="Annual return assumption percentage used for projection (e.g. 6.00)"
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("user", "name")
        ordering = ["name"]

    def __str__(self) -> str:
        return f"{self.user.username} - {self.name}"

    @property
    def years_to_enrollment(self):
        """Years until the student starts college, derived from birth year + enrollment age.

        Positive = enrollment is still ahead (accumulation); negative = already
        enrolled. None when either input is unset. This is the time-to-event horizon
        the projection uses; it is the negation of the glide-path time window (years
        *from* enrollment), keeping education aligned with the retirement model.
        """
        if self.year_born is None or self.enrollment_age is None:
            return None
        return self.year_born + self.enrollment_age - current_calendar_year()

    def get_balance_info(self):
        """
        Returns portfolio balance and metadata.
        Reuses existing get_portfolio_analysis() logic.

        Returns:
            dict with keys: total_balance, allocation, as_of (the oldest
            current snapshot's date), as_of_days, as_of_stale, as_of_missing,
            priced_as_of (the oldest refreshed 529 price date used, or None),
            priced_partly (other holdings kept imported values),
            price_notes (newer 529 prices not used, and why),
            unmapped_positions (list of {'symbol', 'account_number', 'value'}),
            unvalued_positions (list of {'account_number', 'ticker', 'text'}:
            holdings whose value is blank or unreadable, left out of the balance),
            excluded_positions (list of {'account_number', 'ticker', 'value'}:
            holdings in member accounts that no portfolio includes)
        """
        from .account_services import get_portfolio_analysis
        from .file_dates import age_days

        analysis = get_portfolio_analysis(self)
        as_of = analysis.get('as_of')

        # get_portfolio_analysis puts symbols missing from the fund list in an
        # "Unknown" asset class and funds without a category in "Other"; both
        # lack an asset category. Cash-like symbols (SPAXX, CORE, ...) are
        # expected to be absent from the fund list, so they are not reported.
        from .account_services import is_cash_like_symbol
        unmapped_positions = [
            {
                'symbol': symbol['ticker'],
                'account_number': symbol['account_number'],
                'value': symbol['value'],
            }
            for detail in analysis.get('category_details', [])
            if detail['asset_class'] in ('Unknown', 'Other')
            for symbol in detail['symbols']
            if not is_cash_like_symbol(symbol['ticker'] or '')
        ] + [
            # Negative unmapped positions are kept out of the allocation but
            # are still unmapped.
            {'symbol': p['ticker'], 'account_number': p['account_number'], 'value': p['value']}
            for p in analysis.get('unmapped_negative', [])
            if not is_cash_like_symbol(p['ticker'] or '')
        ]

        return {
            'total_balance': analysis.get('total_value', 0),
            # Pending activity and unmapped negative positions are part of
            # total_balance but are not allocated.
            'pending_total': analysis.get('pending_total', 0),
            'unmapped_negative_total': analysis.get('unmapped_negative_total', 0),
            # Current dollar value by asset class (includes "Other"/"Unknown").
            'allocation': analysis.get('class_breakdown', {}),
            'as_of': as_of,
            'as_of_days': age_days(as_of),
            'as_of_stale': analysis.get('as_of_stale', False),
            'as_of_missing': analysis.get('as_of_missing', False),
            'priced_as_of': analysis.get('priced_as_of'),
            'priced_partly': analysis.get('priced_partly', False),
            'unmapped_positions': unmapped_positions,
            'unvalued_positions': analysis.get('unvalued', []),
            # Holdings in member accounts that no portfolio includes (#113).
            'excluded_positions': analysis.get('excluded_holdings', []),
            # Newer 529 prices not used, and why (ADR-0014).
            'price_notes': analysis.get('price_notes', []),
        }

    def get_current_age(self):
        """
        Calculate current age from year_born.

        Returns:
            int: current age, or None if year_born not set
        """
        if not self.year_born:
            return None
        return current_calendar_year() - self.year_born

    def get_years_to_retirement(self):
        """
        Calculate years until retirement.

        Returns:
            int: years to retirement, or None if age data not available
        """
        current_age = self.get_current_age()
        if current_age is None or self.retirement_age is None:
            return None
        return self.retirement_age - current_age


class PortfolioItem(models.Model):
    """Stores which account+symbol combinations are included in a portfolio."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    portfolio = models.ForeignKey(Portfolio, on_delete=models.CASCADE, related_name="items")
    account_number = models.CharField(max_length=50)
    symbol = models.CharField(max_length=50)

    class Meta:
        unique_together = ("portfolio", "account_number", "symbol")
        ordering = ["account_number", "symbol"]

    def __str__(self) -> str:
        return f"{self.portfolio.name} - {self.account_number} - {self.symbol}"


class PortfolioAccount(models.Model):
    """A whole account in a portfolio, including holdings it gains later (#113).

    The portfolio takes every position in the account's current snapshot, so
    a fund bought after the portfolio was set up counts without editing it.
    PortfolioItem rows remain the symbol-level alternative. The account must
    belong to the portfolio's owner; the views only offer the owner's
    accounts, and ``account_services.portfolio_membership`` ignores any row
    that crosses owners.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    portfolio = models.ForeignKey(Portfolio, on_delete=models.CASCADE,
                                  related_name="account_members")
    account = models.ForeignKey(Account, on_delete=models.CASCADE,
                                related_name="portfolio_memberships")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["portfolio", "account"],
                                    name="unique_portfolio_account"),
        ]
        ordering = ["account__account_number"]

    def __str__(self) -> str:
        # pk only: account numbers and portfolio names stay out of logs.
        return f"PortfolioAccount {self.pk}"


class HistoricalValue(models.Model):
    """A year-end (Dec 31) value: an account entry (account_number only), a
    holding entry (account_number and symbol: one holding in one account), or
    a fund entry (symbol only: a user-wide total, kept for backfills).

    At least one of account_number/symbol is set; one value per (user, year,
    account_number, symbol). capture_year_end_values records an account entry
    and one holding entry per holding. history_service sums a portfolio-year
    by its members (ADR-0015): an account entry for an account held whole,
    holding entries for one held in part.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="historical_values")
    year = models.IntegerField(help_text="Value as of Dec 31 of this year.")
    account_number = models.CharField(max_length=50, blank=True, default="")
    symbol = models.CharField(max_length=50, blank=True, default="")
    value = models.DecimalField(max_digits=14, decimal_places=2)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-year", "account_number", "symbol"]
        constraints = [
            models.CheckConstraint(
                name="historicalvalue_account_or_symbol",
                condition=~models.Q(account_number="") | ~models.Q(symbol=""),
            ),
            models.UniqueConstraint(
                fields=["user", "year", "account_number", "symbol"],
                name="historicalvalue_unique_entry",
            ),
        ]

    def __str__(self) -> str:
        target = self.account_number or self.symbol
        return f"{self.user.username} {self.year} {target}: {self.value}"


FLOW_TYPE_CHOICES = [
    ("contribution", "Contribution"),
    ("withdrawal", "Withdrawal"),
]


class HistoricalCashFlow(models.Model):
    """A contribution or withdrawal line item for a year.

    Entered at whatever granularity is convenient (per account for the year,
    per semester, per special contribution); the UI shows per-year totals.
    account_number is optional — rows with one are attributed to portfolios
    containing that account, unattributed rows only appear in user-level totals.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="historical_cash_flows")
    year = models.IntegerField()
    flow_type = models.CharField(max_length=20, choices=FLOW_TYPE_CHOICES)
    account_number = models.CharField(max_length=50, blank=True, default="")
    label = models.CharField(max_length=200, blank=True, default="",
                             help_text='E.g. "Fall 2025 semester" or "Grandma\'s gift".')
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-year", "flow_type", "account_number", "created_at"]

    def __str__(self) -> str:
        return f"{self.user.username} {self.year} {self.flow_type}: {self.amount}"


class Benchmark(models.Model):
    """A reference index (e.g. S&P 500) tracked as one closing value per year."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=100, unique=True)
    lookup_ticker = models.CharField(
        max_length=20, blank=True, default="",
        help_text='Symbol for live lookups via yfinance (e.g. "^GSPC"). '
                  "Blank disables the fetch button.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name


class BenchmarkValue(models.Model):
    """Dec 31 closing value of a benchmark for a year."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    benchmark = models.ForeignKey(Benchmark, on_delete=models.CASCADE, related_name="values")
    year = models.IntegerField()
    value = models.DecimalField(max_digits=14, decimal_places=4)
    # A mid-year fetched price standing in for the year's close until the
    # published EOY value replaces it (manual set / CSV clears the flag).
    is_provisional = models.BooleanField(default=False)
    as_of = models.DateField(null=True, blank=True)

    class Meta:
        unique_together = ("benchmark", "year")
        ordering = ["benchmark", "year"]

    def __str__(self) -> str:
        return f"{self.benchmark.name} {self.year}: {self.value}"


class AssumptionUpload(models.Model):
    """Stores metadata about uploaded market assumption XLSX files."""

    UPLOAD_TYPE_CHOICES = [
        ('blackrock', 'BlackRock Market Assumptions XLSX'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="assumption_uploads")
    upload_datetime = models.DateTimeField(auto_now_add=True)
    file_datetime = models.CharField(max_length=200, unique=True, help_text="Date/time string from file (e.g., 'November 2025, data as of 30 September 2025')")
    upload_type = models.CharField(max_length=50, choices=UPLOAD_TYPE_CHOICES)
    filename = models.CharField(max_length=255)
    entry_count = models.IntegerField(default=0)

    class Meta:
        ordering = ["-upload_datetime"]

    def __str__(self) -> str:
        username = self.user.username if self.user else "Unknown"
        return f"{username} - {self.filename} ({self.upload_datetime})"


class AssumptionData(models.Model):
    """Stores individual market assumption data records from uploaded XLSX files."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    upload = models.ForeignKey(AssumptionUpload, on_delete=models.CASCADE, related_name="data_rows")

    # Basic identification fields
    currency = models.CharField(max_length=10)
    asset_class = models.CharField(max_length=100)
    asset = models.CharField(max_length=200)
    index = models.CharField(max_length=200)

    # Expected returns (7 time horizons)
    expected_return_5yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    expected_return_7yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    expected_return_10yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    expected_return_15yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    expected_return_20yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    expected_return_25yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    expected_return_30yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)

    # Lower interquartile range (25th percentile)
    lower_iqr_5yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    lower_iqr_7yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    lower_iqr_10yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    lower_iqr_15yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    lower_iqr_20yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    lower_iqr_25yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    lower_iqr_30yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)

    # Upper interquartile range (75th percentile)
    upper_iqr_5yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    upper_iqr_7yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    upper_iqr_10yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    upper_iqr_15yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    upper_iqr_20yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    upper_iqr_25yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    upper_iqr_30yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)

    # Lower mean uncertainty
    lower_uncertainty_5yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    lower_uncertainty_7yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    lower_uncertainty_10yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    lower_uncertainty_15yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    lower_uncertainty_20yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    lower_uncertainty_25yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    lower_uncertainty_30yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)

    # Upper mean uncertainty
    upper_uncertainty_5yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    upper_uncertainty_7yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    upper_uncertainty_10yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    upper_uncertainty_15yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    upper_uncertainty_20yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    upper_uncertainty_25yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    upper_uncertainty_30yr = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)

    # Volatility and correlations
    volatility = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    correlation_govt_bonds = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    correlation_equities = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)

    class Meta:
        ordering = ["upload", "asset_class", "asset"]

    def __str__(self) -> str:
        return f"{self.asset} ({self.currency})"


class SessionSettings(models.Model):
    """Stores session management settings."""
    # Only one row should exist in this table
    id = models.AutoField(primary_key=True)

    # Session timeout in minutes (default 360 = 6 hours)
    session_timeout_minutes = models.IntegerField(default=360, help_text="Session timeout in minutes")

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Session Settings"
        verbose_name_plural = "Session Settings"

    def __str__(self) -> str:
        return "Session Settings"

    @classmethod
    def get_settings(cls):
        """Get or create the singleton settings instance."""
        settings, created = cls.objects.get_or_create(pk=1)
        return settings
class CategoryAssumptionMapping(models.Model):
    """Maps asset categories to specific assumption data for simulation."""

    HORIZON_CHOICES = [
        ('5yr', '5 Year'),
        ('7yr', '7 Year'),
        ('10yr', '10 Year'),
        ('15yr', '15 Year'),
        ('20yr', '20 Year'),
        ('25yr', '25 Year'),
        ('30yr', '30 Year'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    category = models.OneToOneField(
        AssetCategory,
        on_delete=models.CASCADE,
        related_name='assumption_mapping',
        help_text="The asset category this mapping applies to"
    )
    assumption_data = models.ForeignKey(
        AssumptionData,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='category_mappings',
        help_text="The assumption data to use (null means use class defaults)"
    )
    horizon = models.CharField(
        max_length=10,
        choices=HORIZON_CHOICES,
        default='10yr',
        help_text="The time horizon for expected returns"
    )

    class Meta:
        ordering = ["category__asset_class__name", "category__name"]

    def __str__(self) -> str:
        if self.assumption_data:
            return f"{self.category.asset_class.name}:{self.category.name} → {self.assumption_data.asset} ({self.horizon})"
        return f"{self.category.asset_class.name}:{self.category.name} → Default"

    def get_mean_return(self):
        """Get the mean return based on mapping or default."""
        if self.assumption_data:
            # Get the expected return for the selected horizon
            field_name = f'expected_return_{self.horizon}'
            return getattr(self.assumption_data, field_name)
        else:
            # Use default from asset class
            from .monte_carlo import ASSET_CLASS_ASSUMPTIONS
            class_name = self.category.asset_class.name
            if class_name in ASSET_CLASS_ASSUMPTIONS:
                return ASSET_CLASS_ASSUMPTIONS[class_name]['mean_return']
        return None

    def get_std_dev(self):
        """Get the standard deviation based on mapping or default."""
        if self.assumption_data:
            # Use volatility from assumption data
            return self.assumption_data.volatility
        else:
            # Use default from asset class
            from .monte_carlo import ASSET_CLASS_ASSUMPTIONS
            class_name = self.category.asset_class.name
            if class_name in ASSET_CLASS_ASSUMPTIONS:
                return ASSET_CLASS_ASSUMPTIONS[class_name]['std_dev']
        return None
