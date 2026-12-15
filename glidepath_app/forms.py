from decimal import Decimal
from django import forms
from django.conf import settings
from django.db import models
from .models import (
    APISettings, Fund, AssetCategory, User, IdentityProvider, AccountUpload,
    Portfolio, RuleSet, AssumptionUpload, SessionSettings,
    FundProvider, VirtualFund, VirtualFundComposition,
)
from django.contrib.auth import password_validation
from django.contrib.auth.forms import PasswordChangeForm

from .encryption import Secret, UnreadableSecret


_INPUT = 'w-full border border-gray-300 rounded-md p-2'


class SecretField(forms.CharField):
    """A write-only secret input: the stored value is never rendered.

    ``PasswordInput(render_value=False)`` leaves ``value=`` empty even when the
    form is bound, so neither the stored secret nor a just-typed one goes back
    to the browser. Use it with ``SecretFieldsMixin``.
    """

    def __init__(self, *, max_length, placeholder='', **kwargs):
        kwargs.setdefault('required', False)
        widget = forms.PasswordInput(render_value=False, attrs={
            'class': 'flex-1 border border-gray-300 rounded-md p-2',
            'placeholder': placeholder,
            # Keep browsers from offering a saved login password here.
            'autocomplete': 'new-password',
        })
        super().__init__(max_length=max_length, widget=widget, **kwargs)

    def to_python(self, value):
        # Mark typed input as plaintext, so EncryptedTextField encrypts it even
        # if it happens to start with "enc:".
        value = super().to_python(value)
        return Secret(value) if value else value


class SecretFieldsMixin:
    """ModelForm behavior for write-only secrets.

    For each name in ``secret_fields``: an empty submission keeps the stored
    value, a new value replaces it, and the ``clear_<name>`` checkbox (added for
    names in ``clearable_secret_fields``) empties it. Names in
    ``required_secret_fields`` must end up with a value. ``secret_states[name]``
    is ``'set'``, ``'unset'``, or ``'unreadable'`` (stored but not decryptable
    with the current key) for templates.
    """

    secret_fields: tuple = ()
    clearable_secret_fields: tuple = ()
    required_secret_fields: tuple = ()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.secret_states = {}
        for name in self.secret_fields:
            # model_to_dict put the plaintext in initial; drop it so nothing
            # (not even {{ form.field.value }}) can render it.
            self.initial.pop(name, None)
            stored = getattr(self.instance, name, '')
            if isinstance(stored, UnreadableSecret):
                state = 'unreadable'
            elif stored:
                state = 'set'
            else:
                state = 'unset'
            self.secret_states[name] = state
            if state != 'unset':
                self.fields[name].widget.attrs['placeholder'] = 'Leave blank to keep the stored value'
            if name in self.clearable_secret_fields:
                self.fields[f'clear_{name}'] = forms.BooleanField(
                    required=False, label='Clear the stored value',
                )

    def clean(self):
        cleaned_data = super().clean()
        for name in self.secret_fields:
            if name not in cleaned_data:
                continue  # The field already failed validation (too long).
            new = cleaned_data[name]
            clear = cleaned_data.get(f'clear_{name}', False)
            if new and clear:
                self.add_error(name, 'Enter a new value or clear the stored one, not both.')
            elif clear:
                cleaned_data[name] = ''
            elif not new:
                if name in self.required_secret_fields and self.secret_states[name] == 'unset':
                    self.add_error(name, 'This field is required.')
                else:
                    # Keep what's stored, including ciphertext the current key
                    # can't read (EncryptedTextField writes it back unchanged).
                    cleaned_data[name] = getattr(self.instance, name, '')
        return cleaned_data


def _https_url_formfield(db_field, **kwargs):
    """ModelForm formfield_callback: scheme-less URLs get https://.

    Django 6.0 changes forms.URLField's default scheme from http to https;
    opting in now matches that default and silences the 5.x deprecation.
    """
    if isinstance(db_field, models.URLField):
        kwargs.setdefault('assume_scheme', 'https')
    return db_field.formfield(**kwargs)


class GlidepathRuleUploadForm(forms.Form):
    file = forms.FileField(label="Glidepath CSV")


class MultipleFileInput(forms.FileInput):
    allow_multiple_selected = True


class AccountUploadForm(forms.Form):
    """Renders the account upload field (#130). The source (Fidelity, E-Trade
    or NYSaves) is detected from each file's headers, so there is no type
    choice; the view reads request.FILES.getlist('files')."""
    files = forms.FileField(
        label="CSV files",
        widget=MultipleFileInput(attrs={
            'class': 'border border-gray-300 rounded-md p-2 text-sm',
            'accept': '.csv',
            'multiple': True,
        })
    )


class AssumptionUploadForm(forms.Form):
    """Form for uploading market assumption XLSX files."""
    file = forms.FileField(
        label="XLSX/CSV File",
        widget=forms.FileInput(attrs={
            'class': 'border border-gray-300 rounded-md p-2 text-sm',
            'accept': '.xlsx,.xls,.csv'
        })
    )
    upload_type = forms.ChoiceField(
        label="Type",
        choices=AssumptionUpload.UPLOAD_TYPE_CHOICES,
        widget=forms.Select(attrs={
            'class': 'w-full border border-gray-300 rounded-md p-2'
        })
    )


class APISettingsForm(SecretFieldsMixin, forms.ModelForm):
    """Form for managing API keys and settings. Keys are write-only."""

    secret_fields = clearable_secret_fields = (
        'alpha_vantage_api_key',
        'finnhub_api_key',
        'polygon_api_key',
        'eodhd_api_key',
    )

    alpha_vantage_api_key = SecretField(
        max_length=100, label='API Key', placeholder='Enter Alpha Vantage API Key',
    )
    finnhub_api_key = SecretField(
        max_length=100, label='API Key', placeholder='Enter Finnhub API Key',
    )
    polygon_api_key = SecretField(
        max_length=100, label='API Key', placeholder='Enter Polygon.io API Key',
    )
    eodhd_api_key = SecretField(
        max_length=100, label='API Key', placeholder='Enter EODHD API Key (or use DEMO)',
    )

    class Meta:
        model = APISettings
        fields = [
            'alpha_vantage_api_key',
            'finnhub_api_key',
            'polygon_api_key',
            'eodhd_api_key',
        ]


class FundForm(forms.ModelForm):
    """Form for adding a new fund with ticker, name, and category."""

    class Meta:
        model = Fund
        fields = ['ticker', 'name', 'category', 'preference']
        widgets = {
            'ticker': forms.TextInput(attrs={
                'class': 'w-full border border-gray-300 rounded-md p-2 bg-gray-100',
                'readonly': 'readonly',
            }),
            'name': forms.TextInput(attrs={
                'class': 'w-full border border-gray-300 rounded-md p-2',
                'placeholder': 'Enter fund name'
            }),
            'category': forms.Select(attrs={
                'class': 'w-full border border-gray-300 rounded-md p-2'
            }),
            'preference': forms.NumberInput(attrs={
                'class': 'w-full border border-gray-300 rounded-md p-2',
                'min': '1',
                'max': '256',
            }),
        }
        labels = {
            'ticker': 'Ticker Symbol',
            'name': 'Fund Name',
            'category': 'Asset Category',
            'preference': 'Preference',
        }
        help_texts = {
            'preference': 'Display order and recommendation priority. Lower values appear first (1 is highest priority). Values 1-10 mark this as a recommended fund for the category.',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Add "Other" as the first option in the category choices
        self.fields['category'].empty_label = "Other (no category)"
        self.fields['category'].required = False


class UserForm(forms.ModelForm):
    """Admin form for adding and editing user accounts.

    The identity-provider link is not editable here: a user links a provider
    from Settings while signed in (ADR-0008). An admin can only remove a link.
    """
    password = forms.CharField(
        label="Password",
        required=False,
        strip=False,
        widget=forms.PasswordInput(attrs={
            'class': 'w-full border border-gray-300 rounded-md p-2',
            'placeholder': 'Enter password (leave blank to keep current)'
        }),
        help_text="Required for a new user. Leave blank to keep the current password. "
                  "Setting a password signs the user out everywhere."
    )
    unlink_identity_provider = forms.BooleanField(
        required=False,
        label="Remove the identity provider link",
    )

    class Meta:
        model = User
        fields = ['username', 'email', 'name', 'role', 'disabled']
        widgets = {
            'username': forms.TextInput(attrs={
                'class': 'w-full border border-gray-300 rounded-md p-2',
                'placeholder': 'Enter username'
            }),
            'email': forms.EmailInput(attrs={
                'class': 'w-full border border-gray-300 rounded-md p-2',
                'placeholder': 'Enter email address'
            }),
            'name': forms.TextInput(attrs={
                'class': 'w-full border border-gray-300 rounded-md p-2',
                'placeholder': 'Enter full name (optional)'
            }),
            'role': forms.RadioSelect(choices=User.ROLE_CHOICES, attrs={
                'class': 'ml-2'
            }),
            'disabled': forms.CheckboxInput(attrs={
                'class': 'ml-2'
            }),
        }
        labels = {
            'username': 'Username',
            'email': 'Email',
            'name': 'Full Name',
            'role': 'Role',
            'disabled': 'Disable this account',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['name'].required = False
        if self.instance._state.adding or not self.instance.identity_provider_id:
            del self.fields['unlink_identity_provider']

    def clean_password(self):
        password = self.cleaned_data.get('password')
        if not password:
            # The UUID key is set at construction, so pk can't tell a new user.
            if self.instance._state.adding:
                raise forms.ValidationError("A new user needs a password.")
            return password
        password_validation.validate_password(password, self.instance)
        return password

    def save(self, commit=True):
        user = super().save(commit=False)
        password = self.cleaned_data.get('password')
        if password:
            user.set_password(password)
        if self.cleaned_data.get('unlink_identity_provider'):
            user.identity_provider = None
            user.external_provider_id = ''
        if commit:
            user.save()
        return user


class IdentityProviderForm(SecretFieldsMixin, forms.ModelForm):
    """Form for managing identity provider configurations.

    The client secret is write-only and required: the token exchange in
    oauth_callback always sends it, so there is no "clear" option. Replace it,
    or delete the provider.

    Endpoints and signing keys come from the issuer's discovery document, and
    users are matched on the ID token's ``sub`` claim (ADR-0008).
    """

    secret_fields = required_secret_fields = ('client_secret',)

    client_secret = SecretField(
        max_length=500, label='Client Secret', placeholder='Enter client secret',
    )

    class Meta:
        model = IdentityProvider
        formfield_callback = _https_url_formfield
        fields = [
            'name', 'type', 'issuer', 'auto_provision_users', 'disabled',
            'client_id', 'client_secret', 'email_path', 'name_path', 'scopes'
        ]
        widgets = {
            'name': forms.TextInput(attrs={
                'class': 'w-full border border-gray-300 rounded-md p-2',
                'placeholder': 'Enter provider name (e.g., Google, GitHub)'
            }),
            'type': forms.Select(attrs={
                'class': 'w-full border border-gray-300 rounded-md p-2'
            }, choices=IdentityProvider.PROVIDER_TYPE_CHOICES),
            'auto_provision_users': forms.CheckboxInput(attrs={
                'class': 'ml-2'
            }),
            'disabled': forms.CheckboxInput(attrs={
                'class': 'ml-2'
            }),
            'client_id': forms.TextInput(attrs={
                'class': 'w-full border border-gray-300 rounded-md p-2',
                'placeholder': 'Enter client ID'
            }),
            'issuer': forms.URLInput(attrs={
                'class': 'w-full border border-gray-300 rounded-md p-2',
                'placeholder': 'https://auth.example.com/application/o/glidepath/'
            }),
            'email_path': forms.TextInput(attrs={
                'class': 'w-full border border-gray-300 rounded-md p-2',
                'placeholder': 'e.g., email'
            }),
            'name_path': forms.TextInput(attrs={
                'class': 'w-full border border-gray-300 rounded-md p-2',
                'placeholder': 'e.g., name (optional)'
            }),
            'scopes': forms.TextInput(attrs={
                'class': 'w-full border border-gray-300 rounded-md p-2',
                'placeholder': 'e.g., openid profile email'
            }),
        }
        labels = {
            'name': 'Provider Name',
            'type': 'Provider Type',
            'auto_provision_users': 'Auto Provision Users',
            'disabled': 'Disabled',
            'client_id': 'Client ID',
            'issuer': 'Issuer URL',
            'email_path': 'Email Path (JSON path)',
            'name_path': 'Name Path (JSON path)',
            'scopes': 'Scopes',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['name_path'].required = False
        # Blank only on providers saved before ADR-0008; the form requires it.
        self.fields['issuer'].required = True

    def clean_issuer(self):
        # Development may point at a local test provider over plain http.
        issuer = self.cleaned_data['issuer']
        if not issuer.startswith('https://') and not settings.DEBUG:
            raise forms.ValidationError('The issuer URL must use https.')
        return issuer

    def clean_scopes(self):
        scopes = self.cleaned_data['scopes']
        if 'openid' not in scopes.split():
            raise forms.ValidationError('Scopes must include openid.')
        return scopes


class RulesetSelect(forms.Select):
    """Ruleset <select> that tags each option with its ruleset account_type via a
    data-account-type attribute, so the portfolio form can filter the options
    client-side to match the chosen account type."""
    account_types = {}

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        raw = getattr(value, 'value', value)
        account_type = self.account_types.get(str(raw))
        if account_type:
            option['attrs']['data-account-type'] = account_type
        return option


class PortfolioForm(forms.ModelForm):
    """Form for creating and editing portfolios."""

    # Generate year and age choices. Year-born spans both savers and students
    # (a 529 beneficiary may have been born quite recently).
    YEAR_BORN_CHOICES = [('', 'Select year')] + [(year, str(year)) for year in range(1940, 2027)]
    RETIREMENT_AGE_CHOICES = [('', 'Select age')] + [(age, str(age)) for age in range(40, 81)]
    ENROLLMENT_AGE_CHOICES = [('', 'Select age')] + [(age, str(age)) for age in range(16, 26)]

    year_born = forms.IntegerField(
        required=False,
        widget=forms.Select(choices=YEAR_BORN_CHOICES, attrs={
            'class': 'w-full border border-gray-300 rounded-md p-2'
        })
    )
    retirement_age = forms.IntegerField(
        required=False,
        widget=forms.Select(choices=RETIREMENT_AGE_CHOICES, attrs={
            'class': 'w-full border border-gray-300 rounded-md p-2'
        })
    )
    enrollment_age = forms.IntegerField(
        required=False,
        widget=forms.Select(choices=ENROLLMENT_AGE_CHOICES, attrs={
            'class': 'w-full border border-gray-300 rounded-md p-2'
        })
    )

    # Education fields are optional; they only apply when account_type == education.
    EDUCATION_FIELDS = [
        'enrollment_age', 'college_duration_years',
        'annual_withdrawal', 'annual_contribution', 'return_assumption',
    ]

    class Meta:
        model = Portfolio
        fields = [
            'name', 'account_type', 'ruleset', 'year_born', 'retirement_age',
            'enrollment_age', 'college_duration_years',
            'annual_withdrawal', 'annual_contribution', 'return_assumption',
        ]
        widgets = {
            'name': forms.TextInput(attrs={
                'class': 'w-full border border-gray-300 rounded-md p-2',
                'placeholder': 'Enter portfolio name'
            }),
            'account_type': forms.Select(attrs={
                'class': 'w-full border border-gray-300 rounded-md p-2'
            }),
            'ruleset': RulesetSelect(attrs={
                'class': 'w-full border border-gray-300 rounded-md p-2'
            }),
            'college_duration_years': forms.NumberInput(attrs={
                'class': 'w-full border border-gray-300 rounded-md p-2', 'min': '1'
            }),
            'annual_withdrawal': forms.NumberInput(attrs={
                'class': 'w-full border border-gray-300 rounded-md p-2',
                'step': '0.01', 'placeholder': '$ per school year'
            }),
            'annual_contribution': forms.NumberInput(attrs={
                'class': 'w-full border border-gray-300 rounded-md p-2',
                'step': '0.01', 'placeholder': '$ per year'
            }),
            'return_assumption': forms.NumberInput(attrs={
                'class': 'w-full border border-gray-300 rounded-md p-2',
                'step': '0.01', 'placeholder': 'e.g. 6.00'
            }),
        }
        labels = {
            'name': 'Portfolio Name',
            'account_type': 'Account Type',
            'ruleset': 'Glidepath Rule',
            'year_born': 'Year Born',
            'retirement_age': 'Retirement Age',
            'enrollment_age': 'Enrollment Age',
            'college_duration_years': 'College Duration (years)',
            'annual_withdrawal': 'Annual Withdrawal',
            'annual_contribution': 'Annual Contribution',
            'return_assumption': 'Return Assumption (%)',
        }

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        self.fields['ruleset'].empty_label = "None (No glidepath rule)"
        self.fields['ruleset'].required = False

        # Education fields are optional regardless of account type.
        for field_name in self.EDUCATION_FIELDS:
            self.fields[field_name].required = False
        self.fields['college_duration_years'].initial = 4

        # Tag ruleset options with their account_type for client-side filtering.
        self.fields['ruleset'].widget.account_types = {
            str(rs.pk): rs.account_type for rs in RuleSet.objects.all()
        }

    def clean_college_duration_years(self):
        # Never store NULL (the column is non-nullable with a default of 4).
        value = self.cleaned_data.get('college_duration_years')
        return value if value is not None else 4

    def clean_name(self):
        """Ensure portfolio name is unique for the user."""
        name = self.cleaned_data.get('name')
        if not name:
            raise forms.ValidationError("Portfolio name is required.")

        # Without a bound user we can't scope the uniqueness check; skip it rather
        # than matching across all users.
        if self.user is None:
            return name

        # Check for duplicate names (excluding current instance if editing)
        query = Portfolio.objects.filter(user=self.user, name=name)
        if self.instance.pk:
            query = query.exclude(pk=self.instance.pk)

        if query.exists():
            raise forms.ValidationError(f"Portfolio '{name}' already exists for this user.")

        return name


class SessionSettingsForm(forms.ModelForm):
    """Form for managing session settings."""

    class Meta:
        model = SessionSettings
        fields = ['session_timeout_minutes']
        widgets = {
            'session_timeout_minutes': forms.NumberInput(attrs={
                'class': 'w-full border border-gray-300 rounded-md p-2',
                'placeholder': 'Enter session timeout in minutes',
                'min': '1',
                'max': '43200',  # 30 days max
            }),
        }
        labels = {
            'session_timeout_minutes': 'Session Timeout (minutes)',
        }
        help_texts = {
            'session_timeout_minutes': 'Time before an inactive session expires (1-43200 minutes). Default: 360 (6 hours)',
        }


class FundProviderForm(forms.ModelForm):
    """Add/edit a virtual-fund provider (e.g. a 529 plan)."""

    class Meta:
        model = FundProvider
        formfield_callback = _https_url_formfield
        fields = ['name', 'slug', 'price_source_url', 'price_scraper', 'notes']
        widgets = {
            'name': forms.TextInput(attrs={'class': _INPUT, 'placeholder': 'NY 529 Direct Plan'}),
            'slug': forms.TextInput(attrs={'class': _INPUT, 'placeholder': 'nysaves'}),
            'price_source_url': forms.URLInput(attrs={'class': _INPUT, 'placeholder': 'https://...'}),
            'price_scraper': forms.TextInput(attrs={'class': _INPUT, 'placeholder': 'nysaves'}),
            'notes': forms.Textarea(attrs={'class': _INPUT, 'rows': 2}),
        }
        labels = {
            'price_source_url': 'Price Source URL',
            'price_scraper': 'Scraper Identifier',
        }
        help_texts = {
            'slug': 'Stable identifier used in URLs and uploads (e.g. nysaves).',
            'price_scraper': 'Scraper key dispatched by scraper_service (e.g. nysaves). Leave blank if no scraper.',
        }


class VirtualFundForm(forms.ModelForm):
    """Add/edit a virtual fund and its current price."""

    class Meta:
        model = VirtualFund
        fields = ['provider', 'name', 'slug', 'unit_price', 'price_as_of', 'is_active', 'notes']
        widgets = {
            'provider': forms.Select(attrs={'class': _INPUT}),
            'name': forms.TextInput(attrs={'class': _INPUT, 'placeholder': 'Growth Stock Index Portfolio'}),
            'slug': forms.TextInput(attrs={'class': _INPUT, 'placeholder': 'growth-stock-index'}),
            'unit_price': forms.NumberInput(attrs={'class': _INPUT, 'step': '0.0001'}),
            'price_as_of': forms.DateInput(attrs={'class': _INPUT, 'type': 'date'}),
            'is_active': forms.CheckboxInput(attrs={'class': 'ml-2'}),
            'notes': forms.Textarea(attrs={'class': _INPUT, 'rows': 2}),
        }
        labels = {
            'unit_price': 'Unit Price',
            'price_as_of': 'Price As Of',
            'is_active': 'Active',
        }
        help_texts = {
            'slug': 'Unique per provider; used as the position symbol for uploads.',
        }


class BaseCompositionFormSet(forms.BaseInlineFormSet):
    """Inline formset enforcing that a virtual fund's composition sums to 100%."""

    def clean(self):
        super().clean()
        if any(self.errors):
            return
        total = Decimal('0')
        rows = 0
        for form in self.forms:
            cd = getattr(form, 'cleaned_data', None)
            if not cd or cd.get('DELETE'):
                continue
            if cd.get('asset_category') is None and cd.get('percentage') is None:
                continue
            rows += 1
            pct = cd.get('percentage')
            if pct is not None:  # Decimal('0') is falsy — don't use `or`
                total += pct
        if rows and total != Decimal('100'):
            raise forms.ValidationError(
                f"Composition percentages must sum to 100% (currently {total}%)."
            )


VirtualFundCompositionFormSet = forms.inlineformset_factory(
    VirtualFund,
    VirtualFundComposition,
    formset=BaseCompositionFormSet,
    fields=['asset_category', 'percentage', 'preference'],
    widgets={
        'asset_category': forms.Select(attrs={'class': _INPUT}),
        'percentage': forms.NumberInput(attrs={'class': _INPUT, 'step': '0.01'}),
        'preference': forms.NumberInput(attrs={'class': _INPUT, 'min': '1', 'max': '10', 'step': '1'}),
    },
    extra=1,
    can_delete=True,
)


class ThrottledPasswordChangeForm(PasswordChangeForm):
    """PasswordChangeForm whose current-password check goes through
    authenticate(), so django-axes counts wrong guesses and lockouts apply."""

    def __init__(self, request, *args, **kwargs):
        self.request = request
        super().__init__(request.user, *args, **kwargs)

    def clean_old_password(self):
        from .auth import password_matches
        old_password = self.cleaned_data["old_password"]
        if not password_matches(self.request, self.user, old_password):
            raise forms.ValidationError(
                self.error_messages["password_incorrect"], code="password_incorrect")
        return old_password
