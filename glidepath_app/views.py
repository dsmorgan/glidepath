import json
import csv
import io
import logging
import math
import time
import uuid
from datetime import timedelta

import requests

from django.conf import settings
from django.db import transaction
from django.http import Http404, HttpResponse, JsonResponse, HttpResponseForbidden
from django.shortcuts import render, redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.cache import add_never_cache_headers
from django.utils.http import url_has_allowed_host_and_scheme
from .timeutil import current_calendar_year
from django.views.decorators.http import require_POST, require_http_methods
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.debug import sensitive_post_parameters
from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_not_required
from django.core.exceptions import ImproperlyConfigured, ValidationError

from .encryption import RECOVERY_COMMAND, development_key_in_use
from .fields import development_key_values_exist
from .forms import ThrottledPasswordChangeForm, GlidepathRuleUploadForm, APISettingsForm, FundForm, UserForm, IdentityProviderForm, AccountUploadForm, PortfolioForm, AssumptionUploadForm, SessionSettingsForm, FundProviderForm, VirtualFundForm, VirtualFundCompositionFormSet
from .models import GlidepathRule, RuleSet, APISettings, Fund, AssetCategory, User, IdentityProvider, Account, AccountUpload, AccountPosition, Portfolio, PortfolioAccount, PortfolioItem, AssumptionUpload, AssumptionData, SessionSettings, FundProvider, VirtualFund, ImportToken
from .services import export_glidepath_rules, import_glidepath_rules, import_blackrock_assumptions
from .ticker_service import query_ticker as query_ticker_service
from .upload_batch import (
    MAX_BATCH_BYTES, MAX_FILES as MAX_UPLOAD_FILES, import_files as import_upload_files,
)
from .account_services import import_fidelity_csv, NYSAVES_UNSTORABLE_SUFFIX, import_etrade_csv, parse_nysaves_csv, ingest_nysaves_rows, replaced_note, get_portfolio_analysis, analyze_portfolio, float_payload, calculate_rebalance_recommendations, describe_unvalued, unvalued_warning, current_uploads, missing_from_newer_exports, sync_accounts, member_holdings, portfolio_membership, excluded_warning, Membership, PRICE_CHANGE_LIMIT, pending_price_changes, accept_fund_price, revoke_fund_price, REVOKED, REVOKE_NONE
from .scraper_service import refresh_virtual_fund_prices
from .decorators import admin_required
from . import bookmarklets, import_sources, import_tokens, oidc
from .auth import (
    LOGIN_FAILED_MESSAGE, OIDC_FAILED_MESSAGE, login_page, mark_signed_in, set_device_cookie,
    site_url, step_up_ok,
)

logger = logging.getLogger(__name__)

DEFAULT_COLORS = [
    "#FF6384",
    "#36A2EB",
    "#FFCE56",
    "#4BC0C0",
    "#9966FF",
    "#FF9F40",
    "#C9CBCF",
    "#85C1E2",
    "#F8B195",
    "#C7B3A3",
]


def _base_color(idx: int) -> str:
    """Return a base color, cycling through defaults and generating new ones."""
    if idx < len(DEFAULT_COLORS):
        return DEFAULT_COLORS[idx]
    hue = (idx * 47) % 360
    return f"hsl({hue}, 65%, 55%)"


def _lighten(color: str, factor: float) -> str:
    """Lighten a hex color by the given factor (0-1)."""
    color = color.lstrip("#")
    r = int(color[0:2], 16)
    g = int(color[2:4], 16)
    b = int(color[4:6], 16)
    r = int(r + (255 - r) * factor)
    g = int(g + (255 - g) * factor)
    b = int(b + (255 - b) * factor)
    return f"#{r:02x}{g:02x}{b:02x}"


def _build_chart_data(rules):
    rules_sorted = sorted(rules, key=lambda r: r.gt_retire_age)
    if not rules_sorted:
        return {"labels": [], "datasets": []}, {"labels": [], "datasets": []}, {"labels": [], "datasets": [{"data": [], "backgroundColor": []}]}

    # Build a mapping of age -> rule for all ages from -100 to 100
    # Each rule covers [gt_retire_age, lt_retire_age)
    age_to_rule = {}
    for rule in rules_sorted:
        for age in range(rule.gt_retire_age, rule.lt_retire_age):
            age_to_rule[age] = rule

    # Build chart_rules with labels for every age
    chart_rules: list[tuple[str, GlidepathRule]] = []

    # Add "earlier" for age -100
    if -100 in age_to_rule:
        chart_rules.append(("earlier", age_to_rule[-100]))

    # Determine the range of individual ages to show
    # Start from: lt_retire_age of the rule with gt=-100, OR the first gt value
    # End at: gt_retire_age of the rule with lt=100, OR the last lt value
    first_rule = rules_sorted[0]
    last_rule = rules_sorted[-1]

    if first_rule.gt_retire_age == -100:
        start_age = first_rule.lt_retire_age
    else:
        start_age = first_rule.gt_retire_age

    # End age depends on whether the last rule ends at 100
    if last_rule.lt_retire_age == 100:
        end_age = last_rule.gt_retire_age + 1  # +1 because range() is exclusive
    else:
        end_age = last_rule.lt_retire_age

    # Add individual age labels from start_age to end_age-1
    for age in range(start_age, end_age):
        if age in age_to_rule:
            chart_rules.append((str(age), age_to_rule[age]))

    # Add "later" for age 100 (uses the last rule's allocations)
    if last_rule.lt_retire_age == 100:
        chart_rules.append(("later", last_rule))

    labels = [lbl for lbl, _ in chart_rules]

    class_names: list[str] = []
    for r in rules:
        for ca in r.class_allocations.all():
            name = ca.asset_class.name
            if name not in class_names:
                class_names.append(name)

    class_datasets = []
    for idx, name in enumerate(class_names):
        color = _base_color(idx)
        data = []
        for _, rule in chart_rules:
            perc = 0.0
            for ca in rule.class_allocations.all():
                if ca.asset_class.name == name:
                    perc = float(ca.percentage)
                    break
            data.append(perc)
        class_datasets.append(
            {
                "label": name,
                "data": data,
                "backgroundColor": color,
                "borderColor": color,
                "fill": True,
                "stack": "class",
                "tension": 0.4,
                "pointRadius": 0,
                "pointHoverRadius": 0,
            }
        )

    category_datasets = []
    for class_idx, class_name in enumerate(class_names):
        cat_names: list[str] = []
        for r in rules:
            for ca in r.category_allocations.all():
                if ca.asset_category.asset_class.name == class_name:
                    cname = ca.asset_category.name
                    if cname not in cat_names:
                        cat_names.append(cname)
        base_color = _base_color(class_idx)
        count = len(cat_names)
        for j, cname in enumerate(cat_names):
            color = _lighten(base_color, 0.2 + 0.6 * j / max(1, count))
            data = []
            for _, rule in chart_rules:
                perc = 0.0
                for ca in rule.category_allocations.all():
                    if (
                        ca.asset_category.name == cname
                        and ca.asset_category.asset_class.name == class_name
                    ):
                        perc = float(ca.percentage)
                        break
                data.append(perc)
            category_datasets.append(
                {
                    "label": cname,
                    "data": data,
                    "backgroundColor": color,
                    "borderColor": color,
                    "fill": True,
                    "stack": "category",
                    "tension": 0.4,
                    "pointRadius": 0,
                    "pointHoverRadius": 0,
                }
            )

    pie_data = {"labels": [], "datasets": [{"data": [], "backgroundColor": []}]}
    if "-7" in labels:
        idx = labels.index("-7")
        pie_data["labels"] = [ds["label"] for ds in class_datasets]
        pie_data["datasets"][0]["data"] = [ds["data"][idx] for ds in class_datasets]
        pie_data["datasets"][0]["backgroundColor"] = [ds["backgroundColor"] for ds in class_datasets]

    class_chart = {"labels": labels, "datasets": class_datasets}
    category_chart = {"labels": labels, "datasets": category_datasets}
    return class_chart, category_chart, pie_data


def home(request):
    """Home page: the sync status board for the acting user (#127)."""
    current_user, is_admin = _acting_user(request)
    from .sync_board import build_board
    context = {'is_admin': is_admin, **build_board(current_user)}
    return render(request, "glidepath_app/home.html", context)


# Error reports never show these POST values.
@sensitive_post_parameters(
    'alpha_vantage_api_key', 'finnhub_api_key', 'polygon_api_key', 'eodhd_api_key',
    'old_password', 'new_password1', 'new_password2',
)
def settings_view(request):
    """Settings page view - manage API keys, users, identity providers, and session settings."""
    api_settings = APISettings.get_settings()
    session_settings = SessionSettings.get_settings()
    api_success_message = None
    session_success_message = None
    password_success_message = None
    link_message = request.session.pop('oidc_link_message', None)

    # Check if user is admin
    is_admin = request.user.is_admin()

    # Initialize forms
    api_form = APISettingsForm(instance=api_settings)
    session_form = SessionSettingsForm(instance=session_settings)
    # Only users with a local password can change it; it needs the current one.
    password_form = ThrottledPasswordChangeForm(request) if request.user.has_usable_password() else None
    reissue_device_cookie = False

    if request.method == "POST":
        # Handle API Settings form
        if 'api_settings_submit' in request.POST:
            if is_admin:
                api_form = APISettingsForm(request.POST, instance=api_settings)
                if api_form.is_valid():
                    api_form.save()
                    api_success_message = "API settings saved successfully!"
                    # Fresh form: the bound one holds the submitted values and
                    # the "set" states from before the save.
                    api_form = APISettingsForm(instance=api_settings)
        # Handle Session Settings form
        elif 'session_settings_submit' in request.POST:
            if is_admin:
                session_form = SessionSettingsForm(request.POST, instance=session_settings)
                if session_form.is_valid():
                    session_form.save()
                    session_success_message = "Session settings saved successfully!"
        # Password change: needs the current password. Changing the hash ends
        # every other session; update_session_auth_hash keeps this one.
        elif 'password_change_submit' in request.POST and password_form is not None:
            password_form = ThrottledPasswordChangeForm(request, request.POST)
            if password_form.is_valid():
                user = password_form.save()
                update_session_auth_hash(request, user)
                password_success_message = "Password changed. Your other sessions are signed out."
                password_form = ThrottledPasswordChangeForm(request)
                # The new hash revoked every device cookie; reissue this one.
                reissue_device_cookie = True
            elif not request.user.is_authenticated:
                return redirect('login')  # too many wrong current passwords

    # Warn admins while secrets sit under the public development key.
    encryption_warning = None
    if is_admin:
        if development_key_in_use():
            encryption_warning = 'no_key'
        elif development_key_values_exist():
            encryption_warning = 'development_values'

    # Get all users and identity providers (admin only)
    users = User.objects.all().order_by('username') if is_admin else []
    identity_providers = IdentityProvider.objects.all().order_by('name') if is_admin else []

    # Get session messages for funds upload
    funds_upload_success = request.session.pop('funds_upload_success', None)
    funds_upload_error = request.session.pop('funds_upload_error', None)

    context = {
        "form": api_form,
        "session_form": session_form,
        "api_success_message": api_success_message,
        "session_success_message": session_success_message,
        "password_success_message": password_success_message,
        "password_form": password_form,
        "link_message": link_message,
        "link_providers": IdentityProvider.objects.filter(disabled=False).exclude(issuer='').order_by('name'),
        "has_password": request.user.has_usable_password(),
        "users": users,
        "identity_providers": identity_providers,
        "funds_upload_success": funds_upload_success,
        "funds_upload_error": funds_upload_error,
        "api_settings": api_settings,
        "is_admin": is_admin,
        "encryption_warning": encryption_warning,
        "encryption_recovery_command": RECOVERY_COMMAND,
    }

    response = render(request, "glidepath_app/settings.html", context)
    if reissue_device_cookie:
        set_device_cookie(response, request.user)
    return response


def rules_view(request):
    """Rules management view - upload, manage, and visualize glidepath rules."""
    error = None
    new_set = None
    is_admin = request.user.is_admin()

    if request.method == "POST":
        # Check if user is admin for modify operations
        if not is_admin:
            return HttpResponseForbidden("You do not have permission to perform this action. Administrator privileges required.")

        if "delete" in request.POST:
            RuleSet.objects.filter(id=request.POST["delete"]).delete()
            form = GlidepathRuleUploadForm()
        elif "rename" in request.POST:
            ruleset_id = request.POST["rename"]
            new_name = request.POST.get("new_name", "").strip()
            if new_name:
                try:
                    ruleset = RuleSet.objects.get(id=ruleset_id)
                    ruleset.name = new_name
                    ruleset.save()
                except RuleSet.DoesNotExist:
                    error = "Ruleset not found"
            form = GlidepathRuleUploadForm()
        else:
            form = GlidepathRuleUploadForm(request.POST, request.FILES)
            if form.is_valid():
                try:
                    account_type = request.POST.get("account_type", "retirement")
                    new_set = import_glidepath_rules(form.cleaned_data["file"], account_type)
                except ValueError as exc:  # pragma: no cover - defensive
                    error = str(exc)
            else:  # pragma: no cover - defensive
                error = "Invalid upload"
    else:
        form = GlidepathRuleUploadForm()

    selected_id = request.POST.get("ruleset") or request.GET.get("ruleset")
    if new_set:
        selected_id = new_set.id
    rule_sets = RuleSet.objects.order_by("name")
    selected_set = None
    if selected_id:
        selected_set = RuleSet.objects.filter(id=selected_id).first()

    rules = []
    class_chart = {"labels": [], "datasets": []}
    category_chart = {"labels": [], "datasets": []}
    pie_chart = {"labels": [], "datasets": [{"data": [], "backgroundColor": []}]}

    if selected_set:
        rules = GlidepathRule.objects.filter(ruleset=selected_set).prefetch_related(
            "class_allocations__asset_class",
            "category_allocations__asset_category__asset_class",
        )
        class_chart, category_chart, pie_chart = _build_chart_data(list(rules))

    # Chart controls. Education and retirement share the same glide-path math
    # (year = year_born + age + offset, marker at offset 0); only the anchor age,
    # labels, and the milestone marker text differ.
    is_education = bool(selected_set and selected_set.account_type == 'education')
    if is_education:
        years_born = list(range(2000, 2027))
        age_options = list(range(16, 26))
        age_label = "Enrollment Age"
        marker_label = "Enrollment"
        time_window_label = "Years from Enrollment"
        default_year_born = 2018
        default_age = 18
    else:
        years_born = list(range(1940, 2021))
        age_options = list(range(40, 81))
        age_label = "Retirement Age"
        marker_label = "Retirement"
        time_window_label = "Years to Retirement"
        default_year_born = 1973
        default_age = 58

    context = {
        "form": form,
        "error": error,
        "rules": rules,
        "rule_sets": rule_sets,
        "selected_set": selected_set,
        "is_education": is_education,
        "time_window_label": time_window_label,
        # Rendered with |json_script in rules.html (never |safe).
        "class_chart": class_chart,
        "category_chart": category_chart,
        "class_pie_chart": pie_chart,
        "years_born": years_born,
        "age_options": age_options,
        "age_label": age_label,
        "marker_label": marker_label,
        "default_year_born": default_year_born,
        "default_age": default_age,
        "is_admin": is_admin,
    }

    template = "glidepath_app/upload.html"
    if request.headers.get("HX-Request"):
        template = "glidepath_app/rules.html"
    return render(request, template, context)


def funds_view(request):
    """Funds management view - manage investment funds."""
    # Check if user is admin
    is_admin = request.user.is_admin()

    # Get sorting parameters
    sort_by = request.GET.get('sort', 'ticker')
    order = request.GET.get('order', 'asc')

    # Map sort parameters to model fields
    sort_fields = {
        'ticker': 'ticker',
        'name': 'name',
        'category': 'category__name',
        'preference': 'preference',
    }

    # Only known values are echoed back into the page (no reflected input).
    if sort_by not in sort_fields:
        sort_by = 'ticker'
    if order not in ('asc', 'desc'):
        order = 'asc'
    sort_field = sort_fields[sort_by]

    # Apply ordering (prefix with - for descending)
    if order == 'desc':
        sort_field = f'-{sort_field}'

    # Get all funds with sorting
    funds_list = Fund.objects.select_related('category', 'category__asset_class').order_by(sort_field)

    # Get per-page parameter (default 10, options 10 or 100)
    per_page_str = request.GET.get('per_page', '10')
    try:
        per_page = int(per_page_str)
        if per_page not in [10, 100]:
            per_page = 10
    except ValueError:
        per_page = 10

    # Pagination
    paginator = Paginator(funds_list, per_page)
    page = request.GET.get('page', 1)

    try:
        funds = paginator.page(page)
    except PageNotAnInteger:
        funds = paginator.page(1)
    except EmptyPage:
        funds = paginator.page(paginator.num_pages)

    # Get API settings to determine available data sources
    api_settings = APISettings.get_settings()

    context = {
        'funds': funds,
        'sort_by': sort_by,
        'order': order,
        'per_page': per_page,
        'api_settings': api_settings,
        'is_admin': is_admin,
    }

    return render(request, "glidepath_app/funds.html", context)


UPLOAD_REPORT_TTL = 300  # seconds an upload report stays showable


def accounts_view(request):
    """Accounts management view - manage investment accounts."""
    error = None

    # Determine which user's data to show
    # Get the logged-in user
    user_id = request.user.pk
    is_admin = request.user.is_admin()

    # For admins, allow viewing other users' data via selected_user_id
    # For regular users, always use their own user_id
    if is_admin:
        selected_user_id = request.session.get('selected_user_id')
        if selected_user_id:
            try:
                current_user = User.objects.get(id=selected_user_id)
            except User.DoesNotExist:
                # Fall back to logged-in user
                current_user = User.objects.get(id=user_id) if user_id else None
        else:
            # No user selected, use logged-in admin's own data
            current_user = User.objects.get(id=user_id) if user_id else None
    else:
        # Regular users always see their own data
        current_user = User.objects.get(id=user_id) if user_id else None

    if request.method == "POST":
        if current_user is None:
            return redirect('accounts')
        files = request.FILES.getlist('files')
        if not files:
            request.session['accounts_error'] = "Choose at least one CSV file to upload."
        elif len(files) > MAX_UPLOAD_FILES:
            request.session['accounts_error'] = (
                f"You can upload at most {MAX_UPLOAD_FILES} files at a time; "
                f"you chose {len(files)}. Nothing was uploaded.")
        elif sum(f.size for f in files) > MAX_BATCH_BYTES:
            request.session['accounts_error'] = (
                f"The files add up to more than {MAX_BATCH_BYTES // (1024 * 1024)} MB. "
                "Nothing was uploaded; choose fewer or smaller files.")
        else:
            # Per-account move confirmations (#198) apply to this POST only.
            confirmed = [v for v in request.POST.getlist('confirm_move')[:100]
                         if isinstance(v, str) and len(v) <= 64]
            report = import_upload_files(files, current_user, confirmed)
            report['user_id'] = str(current_user.pk)
            report['created_at'] = time.time()
            request.session['accounts_upload_results'] = report
        return redirect('accounts')
    form = AccountUploadForm()

    # Results of the last upload, shown once (Post/Redirect/Get)
    upload_report = request.session.pop('accounts_upload_results', None)
    if upload_report and not (
            current_user and upload_report.get('user_id') == str(current_user.pk)
            and 0 <= time.time() - upload_report.get('created_at', 0) < UPLOAD_REPORT_TTL):
        upload_report = None  # another user's, or stale
    if upload_report and current_user:
        upload_report['portfolios'] = list(
            Portfolio.objects.filter(user=current_user, id__in=upload_report.get('portfolio_ids', []))
            .order_by('name'))

    # Get all uploads for the current user
    if current_user:
        uploads = AccountUpload.objects.filter(user=current_user).order_by('-upload_datetime')
        accounts = Account.objects.filter(user=current_user)
    else:
        uploads = AccountUpload.objects.none()
        accounts = Account.objects.none()

    from .file_dates import STALE_AFTER_DAYS, age_days, is_stale
    now = timezone.now()
    accounts = list(accounts)
    missing = {}
    if current_user and accounts:
        missing = missing_from_newer_exports(
            current_user,
            current_uploads(current_user, [a.account_number for a in accounts]))
    account_rows = [
        {'account': a, 'age_days': age_days(a.last_as_of, now),
         'stale': is_stale(a.last_as_of, now),
         'missing_from': missing.get(a.account_number)}
        for a in accounts
    ]

    error = error or request.session.pop('accounts_error', None)

    context = {
        'form': form,
        'error': error,
        'upload_report': upload_report,
        'max_upload_files': MAX_UPLOAD_FILES,
        'uploads': uploads,
        'account_rows': account_rows,
        'stale_after_days': STALE_AFTER_DAYS,
        'current_user': current_user,
    }

    return render(request, "glidepath_app/accounts.html", context)


@require_POST
def edit_account_beneficiary(request, account_id):
    """Set or clear an account's beneficiary (owner-scoped; admins may act as
    the selected user). sync_accounts never overwrites it afterwards."""
    current_user, is_admin = _acting_user(request)
    account = Account.objects.filter(id=account_id).first()
    if account is None or not _can_access(account, current_user, is_admin):
        return redirect('accounts')
    beneficiary = ' '.join((request.POST.get('beneficiary') or '').split())
    max_length = Account._meta.get_field('beneficiary').max_length
    if len(beneficiary) > max_length:
        request.session['accounts_error'] = (
            f"Beneficiary names can be at most {max_length} characters.")
        return redirect('accounts')
    account.beneficiary = beneficiary
    account.save(update_fields=['beneficiary', 'updated_at'])
    return redirect('accounts')


def nysaves_csv_template(request):
    """Serve a downloadable starter CSV for NYSaves 529 holdings uploads."""
    content = (
        "Account Number,Account Name,Portfolio Name,Units,Unit Price,Current Value\n"
        "NYS-001,Child 1 529,Growth Stock Index Portfolio,45.231,,\n"
        "NYS-001,Child 1 529,Bond Market Index Portfolio,12.500,,\n"
        "NYS-002,Child 2 529,Moderate Growth Portfolio,88.750,,\n"
    )
    response = HttpResponse(content, content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="nysaves-holdings-template.csv"'
    return response


def _acting_user(request):
    """Resolve (current_user, is_admin) for the request, honoring an admin's
    selected_user (ADR-0007). current_user is None when not logged in."""
    if not request.user.is_authenticated:
        return None, False
    is_admin = request.user.is_admin()
    current_user = request.user
    selected_user_id = request.session.get('selected_user_id')
    if is_admin and selected_user_id:
        try:
            current_user = User.objects.filter(id=selected_user_id).first() or request.user
        except (ValidationError, ValueError):
            current_user = request.user  # malformed id in the session
    return current_user, is_admin


def _can_access(obj, current_user, is_admin):
    """True if the acting user owns the object, or is an administrator."""
    return current_user is not None and (obj.user_id == current_user.id or is_admin)


def view_account_upload(request, upload_id):
    """View details of a specific account upload."""
    current_user, is_admin = _acting_user(request)
    upload = AccountUpload.objects.filter(id=upload_id).first()
    if upload is None or not _can_access(upload, current_user, is_admin):
        return redirect('accounts')

    positions = AccountPosition.objects.filter(upload=upload).order_by('account_number', 'symbol')
    context = {
        'upload': upload,
        'positions': positions,
    }
    return render(request, "glidepath_app/account_upload_detail.html", context)


@require_POST
def delete_account_upload(request, upload_id):
    """Delete an account upload and all its positions."""
    current_user, is_admin = _acting_user(request)
    upload = AccountUpload.objects.filter(id=upload_id).first()
    if upload is not None and _can_access(upload, current_user, is_admin):
        owner = upload.user
        upload.delete()
        sync_accounts(owner)
    return redirect('accounts')


def assumptions_view(request):
    """Assumptions management view - manage market assumptions (global, admin-only upload/delete)."""
    from .monte_carlo import ASSET_CLASS_ASSUMPTIONS
    from .models import CategoryAssumptionMapping, AssumptionData, AssumptionUpload

    error = None
    success = None

    # Determine current user
    # Get the logged-in user
    user_id = request.user.pk
    is_admin = request.user.is_admin()

    # For admins, allow viewing other users' data via selected_user_id
    # For regular users, always use their own user_id
    if is_admin:
        selected_user_id = request.session.get('selected_user_id')
        if selected_user_id:
            try:
                current_user = User.objects.get(id=selected_user_id)
            except User.DoesNotExist:
                # Fall back to logged-in user
                current_user = User.objects.get(id=user_id) if user_id else None
        else:
            # No user selected, use logged-in admin's own data
            current_user = User.objects.get(id=user_id) if user_id else None
    else:
        # Regular users always see their own data
        current_user = User.objects.get(id=user_id) if user_id else None

    if request.method == "POST":
        # Only admins can upload
        if not is_admin:
            return HttpResponseForbidden("You do not have permission to perform this action. Administrator privileges required.")
        else:
            form = AssumptionUploadForm(request.POST, request.FILES)
            if form.is_valid():
                # Check if this is a mapping save or file upload
                if 'save_mappings' in request.POST:
                    # Only admins can save mappings
                    if not is_admin:
                        error = "Only administrators can modify assumption mappings."
                    else:
                        try:
                            # Process mapping updates
                            saved_count = 0
                            for key, value in request.POST.items():
                                if key.startswith('mapping_'):
                                    # Format: mapping_{category_id}
                                    category_id = key.split('_')[1]
                                    horizon_key = f'horizon_{category_id}'
                                    horizon = request.POST.get(horizon_key, '10yr')

                                    try:
                                        category = AssetCategory.objects.get(id=category_id)

                                        # Get or create mapping
                                        mapping, created = CategoryAssumptionMapping.objects.get_or_create(
                                            category=category,
                                            defaults={'horizon': '10yr'}
                                        )

                                        if value == 'default':
                                            # Use default (no assumption data)
                                            mapping.assumption_data = None
                                            mapping.horizon = '10yr'
                                        else:
                                            # value is assumption_data ID
                                            assumption_data = AssumptionData.objects.get(id=value)
                                            mapping.assumption_data = assumption_data
                                            mapping.horizon = horizon

                                        mapping.save()
                                        saved_count += 1
                                    except (AssetCategory.DoesNotExist, AssumptionData.DoesNotExist):
                                        continue

                            success = f"Successfully saved {saved_count} category mapping(s)."
                        except Exception as exc:
                            error = f"Error saving mappings: {str(exc)}"
                else:
                    # File upload
                    if not is_admin:
                        error = "Only administrators can upload assumptions."
                    else:
                        form = AssumptionUploadForm(request.POST, request.FILES)
                        if form.is_valid():
                            try:
                                upload_type = form.cleaned_data['upload_type']
                                file_obj = form.cleaned_data['file']
                                filename = file_obj.name

                                if upload_type == 'blackrock':
                                    upload = import_blackrock_assumptions(file_obj, current_user)
                                    success = f"Successfully uploaded {upload.entry_count} entries from {filename}"
                                else:
                                    error = f"Unsupported upload type: {upload_type}"

                            except ValueError as exc:
                                error = str(exc)
                            except Exception as exc:
                                error = f"Error uploading file: {str(exc)}"

    form = AssumptionUploadForm()

    # Get all uploads (global - not filtered by user)
    uploads = AssumptionUpload.objects.all().order_by('-upload_datetime')

    # Get latest upload for assumption data
    latest_upload = uploads.first()

    # Get all assumption data from latest upload (USD only)
    assumption_data_list = []
    assumption_data_json = {}
    if latest_upload:
        assumption_data_qs = AssumptionData.objects.filter(
            upload=latest_upload,
            currency='USD'
        ).order_by('asset_class', 'asset')

        for ad in assumption_data_qs:
            assumption_data_list.append(ad)
            # Build JSON structure for JavaScript
            assumption_data_json[str(ad.id)] = {
                'id': str(ad.id),
                'label': f"{ad.asset_class} - {ad.asset} - {ad.index}",
                'asset_class': ad.asset_class,
                'asset': ad.asset,
                'index': ad.index,
                'volatility': float(ad.volatility) if ad.volatility else 0,
                'returns': {
                    '5yr': float(ad.expected_return_5yr) if ad.expected_return_5yr else 0,
                    '7yr': float(ad.expected_return_7yr) if ad.expected_return_7yr else 0,
                    '10yr': float(ad.expected_return_10yr) if ad.expected_return_10yr else 0,
                    '15yr': float(ad.expected_return_15yr) if ad.expected_return_15yr else 0,
                    '20yr': float(ad.expected_return_20yr) if ad.expected_return_20yr else 0,
                    '25yr': float(ad.expected_return_25yr) if ad.expected_return_25yr else 0,
                    '30yr': float(ad.expected_return_30yr) if ad.expected_return_30yr else 0,
                }
            }

    # Get all asset classes and categories from the database
    asset_classes = AssetCategory.objects.values_list('asset_class__name', flat=True).distinct().order_by('asset_class__name')

    # Build mapping data structure
    assumptions_mapping = []

    # Add asset classes and categories with their mappings
    for class_name in asset_classes:
        if class_name in ASSET_CLASS_ASSUMPTIONS:
            assumptions = ASSET_CLASS_ASSUMPTIONS[class_name]
            assumptions_mapping.append({
                'type': 'class',
                'name': class_name,
                'class_name': class_name,
                'mean_return': assumptions['mean_return'] * 100,
                'std_dev': assumptions['std_dev'] * 100,
                'description': assumptions.get('description', '')
            })

            # Add categories under this class
            categories = AssetCategory.objects.filter(asset_class__name=class_name).order_by('name')
            for category in categories:
                # Get existing mapping if any
                try:
                    mapping = CategoryAssumptionMapping.objects.get(category=category)
                    current_mapping_id = str(mapping.assumption_data.id) if mapping.assumption_data else 'default'
                    current_horizon = mapping.horizon
                    mean_return = float(mapping.get_mean_return() or 0) * 100
                    std_dev = float(mapping.get_std_dev() or 0) * 100
                except CategoryAssumptionMapping.DoesNotExist:
                    current_mapping_id = 'default'
                    current_horizon = '10yr'
                    mean_return = assumptions['mean_return'] * 100
                    std_dev = assumptions['std_dev'] * 100

                assumptions_mapping.append({
                    'type': 'category',
                    'category_id': str(category.id),
                    'name': f"{class_name}:{category.name}",
                    'class_name': class_name,
                    'category_name': category.name,
                    'mean_return': mean_return,
                    'std_dev': std_dev,
                    'current_mapping': current_mapping_id,
                    'current_horizon': current_horizon,
                    'available_data': assumption_data_list,
                })

    context = {
        'form': form,
        'error': error,
        'success': success,
        'uploads': uploads,
        'current_user': current_user,
        'is_admin': is_admin,
        'assumptions_mapping': assumptions_mapping,
        # Rendered with |json_script in assumptions.html (never |safe).
        'assumption_data': assumption_data_json,
        'default_assumptions': {
            class_name: {
                'mean_return': assump['mean_return'] * 100,
                'std_dev': assump['std_dev'] * 100
            }
            for class_name, assump in ASSET_CLASS_ASSUMPTIONS.items()
        },
    }

    return render(request, "glidepath_app/assumptions.html", context)


def view_assumption_upload(request, upload_id):
    """View details of a specific assumption upload."""
    try:
        upload = AssumptionUpload.objects.get(id=upload_id)
        data_rows = AssumptionData.objects.filter(upload=upload).order_by('asset_class', 'asset')

        context = {
            'upload': upload,
            'data_rows': data_rows,
        }
        return render(request, "glidepath_app/assumption_upload_detail.html", context)
    except AssumptionUpload.DoesNotExist:
        return redirect('assumptions')


@admin_required
@require_POST
def delete_assumption_upload(request, upload_id):
    """Delete an assumption upload and all its data rows (admin only)."""
    # @admin_required has already checked the logged-in user's role; the
    # selected (acting) user is irrelevant to this global action.
    AssumptionUpload.objects.filter(id=upload_id).delete()

    return redirect('assumptions')


def portfolios_view(request):
    """Portfolios management view - manage investment portfolios."""
    # Determine which user's data to show
    # Get the logged-in user
    user_id = request.user.pk
    is_admin = request.user.is_admin()

    # For admins, allow viewing other users' data via selected_user_id
    # For regular users, always use their own user_id
    if is_admin:
        selected_user_id = request.session.get('selected_user_id')
        if selected_user_id:
            try:
                current_user = User.objects.get(id=selected_user_id)
            except User.DoesNotExist:
                # Fall back to logged-in user
                current_user = User.objects.get(id=user_id) if user_id else None
        else:
            # No user selected, use logged-in admin's own data
            current_user = User.objects.get(id=user_id) if user_id else None
    else:
        # Regular users always see their own data
        current_user = User.objects.get(id=user_id) if user_id else None

    # Get tolerance parameter (default to 2.0%)
    tolerance_str = request.GET.get('tolerance', '2.0')
    try:
        tolerance = float(tolerance_str)
    except ValueError:
        tolerance = 2.0
    if not math.isfinite(tolerance):
        tolerance = 2.0

    # Get all portfolios for the current user
    analysis_data = None
    rebalance_data = None
    history_data = None
    if current_user:
        portfolios = Portfolio.objects.filter(user=current_user)
        selected_portfolio_id = request.GET.get('portfolio') or request.POST.get('selected_portfolio')
        selected_portfolio = None

        if selected_portfolio_id:
            try:
                selected_portfolio = portfolios.get(id=selected_portfolio_id)
            except Portfolio.DoesNotExist:
                pass

        # Get portfolio analysis if a portfolio is selected
        if selected_portfolio:
            # Computed once in Decimal; the template gets the float copy and
            # serializes the chart payloads with |json_script (account numbers
            # and tickers come from user uploads).
            analysis = analyze_portfolio(selected_portfolio)
            analysis_data = float_payload(analysis)

            # Rebalance recommendations for every account type. For 529s these are
            # advisory: you rebalance by exchanging whole portfolios (NYSaves caps
            # exchanges), so treat the category-level trades as guidance.
            rebalance_data = calculate_rebalance_recommendations(
                selected_portfolio, tolerance, analysis=analysis)

            # Year-end history vs a flow-adjusted benchmark (Dec-31 series).
            from django.core.exceptions import ValidationError
            from .history_service import portfolio_history
            from .models import Benchmark
            benchmark = None
            benchmark_id = request.GET.get('benchmark')
            if benchmark_id:
                try:
                    benchmark = Benchmark.objects.filter(id=benchmark_id).first()
                except ValidationError:
                    benchmark = None  # malformed UUID in the query string: fall back
            history_data = portfolio_history(
                selected_portfolio, benchmark=benchmark,
                current_value=analysis['total_value'],
            )
            if history_data.get('available'):
                # Rendered via |json_script (never |safe): benchmark names are
                # admin input and must not be able to break out of the <script>.
                history_data['chart_payload'] = {
                    'years': history_data['years'],
                    'values': history_data['values'],
                    'benchmark_values': history_data['benchmark_values'],
                    'benchmark_name': history_data['benchmark'].name if history_data['benchmark'] else None,
                }
    else:
        portfolios = Portfolio.objects.none()
        selected_portfolio = None

    # Accounts with holdings that no portfolio includes, so a new account
    # doesn't go unnoticed (#113).
    unassigned_accounts = []
    if current_user:
        in_a_portfolio = (
            set(PortfolioItem.objects.filter(portfolio__user=current_user)
                .values_list('account_number', flat=True))
            | set(PortfolioAccount.objects.filter(portfolio__user=current_user,
                                                  account__user=current_user)
                  .values_list('account__account_number', flat=True)))
        unassigned_accounts = [
            a for a in Account.objects.filter(user=current_user, last_as_of__isnull=False)
            if a.account_number not in in_a_portfolio
        ]

    context = {
        'portfolios': portfolios,
        'selected_portfolio': selected_portfolio,
        'unassigned_accounts': unassigned_accounts,
        'current_user': current_user,
        'analysis_data': analysis_data,
        'rebalance_data': rebalance_data,
        'history_data': history_data,
        'tolerance': tolerance,
    }

    return render(request, "glidepath_app/portfolios.html", context)


def history_view(request):
    """Year-end (Dec 31) value & cash-flow history, plus benchmark series.

    Values/flows are owner-scoped to the acting user (admins may act as a
    selected user). Benchmarks are shared: visible to everyone, admin-edited.
    """
    from decimal import Decimal, InvalidOperation
    from django.core.exceptions import ValidationError
    from .models import (Benchmark, BenchmarkValue, HistoricalCashFlow,
                         HistoricalValue, FLOW_TYPE_CHOICES)
    from .account_services import _parse_money

    current_user, is_admin = _acting_user(request)
    if current_user is None:
        return redirect('login')

    error = None

    def _year(field='year'):
        try:
            year = int(request.POST.get(field, ''))
        except (TypeError, ValueError):
            raise ValueError("Enter a valid year (e.g. 2024).")
        if not 1900 <= year <= 2100:
            raise ValueError("Year must be between 1900 and 2100.")
        return year

    def _amount(field, allow_zero=False):
        amount = _parse_money(request.POST.get(field))
        if amount is None:
            raise ValueError("Enter a valid dollar amount (e.g. 12345.67).")
        if allow_zero and amount < 0:
            raise ValueError("Amount can't be negative (enter 0 for an emptied account).")
        if not allow_zero and amount <= 0:
            raise ValueError("Amount must be greater than zero.")
        return amount

    if request.method == 'POST':
        action = request.POST.get('action', '')
        try:
            if action == 'add_value':
                account = (request.POST.get('account_number') or '').strip()
                symbol = (request.POST.get('symbol') or '').strip()
                if not account and not symbol:
                    raise ValueError("Enter an account number, a fund/symbol, or both "
                                     "(both: one holding in that account).")
                HistoricalValue.objects.update_or_create(
                    user=current_user, year=_year(),
                    account_number=account, symbol=symbol,
                    defaults={'value': _amount('value', allow_zero=True)},
                )
            elif action == 'delete_value':
                HistoricalValue.objects.filter(
                    id=request.POST.get('entry_id'), user=current_user).delete()
            elif action == 'add_flow':
                flow_type = request.POST.get('flow_type', '')
                if flow_type not in dict(FLOW_TYPE_CHOICES):
                    raise ValueError("Pick contribution or withdrawal.")
                amount = _amount('amount')
                HistoricalCashFlow.objects.create(
                    user=current_user, year=_year(), flow_type=flow_type,
                    account_number=(request.POST.get('account_number') or '').strip(),
                    label=(request.POST.get('label') or '').strip(),
                    amount=amount,
                )
            elif action == 'delete_flow':
                HistoricalCashFlow.objects.filter(
                    id=request.POST.get('entry_id'), user=current_user).delete()
            elif action == 'add_benchmark':
                if not is_admin:
                    return HttpResponse(status=403)
                name = (request.POST.get('name') or '').strip()
                if not name:
                    raise ValueError("Benchmark name is required.")
                Benchmark.objects.get_or_create(
                    name=name,
                    defaults={'lookup_ticker': (request.POST.get('lookup_ticker') or '').strip()},
                )
            elif action == 'set_benchmark_ticker':
                if not is_admin:
                    return HttpResponse(status=403)
                benchmark = Benchmark.objects.filter(id=request.POST.get('benchmark_id')).first()
                if benchmark is None:
                    raise ValueError("Unknown benchmark.")
                benchmark.lookup_ticker = (request.POST.get('lookup_ticker') or '').strip()
                benchmark.save()
            elif action == 'fetch_benchmark_value':
                if not is_admin:
                    return HttpResponse(status=403)
                benchmark = Benchmark.objects.filter(id=request.POST.get('benchmark_id')).first()
                if benchmark is None:
                    raise ValueError("Unknown benchmark.")
                if not benchmark.lookup_ticker:
                    raise ValueError("Set a lookup ticker on this benchmark first.")
                from .ticker_service import query_yfinance
                result = query_yfinance(benchmark.lookup_ticker)
                if not result.get('success'):
                    raise ValueError(f"Lookup failed: {result.get('error', 'no data returned')}")
                price = (result['data'].get('current_price')
                         or result['data'].get('previous_close'))
                if not price:
                    raise ValueError(f"No price returned for {benchmark.lookup_ticker}.")
                current_year = current_calendar_year()
                existing = BenchmarkValue.objects.filter(
                    benchmark=benchmark, year=current_year).first()
                if existing and not existing.is_provisional:
                    raise ValueError(
                        f"{benchmark.name} already has a final {current_year} value; "
                        "delete it first if you want a live estimate instead."
                    )
                BenchmarkValue.objects.update_or_create(
                    benchmark=benchmark, year=current_year,
                    defaults={
                        'value': Decimal(str(price)),
                        'is_provisional': True,
                        'as_of': timezone.localdate(),
                    },
                )
            elif action == 'set_benchmark_value':
                if not is_admin:
                    return HttpResponse(status=403)
                benchmark = Benchmark.objects.filter(id=request.POST.get('benchmark_id')).first()
                if benchmark is None:
                    raise ValueError("Unknown benchmark.")
                # A manually-entered close is the published number: it replaces
                # any fetched estimate and clears the provisional flag.
                BenchmarkValue.objects.update_or_create(
                    benchmark=benchmark, year=_year(),
                    defaults={'value': _amount('value'),
                              'is_provisional': False, 'as_of': None},
                )
            elif action == 'delete_benchmark_value':
                if not is_admin:
                    return HttpResponse(status=403)
                BenchmarkValue.objects.filter(id=request.POST.get('entry_id')).delete()
            else:
                raise ValueError("Unknown action.")
            return redirect('history')
        except ValidationError:
            # Malformed UUID in entry_id/benchmark_id (stale or mangled form).
            error = "That entry no longer exists — refresh the page and try again."
        except (ValueError, InvalidOperation) as exc:
            error = str(exc) or "Invalid input."

    # Group entries per year for display. The year-end total counts each
    # account once (account entry, else its holding entries) and flags
    # accounts with no value (history_service.household_year_end_totals);
    # holding entries are listed apart from the account and fund rows.
    from .history_service import household_year_end_totals
    from .sync_board import year_end_prompt
    from .year_end_capture import capture_years
    values = HistoricalValue.objects.filter(user=current_user)
    flows = HistoricalCashFlow.objects.filter(user=current_user)
    years = {}

    def _bucket(year):
        return years.setdefault(year, {
            'year': year, 'values': [], 'holdings': [], 'value_total': None,
            'missing': [], 'fund_overlaps': [], 'flows': [],
            'contributions': Decimal('0'), 'withdrawals': Decimal('0'),
        })

    for year, household in household_year_end_totals(current_user).items():
        bucket = _bucket(year)
        bucket['value_total'] = household['total']
        bucket['missing'] = household['missing']
        bucket['fund_overlaps'] = household['fund_overlaps']
    for entry in values:
        bucket = _bucket(entry.year)
        if entry.account_number and entry.symbol:
            bucket['holdings'].append(entry)
        else:
            bucket['values'].append(entry)
    for flow in flows:
        bucket = _bucket(flow.year)
        bucket['flows'].append(flow)
        key = 'contributions' if flow.flow_type == 'contribution' else 'withdrawals'
        bucket[key] += flow.amount
    year_groups = sorted(years.values(), key=lambda b: b['year'], reverse=True)

    # Datalist suggestions from data the user already has in the app.
    known_accounts = sorted(
        set(AccountPosition.objects.filter(upload__user=current_user)
            .values_list('account_number', flat=True).distinct())
        | set(PortfolioItem.objects.filter(portfolio__user=current_user)
              .values_list('account_number', flat=True).distinct())
    )
    known_symbols = sorted(
        set(AccountPosition.objects.filter(upload__user=current_user)
            .values_list('symbol', flat=True).distinct())
        | set(PortfolioItem.objects.filter(portfolio__user=current_user)
              .values_list('symbol', flat=True).distinct())
    )

    context = {
        'error': error,
        'upload_level': request.session.pop('history_upload_level', None),
        'upload_message': request.session.pop('history_upload_message', None),
        'year_groups': year_groups,
        'known_accounts': known_accounts,
        'known_symbols': known_symbols,
        'benchmarks': Benchmark.objects.prefetch_related('values').all(),
        'history_user': current_user,
        'current_year': current_calendar_year(),
        # Year-end capture (#132): the years it offers, and last year while
        # an account still lacks its value in January.
        'capture_years': capture_years(current_user, timezone.localdate()),
        'year_end_year': year_end_prompt(current_user),
    }
    return render(request, 'glidepath_app/history.html', context)


def _capture_year(raw, user, today):
    """The year to capture if it is one ``capture_years`` offers, else None."""
    from .year_end_capture import capture_years
    try:
        year = int(raw)
    except (TypeError, ValueError):
        return None
    return year if year in capture_years(user, today) else None


_CAPTURE_LABELS = {
    'record': 'Will be recorded',
    'top_up': 'Adds holding values',
    'existing': 'Already recorded',
    'no_upload': 'Skipped: no upload in the window',
    'unusable': 'Skipped: no usable value',
    'left_out': 'Skipped: not in the newest export',
    'waiting': 'Waiting for a closer upload',
    'early': 'Waiting for the scheduled capture',
}


def _capture_row(plan, year, names):
    """One preview row: what capture would do for the account. Shows the
    masked number only (last 4)."""
    from .account_services import missing_note
    from .sync_board import mask_account_number
    from . import year_end_capture as capture

    def local_day(upload):
        return timezone.localtime(upload.as_of).date()

    status = plan.status
    if status == capture.NO_UPLOAD:
        reason = (f"No upload dated in {year} or January {year + 1}. If the account "
                  f"was open on Dec 31, enter its value by hand.")
    elif status == capture.UNUSABLE:
        reason = (f"None of its {plan.candidates} upload(s) in the window has a usable "
                  f"total. Enter the value by hand.")
    elif status == capture.LEFT_OUT:
        note = missing_note(plan.left_out)
        reason = (f"{note[:1].upper()}{note[1:]}: closed or rolled over? "
                  f"Its value may also be counted in another account.")
    elif status == capture.WAITING:
        reason = (f"The closest upload is {plan.gap:.1f} days from Dec 31. The "
                  f"scheduled capture waits for a closer one until January "
                  f"{capture.WINDOW_LAST_DAY}.")
    elif status == capture.EARLY:
        reason = (f"The scheduled capture starts January {capture.WINDOW_FIRST_DAY}: an "
                  f"early-January upload closer to Dec 31 may still arrive, and a "
                  f"recorded value is never replaced. Tick to record this one now.")
    elif status == capture.EXISTING and plan.totals_differ:
        reason = (f"The upload of {local_day(plan.upload):%b} {local_day(plan.upload).day} "
                  f"totals differently from the recorded value, so its holdings aren't added.")
    elif status in (capture.EXISTING, capture.TOP_UP):
        reason = "Never overwritten."
    elif plan.far:
        reason = (f"{plan.gap:.1f} days from Dec 31: the value may differ from the "
                  f"real year-end value. Correct it below if needed.")
    else:
        reason = ''
    return {
        'key': plan.key,
        'masked': mask_account_number(plan.account_number),
        'name': names.get(plan.account_number, ''),
        'status': status,
        'label': _CAPTURE_LABELS[status],
        'reason': reason,
        'writes': status in capture.WRITES,
        'opt_in': status in capture.OPT_IN,
        'upload_day': local_day(plan.upload) if plan.upload else None,
        'gap': plan.gap,
        'far': plan.far,
        'value': (plan.value if status not in (capture.EXISTING, capture.TOP_UP)
                  and plan.held != capture.TOP_UP else None),
        'recorded': plan.recorded,
        'holdings': sorted(plan.new_holdings.items()),
        'differing': plan.differing,
        'difference': plan.difference if plan.total is not None and plan.new_holdings else None,
        'passed_over': [{'day': local_day(o.upload), 'unparseable': o.unparseable}
                        for o in plan.passed_over],
    }


def _capture_preview(request, current_user, year, today, error=None, status=200):
    """Render the capture preview for ``year``: every account's plan and the
    fingerprint the confirm checks."""
    from . import year_end_capture as capture
    plans, take_far = capture.plan_user(current_user, year, today)
    names = dict(Account.objects.filter(user=current_user)
                 .values_list('account_number', 'name'))
    rows = [_capture_row(p, year, names) for p in plans]
    context = {
        'error': error,
        'year': year,
        'years': capture.capture_years(current_user, today),
        'rows': rows,
        'take_far': take_far,
        'early': capture.before_capture_window(year, today),
        'window_first_day': capture.WINDOW_FIRST_DAY,
        'max_gap_days': capture.MAX_GAP_DAYS,
        'window_last_day': capture.WINDOW_LAST_DAY,
        'writes': sum(1 for r in rows if r['writes']),
        'opt_ins': sum(1 for r in rows if r['opt_in']),
        'fingerprint': capture.fingerprint(current_user, year, take_far, plans),
        'history_user': current_user,
    }
    return render(request, 'glidepath_app/history_capture.html', context, status=status)


def history_capture(request):
    """Preview of the year-end capture for the acting user (#132): what
    ``capture_year_end_values`` would record per account and why it would
    skip the rest. Writes nothing; ``history_capture_confirm`` records."""
    current_user, _is_admin = _acting_user(request)
    if current_user is None:
        return redirect('login')
    today = timezone.localdate()
    error = None
    year = today.year - 1
    if request.GET.get('year'):
        chosen = _capture_year(request.GET.get('year'), current_user, today)
        if chosen is None:
            error = "Pick one of the years listed."
        else:
            year = chosen
    return _capture_preview(request, current_user, year, today, error=error)


class _CaptureChanged(Exception):
    """The plan no longer matches the preview; the argument is a fixed reason
    for the log."""


@require_POST
def history_capture_confirm(request):
    """Record the previewed year-end values for the acting user, plus the
    left-out or waiting accounts ticked to record anyway. Plans again and
    refuses (409, with a fresh preview) when anything differs from the
    preview the form came from. Never overwrites an entry."""
    from django.db import IntegrityError
    from . import year_end_capture as capture

    current_user, _is_admin = _acting_user(request)
    if current_user is None:
        return redirect('login')
    today = timezone.localdate()
    year = _capture_year(request.POST.get('year'), current_user, today)
    if year is None:
        return HttpResponse("Unknown year.", status=400, content_type='text/plain')
    changed = ("The data changed since you opened the preview (for example, a new "
               "upload or another capture), so nothing was recorded. Review the "
               "updated preview and confirm again.")
    chosen = set(request.POST.getlist('record_anyway'))
    # Plan, compare and write in one transaction (IMMEDIATE on SQLite), so
    # nothing can change between the check and the write.
    try:
        with transaction.atomic():
            plans, take_far = capture.plan_user(current_user, year, today)
            opt_in_keys = {p.key for p in plans if p.status in capture.OPT_IN}
            if (request.POST.get('fingerprint')
                    != capture.fingerprint(current_user, year, take_far, plans)
                    or not chosen <= opt_in_keys):
                raise _CaptureChanged('preview out of date')
            for plan in plans:
                if plan.key in chosen:
                    capture.opt_in(plan)
            to_write = [p for p in plans if p.status in capture.WRITES]
            if not all(capture.still_unwritten(current_user, year, p) for p in to_write):
                raise _CaptureChanged('entries appeared')
            holdings = sum(capture.write(current_user, year, p) for p in to_write)
    except (_CaptureChanged, IntegrityError) as exc:
        reason = exc.args[0] if isinstance(exc, _CaptureChanged) else 'entries appeared'
        logger.info('Year-end capture refused: user %s, year %s: %s',
                    current_user.pk, year, reason)
        return _capture_preview(request, current_user, year, today, error=changed, status=409)
    accounts = sum(1 for p in to_write if p.status == capture.RECORD)
    far = sum(1 for p in to_write if p.status == capture.RECORD and p.far)
    logger.info('Year-end capture: user %s by user %s, year %s: %s account value(s), '
                '%s holding value(s), %s more than %s days from the year end',
                current_user.pk, request.user.pk, year, accounts, holdings, far,
                capture.MAX_GAP_DAYS)
    message = (f"Recorded {accounts} account value(s) for {year} with {holdings} "
               f"holding value(s).")
    if far:
        message += (f" {far} of them came from an upload more than "
                    f"{capture.MAX_GAP_DAYS} days from Dec 31; check them below.")
    request.session['history_upload_level'] = 'success'
    request.session['history_upload_message'] = message
    return redirect('history')


def history_csv_template(request):
    """Serve a downloadable starter CSV for history batch uploads."""
    content = (
        "Year,Type,Account Number,Symbol,Label,Amount\n"
        "2023,value,X12345678,,,150000.00\n"
        "2023,value,,VTI,,25000.00\n"
        "2023,value,X12345678,VXUS,,8000.00\n"
        "2023,contribution,X12345678,,Annual contribution,6500\n"
        "2024,withdrawal,NYS-001,,Fall 2024 semester,15000\n"
    )
    response = HttpResponse(content, content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="history-template.csv"'
    return response


def benchmark_csv_template(request):
    """Serve a downloadable starter CSV for benchmark value uploads."""
    content = (
        "Benchmark,Year,Value\n"
        "S&P 500,2024,5881.63\n"
        "S&P 500,2025,6845.50\n"
    )
    response = HttpResponse(content, content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="benchmark-values-template.csv"'
    return response


@require_POST
def history_csv_upload(request):
    """Batch-import year-end values and cash flows for the acting user."""
    from .history_service import import_history_csv

    current_user, _is_admin = _acting_user(request)
    if current_user is None:
        return redirect('login')
    upload = request.FILES.get('file')
    if upload is None:
        request.session['history_upload_level'] = 'error'
        request.session['history_upload_message'] = 'Choose a CSV file to upload.'
        return redirect('history')
    try:
        result = import_history_csv(upload, current_user)
        request.session['history_upload_level'] = 'success'
        request.session['history_upload_message'] = (
            f"History import: {result['created']} added, {result['updated']} updated, "
            f"{result['skipped']} duplicate flow row(s) skipped."
        )
    except ValueError as exc:
        request.session['history_upload_level'] = 'error'
        request.session['history_upload_message'] = str(exc)
    return redirect('history')


@require_POST
def benchmark_csv_upload(request):
    """Batch-import benchmark year-end closes (admin only; shared data)."""
    from .history_service import import_benchmark_csv

    current_user, is_admin = _acting_user(request)
    if current_user is None:
        return redirect('login')
    if not is_admin:
        return HttpResponse(status=403)
    upload = request.FILES.get('file')
    if upload is None:
        request.session['history_upload_level'] = 'error'
        request.session['history_upload_message'] = 'Choose a CSV file to upload.'
        return redirect('history')
    try:
        result = import_benchmark_csv(upload)
        request.session['history_upload_level'] = 'success'
        request.session['history_upload_message'] = (
            f"Benchmark import: {result['created']} added, {result['updated']} updated."
        )
    except ValueError as exc:
        request.session['history_upload_level'] = 'error'
        request.session['history_upload_message'] = str(exc)
    return redirect('history')


def education_dashboard(request, portfolio_id):
    """Education (529) dashboard: holdings, current-vs-target drift (read-only),
    and the deterministic balance projection."""
    from .education_projection import calculate_education_projection
    from django.utils import timezone

    # Scope the portfolio to the acting user (admins may act as a selected user).
    current_user, is_admin = _acting_user(request)
    portfolio = Portfolio.objects.filter(id=portfolio_id).first()
    if portfolio is None or not _can_access(portfolio, current_user, is_admin):
        return redirect('portfolios')
    # This route only serves education portfolios.
    if portfolio.account_type != 'education':
        return redirect(f'/portfolios/?portfolio={portfolio.id}')

    analysis_data = get_portfolio_analysis(portfolio)
    projection = calculate_education_projection(portfolio)

    # Per-virtual-fund holdings (current snapshot per account, by file date),
    # valued like the analysis: units x a refreshed unit price newer than the
    # holdings date, else the imported value (ADR-0014).
    from .account_services import value_position
    from .file_dates import is_stale
    holdings = []
    provider = None
    members = member_holdings(portfolio, upload_type='nysaves')
    for position in members['included']:
        upload = position.upload
        vf = position.virtual_fund
        if vf and vf.provider:
            provider = vf.provider
        valuation = value_position(position)
        holdings.append({
            'account_number': position.account_number,
            'fund_name': vf.name if vf else position.symbol,
            'units': position.quantity,
            'unit_price': (str(valuation.price) if valuation.refreshed
                           else position.last_price),
            'value': valuation.value,
            'value_text': position.current_value,
            'price_as_of': valuation.priced_as_of,
            'price_refreshed': valuation.refreshed,
            'as_of': upload.as_of,
            'as_of_stale': is_stale(upload.as_of),
        })

    price_age_days = None
    prices_never_refreshed = False
    if provider:
        if provider.last_price_refresh:
            price_age_days = (timezone.now() - provider.last_price_refresh).days
        else:
            prices_never_refreshed = True

    context = {
        'portfolio': portfolio,
        'analysis_data': analysis_data,
        'projection': projection,
        # Rendered with |json_script in education_dashboard.html (never |safe).
        'projection_chart': {
            'years': projection.get('years', []),
            'balances': projection.get('balances', []),
        },
        'holdings': holdings,
        'provider': provider,
        'price_age_days': price_age_days,
        'prices_never_refreshed': prices_never_refreshed,
        'refresh_level': request.session.pop('edu_refresh_level', None),
        'refresh_message': request.session.pop('edu_refresh_message', None),
    }
    return render(request, "glidepath_app/education_dashboard.html", context)


def create_portfolio(request):
    """Create a new portfolio."""
    current_user, _is_admin = _acting_user(request)
    if not current_user:
        return redirect('portfolios')

    posted = None
    if request.method == "POST":
        # Handle portfolio configuration (name and ruleset)
        form = PortfolioForm(request.POST, user=current_user)
        posted = _posted_membership(request, current_user)
        if form.is_valid():
            with transaction.atomic():
                portfolio = form.save(commit=False)
                portfolio.user = current_user
                portfolio.save()
                _save_membership(portfolio, posted)
            # Redirect to portfolios page with the new portfolio selected
            return redirect(f'{"/portfolios/"}?portfolio={portfolio.id}')
    else:
        form = PortfolioForm(user=current_user)

    context = {
        'account_groups': _membership_groups(current_user, posted or Membership()),
        'current_user': current_user,
        'form': form,
        'is_create': True,
    }

    return render(request, "glidepath_app/portfolio_create.html", context)


@require_POST
def delete_portfolio(request, portfolio_id):
    """Delete a portfolio and all its items."""
    current_user, is_admin = _acting_user(request)
    portfolio = Portfolio.objects.filter(id=portfolio_id).first()
    if portfolio is not None and _can_access(portfolio, current_user, is_admin):
        portfolio.delete()
    return redirect('portfolios')


def edit_portfolio(request, portfolio_id):
    """Edit a portfolio's settings and members: whole accounts (holdings bought
    later included) or chosen holdings of an account."""
    current_user, is_admin = _acting_user(request)
    portfolio = Portfolio.objects.filter(id=portfolio_id).first()
    if portfolio is None or not _can_access(portfolio, current_user, is_admin):
        return redirect('portfolios')
    owner = portfolio.user

    posted = None
    if request.method == "POST":
        # Handle portfolio configuration (name and ruleset)
        form = PortfolioForm(request.POST, instance=portfolio, user=current_user)
        posted = _posted_membership(request, owner, portfolio)
        if form.is_valid():
            with transaction.atomic():
                form.save()
                _save_membership(portfolio, posted)
            return redirect('portfolios')
    else:
        form = PortfolioForm(instance=portfolio, user=current_user)

    context = {
        'portfolio': portfolio,
        'account_groups': _membership_groups(
            owner, posted if posted is not None else portfolio_membership(portfolio)),
        'current_user': current_user,
        'form': form,
    }

    return render(request, "glidepath_app/portfolio_edit.html", context)


# PortfolioItem.account_number / symbol column width.
_MEMBER_FIELD_MAX = 50


def _posted_membership(request, owner, portfolio=None) -> Membership:
    """The membership the create/edit form submitted.

    Each of the owner's accounts has a ``mode-<account id>`` radio: ``whole``
    (PortfolioAccount, holdings bought later included), ``symbols`` (the
    ``selected_items`` "account|symbol" boxes checked for it) or ``none``.
    Accounts outside the owner's are never taken whole; symbol picks are kept
    only for account numbers the owner holds positions in or has an Account
    for, or ones the portfolio already lists (an account no upload holds any
    more).
    """
    accounts = {str(a.id): a for a in Account.objects.filter(user=owner)}
    known = {a.account_number for a in accounts.values()}
    # Accounts with positions but no Account row (written outside the
    # importers) are offered as chosen-holdings groups, so keep their picks.
    known |= set(AccountPosition.objects.filter(upload__user=owner)
                 .values_list('account_number', flat=True))
    if portfolio is not None:
        known |= set(portfolio.items.values_list('account_number', flat=True))
    whole, skipped = set(), set()
    for key, account in accounts.items():
        mode = request.POST.get(f'mode-{key}')
        if mode == 'whole':
            whole.add(account.account_number)
        elif mode == 'none':
            skipped.add(account.account_number)
    symbols = {}
    for item in request.POST.getlist('selected_items'):
        number, sep, symbol = item.partition('|')
        if (not sep or not number or not symbol or number not in known
                or number in whole or number in skipped
                or len(number) > _MEMBER_FIELD_MAX or len(symbol) > _MEMBER_FIELD_MAX):
            continue
        symbols.setdefault(number, set()).add(symbol)
    return Membership(whole, symbols)


def _save_membership(portfolio, membership: Membership) -> None:
    """Replace the portfolio's members. Call inside a transaction."""
    PortfolioItem.objects.filter(portfolio=portfolio).delete()
    PortfolioAccount.objects.filter(portfolio=portfolio).delete()
    accounts = Account.objects.filter(user=portfolio.user,
                                      account_number__in=membership.whole)
    PortfolioAccount.objects.bulk_create(
        PortfolioAccount(portfolio=portfolio, account=account) for account in accounts)
    PortfolioItem.objects.bulk_create(
        PortfolioItem(portfolio=portfolio, account_number=number, symbol=symbol)
        for number, symbols in sorted(membership.symbols.items())
        for symbol in sorted(symbols))


def _membership_groups(owner, membership: Membership) -> list:
    """One picker group per account for the portfolio create/edit form.

    Each group lists the account's CURRENT holdings (its newest snapshot by
    file date), not every symbol ever uploaded, plus any symbol the portfolio
    still lists that the account no longer holds (marked, so saving keeps it
    unless you uncheck it). ``mode`` is whole, symbols or none.
    """
    from .file_dates import is_stale

    # Account numbers with positions but no Account row (positions written
    # outside the importers) still get a group, with chosen holdings only:
    # GET never writes, so the row appears with the next import.
    held_numbers = set(AccountPosition.objects.filter(upload__user=owner)
                       .values_list('account_number', flat=True).distinct())
    accounts = {a.account_number: a for a in Account.objects.filter(user=owner)}

    numbers = set(accounts) | held_numbers | membership.accounts
    snapshots = current_uploads(owner, numbers)
    current = {}
    if snapshots:
        from django.db.models import Q
        where = Q()
        for number, upload in snapshots.items():
            where |= Q(upload=upload, account_number=number)
        for position in AccountPosition.objects.filter(where).order_by('account_number', 'symbol'):
            current.setdefault(position.account_number, {}).setdefault(position.symbol, position)

    groups = []
    for number in sorted(numbers):
        account = accounts.get(number)
        if number in membership.whole and account is not None:
            mode = 'whole'
        elif membership.symbols.get(number):
            mode = 'symbols'
        else:
            mode = 'none'
        chosen = membership.symbols.get(number, set())
        held = current.get(number, {})
        holdings = [
            {'symbol': symbol, 'description': position.description,
             'value': position.current_value_decimal, 'held': True,
             'checked': symbol in chosen}
            for symbol, position in sorted(held.items())
        ] + [
            {'symbol': symbol, 'description': '', 'value': None, 'held': False,
             'checked': True}
            for symbol in sorted(chosen - set(held))
        ]
        upload = snapshots.get(number)
        groups.append({
            'account': account,
            'account_number': number,
            'name': (account.name if account else '') or '',
            'institution': account.get_institution_display() if account else '',
            'as_of': upload.as_of if upload else None,
            'stale': is_stale(upload.as_of) if upload else False,
            'mode': mode,
            'holdings': holdings,
            'left_out': sum(1 for h in holdings if h['held'] and not h['checked']),
        })
    return groups


def download_portfolio_csv(request, portfolio_id):
    """Download a CSV of portfolio analysis data (category breakdown)."""
    import csv
    from io import StringIO
    from .csv_safe import csv_safe

    current_user, is_admin = _acting_user(request)
    portfolio = Portfolio.objects.filter(id=portfolio_id).first()
    if portfolio is None or not _can_access(portfolio, current_user, is_admin):
        return redirect('portfolios')

    # Get portfolio analysis data
    analysis_data = get_portfolio_analysis(portfolio)

    # Create CSV
    output = StringIO()
    writer = csv.writer(output)

    # Write header
    writer.writerow([
        'Category', 'Asset Class', 'Current Value', 'Current %', 'Target %', 'Difference'
    ])

    # Write category data
    total_current = 0
    total_target_pct = 0
    total_difference = 0

    # csv_safe() on every user-derived text cell (category and asset-class
    # names, account numbers, symbols, upload text); amounts are formatted here.
    for category_item in analysis_data.get('category_details', []):
        writer.writerow([
            csv_safe(category_item.get('category', '')),
            csv_safe(category_item.get('asset_class', '')),
            f"${category_item.get('subtotal', 0):.2f}",
            f"{category_item.get('current_pct', 0):.2f}%",
            f"{category_item.get('target_pct', 0):.2f}%",
            f"${category_item.get('difference', 0):.2f}" if category_item.get('difference', 0) >= 0 else f"-${abs(category_item.get('difference', 0)):.2f}"
        ])
        total_current += category_item.get('subtotal', 0)
        total_target_pct += category_item.get('target_pct', 0)
        total_difference += category_item.get('difference', 0)

    def money(amount):
        return f"${amount:.2f}" if amount >= 0 else f"-${abs(amount):.2f}"

    # Write empty row before total
    writer.writerow([])

    # The categories add up to the invested total (the allocation base). As on
    # the portfolio page, pending activity and unmapped negative positions are
    # listed separately and the account total includes them.
    writer.writerow([
        'Invested Total',
        '',
        money(total_current),
        '100.00%',
        f"{total_target_pct:.2f}%",
        money(total_difference),
    ])
    for label, key in (('Pending Activity (not allocated)', 'pending_total'),
                       ('Unmapped Negative Balance (not allocated)', 'unmapped_negative_total')):
        if analysis_data.get(key):
            writer.writerow([label, '', money(analysis_data[key]), '', '', ''])
    writer.writerow([
        'Total Portfolio Value', '', money(float(analysis_data.get('total_value', 0))), '', '', ''])
    # How current each account's holdings are, as its own small table.
    from .account_services import missing_note
    from .file_dates import local_date
    if analysis_data.get('holdings_as_of'):
        writer.writerow([])
        writer.writerow(['Account', 'Holdings As Of', 'Status'])
    for row in analysis_data.get('holdings_as_of', []):
        as_of = row['as_of']
        status = []
        if row['missing_from']:
            status.append(missing_note(row['missing_from']))
        if row['stale']:
            status.append(f"stale ({row['age_days']} days old)")
        if row['unparsed']:
            status.append("file date not recognized; upload date used")
        if row.get('priced_as_of'):
            status.append(
                f"{'some holdings ' if row['priced_partly'] else ''}priced as of "
                f"{row['priced_as_of'].isoformat()} (refreshed unit prices)")
        writer.writerow([
            csv_safe(row['account_number']),
            local_date(as_of).isoformat() if as_of else 'no holdings on file',
            '; '.join(status),
        ])

    # Holdings with a blank or unreadable value are in none of the totals above.
    unvalued = analysis_data.get('unvalued') or []
    if unvalued:
        writer.writerow([])
        writer.writerow(['Unvalued Holdings (not in any total)', 'Account', 'Symbol',
                         'Value in Upload', '', ''])
        for item in unvalued:
            writer.writerow(['Unvalued', csv_safe(item['account_number']),
                             csv_safe(item['ticker']),
                             csv_safe((item['text'] or '').strip() or '(blank)'), '', ''])

    response = HttpResponse(output.getvalue(), content_type='text/csv')
    filename = f"{portfolio.name}_analysis.csv"
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


def _safe_next(request, value):
    """The post-login redirect target, if it is a path on this site."""
    if value and url_has_allowed_host_and_scheme(
            value, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return value
    return None


def _start_session(request, user, *, remember):
    """Sign ``user`` in (new session key) and set the session lifetime."""
    login(request, user, backend='django.contrib.auth.backends.ModelBackend')
    mark_signed_in(request)
    if remember:
        request.session.set_expiry(SessionSettings.get_settings().session_timeout_minutes * 60)
    else:
        request.session.set_expiry(0)  # ends when the browser closes


@login_not_required
@sensitive_post_parameters('password')
def login_view(request):
    """Local sign-in with Django's auth backends, throttled by django-axes."""
    if request.user.is_authenticated:
        return redirect('home')

    error = None
    next_url = _safe_next(request, request.POST.get('next') or request.GET.get('next'))
    if request.method == 'POST':
        username = request.POST.get('username', '').strip()
        password = request.POST.get('password', '')
        # None for an unknown user, a wrong password, a disabled account, an
        # account without a local password, or a lockout (axes then replaces
        # this response with its own, carrying the same message).
        user = authenticate(request, username=username, password=password)
        if user is not None:
            _start_session(request, user, remember=request.POST.get('remember_me') == 'on')
            logger.info('Local sign-in: user %s', user.pk)
            return set_device_cookie(redirect(next_url or 'home'), user)
        error = LOGIN_FAILED_MESSAGE

    return login_page(request, error, next_url=next_url)


@require_POST
def logout_view(request):
    """Sign out: flush the session and return to the login page."""
    logout(request)
    return redirect('login')


@login_not_required
def oauth_login(request, provider_id):
    """Start the OIDC authorization-code flow (PKCE, nonce) for a provider."""
    provider = oidc.enabled_provider(provider_id)
    if provider is None:
        logger.warning('OIDC sign-in: provider %s not found or disabled', provider_id)
        return login_page(request, OIDC_FAILED_MESSAGE)
    try:
        return oidc.start(request, provider)
    except oidc.SignInError as exc:
        logger.warning('OIDC sign-in: provider %s: %s', provider.pk, exc.reason)
    except ImproperlyConfigured as exc:
        logger.error('OIDC sign-in: provider %s: %s', provider.pk, exc)
    except Exception as exc:  # discovery fetch failed
        logger.warning('OIDC sign-in: provider %s: discovery failed (%s)', provider.pk, type(exc).__name__)
    return login_page(request, OIDC_FAILED_MESSAGE)


STEP_UP_FAILED_MESSAGE = (
    "Confirm it's you first: enter your current password, or sign in again if you "
    "don't have one."
)


@require_POST
@sensitive_post_parameters('current_password')
def oidc_link(request, provider_id):
    """Start linking a provider login to the signed-in user (Settings).

    Needs step-up (auth.step_up_ok): a hijacked or unattended session must not
    be able to attach someone else's provider login, or replace the link.
    """
    provider = oidc.enabled_provider(provider_id)
    if provider is None:
        request.session['oidc_link_message'] = 'Linking failed. Try again or ask an administrator.'
        return redirect('settings')
    user_id = request.user.pk
    if not step_up_ok(request, request.POST.get('current_password', '')):
        logger.warning('OIDC link: user %s, provider %s: step-up failed', user_id, provider.pk)
        if not request.user.is_authenticated:
            return redirect('login')  # too many wrong current passwords
        request.session['oidc_link_message'] = STEP_UP_FAILED_MESSAGE
        return redirect('settings')
    try:
        return oidc.start(request, provider, link_user=request.user)
    except oidc.SignInError as exc:
        logger.warning('OIDC link: user %s, provider %s: %s', request.user.pk, provider.pk, exc.reason)
    except ImproperlyConfigured as exc:
        logger.error('OIDC link: provider %s: %s', provider.pk, exc)
    except Exception as exc:  # discovery fetch failed
        logger.warning('OIDC link: provider %s: discovery failed (%s)', provider.pk, type(exc).__name__)
    request.session['oidc_link_message'] = 'Linking failed. Try again or ask an administrator.'
    return redirect('settings')


@require_POST
@sensitive_post_parameters('current_password')
def oidc_unlink(request):
    """Remove the signed-in user's provider link (Settings), with step-up.

    Refused for users without a local password: they would lock themselves
    out. An admin can remove that link in the user form.
    """
    user = request.user
    if user.identity_provider_id is None:
        return redirect('settings')
    if not user.has_usable_password():
        request.session['oidc_link_message'] = (
            "You sign in only with this provider, so you can't remove it. "
            "Ask an administrator to set a password first.")
        return redirect('settings')
    if not step_up_ok(request, request.POST.get('current_password', '')):
        logger.warning('OIDC unlink: user %s: step-up failed', user.pk)
        if not request.user.is_authenticated:
            return redirect('login')  # too many wrong current passwords
        request.session['oidc_link_message'] = STEP_UP_FAILED_MESSAGE
        return redirect('settings')
    provider_id = user.identity_provider_id
    user.identity_provider = None
    user.external_provider_id = ''
    user.save(update_fields=['identity_provider', 'external_provider_id', 'updated_at'])
    logger.info('OIDC unlink: user %s removed provider %s', user.pk, provider_id)
    request.session['oidc_link_message'] = 'Removed. You no longer sign in with that provider.'
    # The link change revoked every device cookie; reissue this one.
    return set_device_cookie(redirect('settings'), user)


@login_not_required
def oauth_callback(request, provider_id):
    """Finish an OIDC sign-in or link: Authlib verifies the ID token, then the
    rules in oidc.py decide which account it belongs to."""
    is_link, link_user_id = oidc.pending_link(request)
    provider = oidc.enabled_provider(provider_id)
    if provider is None:
        logger.warning('OIDC callback: provider %s not found or disabled', provider_id)
        return login_page(request, OIDC_FAILED_MESSAGE)

    if is_link:
        if link_user_id is None:
            oidc.discard_flow(request, provider)
            logger.warning('OIDC link: provider %s: the link flow expired', provider.pk)
            request.session['oidc_link_message'] = 'Linking took too long. Try again.'
            return redirect('settings')
        if not request.user.is_authenticated or str(request.user.pk) != link_user_id:
            oidc.discard_flow(request, provider)
            logger.warning('OIDC link: provider %s: the signed-in user changed mid-flow', provider.pk)
            return redirect('login')
        try:
            oidc.link_user(request.user, provider, oidc.verified_claims(request, provider))
        except oidc.SignInError as exc:
            logger.warning('OIDC link: user %s, provider %s: %s%s', request.user.pk, provider.pk,
                           exc.reason, f' (other user {exc.user_id})' if exc.user_id else '')
            request.session['oidc_link_message'] = 'Linking failed. Try again or ask an administrator.'
            return redirect('settings')
        logger.info('OIDC link: user %s linked provider %s', request.user.pk, provider.pk)
        request.session['oidc_link_message'] = (
            f'Linked {provider.name} to your account. If you didn\'t do this, remove the link '
            'below and change your password.')
        # The link change revoked every device cookie; reissue this one.
        return set_device_cookie(redirect('settings'), request.user)

    try:
        user = oidc.sign_in_user(provider, oidc.verified_claims(request, provider))
    except oidc.SignInError as exc:
        logger.warning('OIDC sign-in: provider %s: %s%s', provider.pk, exc.reason,
                       f' (user {exc.user_id})' if exc.user_id else '')
        return login_page(request, OIDC_FAILED_MESSAGE)
    _start_session(request, user, remember=True)
    logger.info('OIDC sign-in: user %s via provider %s', user.pk, provider.pk)
    return set_device_cookie(redirect('home'), user)


# Keep backward compatibility alias
upload_rules = rules_view


def export_rules(request):
    ruleset_id = request.GET.get("ruleset")
    ruleset = RuleSet.objects.filter(id=ruleset_id).first()
    if not ruleset:
        ruleset = RuleSet.objects.order_by("name").first()
    if not ruleset:
        return HttpResponse("", content_type="text/csv")
    data = export_glidepath_rules(ruleset)
    response = HttpResponse(data, content_type="text/csv")
    filename = f"{ruleset.name}.csv"
    response["Content-Disposition"] = f"attachment; filename={filename}"
    return response


@require_POST
def query_ticker(request):
    """Handle AJAX requests to query ticker information."""
    ticker = request.POST.get('ticker', '').strip()
    source = request.POST.get('source', '').strip()

    if not ticker:
        return JsonResponse({'error': 'Ticker symbol is required'}, status=400)

    if not source:
        return JsonResponse({'error': 'Data source is required'}, status=400)

    # Get API settings
    api_settings = APISettings.get_settings()

    # Query the ticker
    result = query_ticker_service(ticker, source, api_settings)

    return JsonResponse(result)


def fund_detail(request):
    """Add or edit a fund with ticker, name, and category."""
    # Check if user is admin
    is_admin = request.user.is_admin()

    # Get ticker and name from query parameters (passed from funds page)
    ticker = request.GET.get('ticker', '').strip().upper()
    name = request.GET.get('name', '').strip()

    # Check if fund already exists
    existing_fund = None
    if ticker:
        existing_fund = Fund.objects.filter(ticker=ticker).first()

    if request.method == 'POST':
        # Only admins can add/edit funds
        if not is_admin:
            return HttpResponseForbidden("You do not have permission to perform this action. Administrator privileges required.")
        if existing_fund:
            # Update existing fund
            form = FundForm(request.POST, instance=existing_fund)
        else:
            # Create new fund
            form = FundForm(request.POST)

        if form.is_valid():
            try:
                form.save()
                return redirect('funds')
            except Exception as e:
                form.add_error(None, f"Error saving fund: {str(e)}")
    else:
        if existing_fund:
            # Load existing fund for editing
            form = FundForm(instance=existing_fund)
        else:
            # Pre-populate the form with ticker and name from query params
            initial_data = {}
            if ticker:
                initial_data['ticker'] = ticker
            if name:
                initial_data['name'] = name
            form = FundForm(initial=initial_data)

    context = {
        'form': form,
        'is_edit': existing_fund is not None,
        'fund': existing_fund,
        'is_admin': is_admin,
    }
    return render(request, 'glidepath_app/fund_detail.html', context)


@admin_required
@require_POST
def delete_fund(request, fund_id):
    """Delete a fund from the database."""
    try:
        fund = Fund.objects.get(id=fund_id)
        fund.delete()
        return redirect('funds')
    except Fund.DoesNotExist:
        return redirect('funds')


@admin_required
def user_detail(request, user_id=None):
    """Add or edit a user account."""
    user = None
    if user_id:
        try:
            user = User.objects.get(id=user_id)
        except User.DoesNotExist:
            return redirect('settings')

    if request.method == 'POST':
        form = UserForm(request.POST, instance=user)
        if form.is_valid():
            saved = form.save()
            # A new password ends the user's sessions; keep the admin's own.
            if saved.pk == request.user.pk and form.cleaned_data.get('password'):
                update_session_auth_hash(request, saved)
            return redirect('settings')
    else:
        form = UserForm(instance=user)

    context = {
        'form': form,
        'is_edit': user is not None,
        'user': user,
    }
    return render(request, 'glidepath_app/user_detail.html', context)


@admin_required
@require_POST
def delete_user(request, user_id):
    """Delete a user account."""
    try:
        user = User.objects.get(id=user_id)
        user.delete()
    except User.DoesNotExist:
        pass
    return redirect('settings')


@sensitive_post_parameters('client_secret')
@admin_required
def identity_provider_detail(request, provider_id=None):
    """Add or edit an identity provider configuration."""
    provider = None
    if provider_id:
        try:
            provider = IdentityProvider.objects.get(id=provider_id)
        except IdentityProvider.DoesNotExist:
            return redirect('settings')

    if request.method == 'POST':
        form = IdentityProviderForm(request.POST, instance=provider)
        if form.is_valid():
            form.save()
            return redirect('settings')
    else:
        form = IdentityProviderForm(instance=provider)

    # The callback URL to register with the provider.
    callback_path = reverse('oauth_callback', args=[provider.id]) if provider and provider.id else None
    try:
        redirect_url_display = site_url(request, callback_path) if callback_path else None
    except ImproperlyConfigured:
        redirect_url_display = None
    if callback_path and redirect_url_display is None:
        redirect_url_display = f"Set GLIDEPATH_BASE_URL, then: <base URL>{callback_path}"
    elif not callback_path:
        redirect_url_display = "Generated after you create the provider"

    context = {
        'form': form,
        'is_edit': provider is not None,
        'provider': provider,
        'redirect_url_display': redirect_url_display,
    }
    return render(request, 'glidepath_app/identity_provider_detail.html', context)


@admin_required
@require_POST
def delete_identity_provider(request, provider_id):
    """Delete an identity provider configuration."""
    try:
        provider = IdentityProvider.objects.get(id=provider_id)
        provider.delete()
    except IdentityProvider.DoesNotExist:
        pass
    return redirect('settings')


@require_POST
@admin_required
def select_user(request, user_id):
    """Select a user for filtering accounts, portfolios, and models (admin only)."""
    try:
        user = User.objects.get(id=user_id)
        request.session['selected_user_id'] = str(user.id)
    except User.DoesNotExist:
        pass

    # Return to the referring page only if it is on this site (no open redirect).
    referer = request.META.get('HTTP_REFERER', '')
    if url_has_allowed_host_and_scheme(
        referer, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return redirect(referer)
    return redirect('home')


def download_funds_csv(request):
    """Download all funds as a CSV file."""
    from .csv_safe import csv_safe
    # Create the HttpResponse object with CSV header
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="funds.csv"'

    writer = csv.writer(response)
    writer.writerow(['ticker', 'name', 'category', 'preference'])

    # Get all funds
    funds = Fund.objects.select_related('category', 'category__asset_class').all()

    for fund in funds:
        # Format category as "Class:Category" or leave blank
        if fund.category:
            category_str = f"{fund.category.asset_class.name}:{fund.category.name}"
        else:
            category_str = ""

        writer.writerow([
            csv_safe(fund.ticker),
            csv_safe(fund.name),
            csv_safe(category_str),
            fund.preference if fund.preference is not None else 99
        ])

    return response


@admin_required
def upload_funds_csv(request):
    """Upload funds from a CSV file."""
    from .csv_safe import csv_unsafe
    if request.method != 'POST':
        return redirect('settings')

    if 'file' not in request.FILES:
        request.session['funds_upload_error'] = 'No file uploaded'
        return redirect('settings')

    csv_file = request.FILES['file']

    # Validate file extension
    if not csv_file.name.endswith('.csv'):
        request.session['funds_upload_error'] = 'File must be a CSV'
        return redirect('settings')

    try:
        # Read and decode the CSV file
        file_data = csv_file.read().decode('utf-8')
        csv_reader = csv.DictReader(io.StringIO(file_data))

        inserted_count = 0
        skipped_count = 0
        errors = []

        for row_num, row in enumerate(csv_reader, start=2):  # Start at 2 (after header)
            ticker = csv_unsafe(row.get('ticker', '').strip())
            name = csv_unsafe(row.get('name', '').strip())
            # The export guards the whole Class:Category cell, so unguard it
            # whole, before splitting.
            category_str = csv_unsafe(row.get('category', '').strip())
            preference_str = row.get('preference', '99').strip()

            if not ticker:
                errors.append(f"Row {row_num}: Missing ticker")
                continue

            # Check if fund already exists
            if Fund.objects.filter(ticker=ticker).exists():
                skipped_count += 1
                continue

            # Parse preference
            try:
                preference = int(preference_str) if preference_str else 99
            except ValueError:
                preference = 99

            # Parse category
            category = None
            if category_str:
                parts = category_str.split(':', 1)
                if len(parts) == 2:
                    class_name = parts[0].strip()
                    category_name = parts[1].strip()

                    # Find or create asset class
                    from .models import AssetClass
                    asset_class, _ = AssetClass.objects.get_or_create(name=class_name)

                    # Find or create category
                    category, _ = AssetCategory.objects.get_or_create(
                        asset_class=asset_class,
                        name=category_name
                    )

            # Create the fund
            Fund.objects.create(
                ticker=ticker,
                name=name if name else ticker,
                category=category,
                preference=preference
            )
            inserted_count += 1

        # Build success message
        message_parts = []
        if inserted_count > 0:
            message_parts.append(f"{inserted_count} fund(s) inserted")
        if skipped_count > 0:
            message_parts.append(f"{skipped_count} fund(s) skipped (already exist)")

        if errors:
            request.session['funds_upload_error'] = f"{'; '.join(message_parts)}. Errors: {'; '.join(errors)}"
        elif message_parts:
            request.session['funds_upload_success'] = '; '.join(message_parts)
        else:
            request.session['funds_upload_error'] = 'No funds were processed'

    except Exception as e:
        request.session['funds_upload_error'] = f'Error processing CSV: {str(e)}'

    return redirect('settings')


def modeling_view(request):
    """Monte Carlo retirement modeling page."""
    from .monte_carlo import run_monte_carlo_simulation
    from decimal import Decimal, InvalidOperation

    # Determine which user's data to show
    # Get the logged-in user
    user_id = request.user.pk
    is_admin = request.user.is_admin()

    # For admins, allow viewing other users' data via selected_user_id
    # For regular users, always use their own user_id
    if is_admin:
        selected_user_id = request.session.get('selected_user_id')
        if selected_user_id:
            try:
                current_user = User.objects.get(id=selected_user_id)
            except User.DoesNotExist:
                # Fall back to logged-in user
                current_user = User.objects.get(id=user_id) if user_id else None
        else:
            # No user selected, use logged-in admin's own data
            current_user = User.objects.get(id=user_id) if user_id else None
    else:
        # Regular users always see their own data
        current_user = User.objects.get(id=user_id) if user_id else None

    if not current_user:
        return render(request, 'glidepath_app/modeling.html', {
            'portfolios': Portfolio.objects.none(),
            'selected_portfolio': None,
            'balance_info': None,
            'simulation_results': None,
            'simulation_params': {},
            'errors': ['No user selected']
        })

    # Get all portfolios for the current user
    portfolios = Portfolio.objects.filter(user=current_user)

    # Handle portfolio selection
    selected_portfolio_id = request.GET.get('portfolio') or request.POST.get('portfolio')
    selected_portfolio = None
    balance_info = None
    simulation_results = None
    simulation_params = {}
    errors = []
    warnings = []

    if selected_portfolio_id:
        try:
            selected_portfolio = portfolios.get(id=selected_portfolio_id)
        except Portfolio.DoesNotExist:
            errors.append("Selected portfolio not found.")

    if selected_portfolio:
        # Get balance info
        balance_info = selected_portfolio.get_balance_info()

        # Unmapped positions don't affect the simulation (it uses only the
        # total balance), so warn instead of blocking.
        if balance_info['unmapped_positions']:
            unmapped_count = len(balance_info['unmapped_positions'])
            unmapped_list = ', '.join([f"{pos['symbol']} ({pos['account_number']})"
                                      for pos in balance_info['unmapped_positions'][:5]])
            if unmapped_count > 5:
                unmapped_list += f" and {unmapped_count - 5} more"
            warnings.append(
                f"{unmapped_count} position(s) have no asset category: {unmapped_list}. "
                f"They count toward the balance; an administrator can assign "
                f"categories on the Funds page."
            )

        # Holdings with no readable value are left out of the starting balance.
        unvalued_message = unvalued_warning(balance_info['unvalued_positions'])
        if unvalued_message:
            warnings.append(unvalued_message)
        # Holdings in member accounts that no portfolio includes (#113).
        excluded_message = excluded_warning(balance_info['excluded_positions'])
        if excluded_message:
            warnings.append(excluded_message)
        # Newer 529 prices the balance doesn't use (ADR-0014).
        warnings.extend(balance_info['price_notes'])

        # Validation checks

        if not selected_portfolio.ruleset:
            errors.append("Cannot run simulation: Portfolio does not have a glidepath ruleset assigned. "
                        "Please assign a ruleset on the Portfolio page.")

        if not selected_portfolio.year_born or not selected_portfolio.retirement_age:
            errors.append("Cannot run simulation: Portfolio is missing birth year or retirement age. "
                        "Please configure these on the Portfolio page.")

        if balance_info['total_balance'] < 0:
            # Margin debit or pending activity outweighs the holdings; the
            # simulation never starts from a negative balance.
            errors.append(
                f"Cannot run simulation: the account total is "
                f"-${abs(balance_info['total_balance']):,.2f} after pending activity and "
                f"unmapped negative balances. The simulation needs a positive starting balance.")
        elif balance_info['total_balance'] == 0:
            errors.append("Cannot run simulation: Portfolio has no balance. "
                        "Please upload account positions on the Accounts page.")

        # Populate simulation_params dictionary to persist form values
        if request.method == 'POST':
            simulation_params = {
                'annual_contribution': request.POST.get('annual_contribution', '0'),
                'withdrawal_mode': request.POST.get('withdrawal_mode', 'percent'),
                'withdrawal_amount': request.POST.get('withdrawal_amount', '4.0'),
                'inflation_rate': request.POST.get('inflation_rate', '3.0'),
                'expected_lifespan': request.POST.get('expected_lifespan', '95'),
                'pessimistic_percentile': request.POST.get('pessimistic_percentile', '30'),
                'optimistic_percentile': request.POST.get('optimistic_percentile', '70'),
            }

        # If form submitted and no errors, run simulation
        if request.method == 'POST' and not errors:
            try:
                annual_contribution = Decimal(simulation_params['annual_contribution'])
                withdrawal_mode = simulation_params['withdrawal_mode']
                withdrawal_amount = float(simulation_params['withdrawal_amount'])
                inflation_rate = float(simulation_params['inflation_rate']) / 100  # Convert to decimal
                expected_lifespan = int(simulation_params['expected_lifespan'])
                pessimistic_percentile = int(simulation_params['pessimistic_percentile'])
                optimistic_percentile = int(simulation_params['optimistic_percentile'])

                # Validate inputs
                if annual_contribution < 0:
                    errors.append("Annual contribution cannot be negative.")
                if withdrawal_amount <= 0:
                    errors.append("Withdrawal amount must be greater than zero.")
                if inflation_rate < 0 or inflation_rate > 1:
                    errors.append("Inflation rate must be between 0% and 100%.")
                if expected_lifespan < 50 or expected_lifespan > 120:
                    errors.append("Expected lifespan must be between 50 and 120.")
                if pessimistic_percentile < 1 or pessimistic_percentile > 49:
                    errors.append("Pessimistic percentile must be between 1 and 49.")
                if optimistic_percentile < 51 or optimistic_percentile > 99:
                    errors.append("Optimistic percentile must be between 51 and 99.")
                if pessimistic_percentile >= optimistic_percentile:
                    errors.append("Pessimistic percentile must be less than optimistic percentile.")
                current_age = selected_portfolio.get_current_age()
                if expected_lifespan < selected_portfolio.retirement_age:
                    errors.append(
                        f"Expected lifespan must be at least the retirement age "
                        f"({selected_portfolio.retirement_age})."
                    )
                elif expected_lifespan <= current_age:
                    errors.append(
                        f"Expected lifespan must be greater than the current age ({current_age})."
                    )

                if not errors:
                    simulation_results = run_monte_carlo_simulation(
                        selected_portfolio,
                        annual_contribution,
                        withdrawal_mode,
                        withdrawal_amount,
                        inflation_rate,
                        end_age=expected_lifespan,
                        pessimistic_percentile=pessimistic_percentile,
                        optimistic_percentile=optimistic_percentile
                    )

                    # Prepare chart data
                    # Rendered with |json_script in modeling.html (never |safe).
                    simulation_results['chart_data'] = {
                        'percentile_pessimistic': simulation_results['percentile_pessimistic'],
                        'percentile_50': simulation_results['percentile_50'],
                        'percentile_optimistic': simulation_results['percentile_optimistic'],
                        'pessimistic_label': f'{pessimistic_percentile}th Percentile (Pessimistic)',
                        'optimistic_label': f'{optimistic_percentile}th Percentile (Optimistic)',
                    }
            except (ValueError, InvalidOperation) as e:
                errors.append(f"Invalid input: {str(e)}")
            except Exception as e:
                errors.append(f"Error running simulation: {str(e)}")

    context = {
        'portfolios': portfolios,
        'selected_portfolio': selected_portfolio,
        'balance_info': balance_info,
        'simulation_results': simulation_results,
        'simulation_params': simulation_params,
        'errors': errors,
        'warnings': warnings,
        'current_user': current_user,
    }

    return render(request, 'glidepath_app/modeling.html', context)


# ---------------------------------------------------------------------------
# Virtual fund / provider administration (admin-gated)
# ---------------------------------------------------------------------------

PRICE_REFRESH_COOLDOWN_SECONDS = 3600  # prices update infrequently; throttle re-fetches


def virtual_funds_view(request):
    """List fund providers and their virtual funds. Editing is admin-only."""
    from django.utils import timezone

    is_admin = request.user.is_admin()

    refresh_summary = request.session.pop('vf_refresh_summary', None)
    refresh_error = request.session.pop('vf_refresh_error', None)
    refresh_info = request.session.pop('vf_refresh_info', None)

    from .models import VirtualFundComposition

    now = timezone.now()
    providers = []
    for provider in FundProvider.objects.prefetch_related('virtual_funds').all():
        # last_price_refresh is stamped only when prices were updated; throttle within the cooldown.
        can_refresh = True
        minutes_ago = None
        if provider.last_price_refresh:
            elapsed = (now - provider.last_price_refresh).total_seconds()
            minutes_ago = int(elapsed // 60)
            can_refresh = elapsed >= PRICE_REFRESH_COOLDOWN_SECONDS

        # Category-coverage matrix: which categories each fund reaches, at what
        # composition %, and any per-category recommendation preference.
        compositions = (
            VirtualFundComposition.objects
            .filter(virtual_fund__provider=provider)
            .select_related('asset_category__asset_class', 'virtual_fund')
        )
        matrix_categories = sorted(
            {comp.asset_category for comp in compositions},
            key=lambda cat: (cat.asset_class.name, cat.name),
        )
        by_cell = {(comp.virtual_fund_id, comp.asset_category_id): comp for comp in compositions}
        matrix_rows = []
        for fund in provider.virtual_funds.all():
            cells = [by_cell.get((fund.id, cat.id)) for cat in matrix_categories]
            if any(cell is not None for cell in cells):
                matrix_rows.append({'fund': fund, 'cells': cells})

        providers.append({
            'provider': provider,
            'funds': provider.virtual_funds.all(),
            # Prices past the change limit that wait for an admin (ADR-0014).
            # Admins only: the list is derived from every user's holdings.
            'pending': pending_price_changes(
                [fund for fund in provider.virtual_funds.all() if fund.is_active])
                if is_admin else [],
            # Admins only, like the pending list (ADR-0014, #199).
            'accepted': [fund for fund in provider.virtual_funds.all()
                         if fund.accepted_unit_price is not None] if is_admin else [],
            'can_refresh': can_refresh,
            'minutes_ago': minutes_ago,
            'matrix_categories': matrix_categories,
            'matrix_rows': matrix_rows,
        })

    context = {
        'providers': providers,
        'is_admin': is_admin,
        'refresh_summary': refresh_summary,
        'refresh_error': refresh_error,
        'refresh_info': refresh_info,
        'change_limit_percent': f"{PRICE_CHANGE_LIMIT * 100:.0f}%",
    }
    return render(request, 'glidepath_app/virtual_funds.html', context)


@admin_required
def fund_provider_detail(request, provider_id=None):
    """Add or edit a fund provider (admin only)."""
    provider = FundProvider.objects.filter(id=provider_id).first() if provider_id else None
    if provider_id and provider is None:
        return redirect('virtual_funds')

    if request.method == 'POST':
        form = FundProviderForm(request.POST, instance=provider)
        if form.is_valid():
            form.save()
            return redirect('virtual_funds')
    else:
        form = FundProviderForm(instance=provider)

    context = {'form': form, 'provider': provider, 'is_edit': provider is not None, 'is_admin': True}
    return render(request, 'glidepath_app/fund_provider_detail.html', context)


@admin_required
@require_POST
def delete_fund_provider(request, provider_id):
    """Delete a fund provider (cascades to its virtual funds)."""
    FundProvider.objects.filter(id=provider_id).delete()
    return redirect('virtual_funds')


@admin_required
def virtual_fund_detail(request, fund_id=None):
    """Add or edit a virtual fund, including its composition breakdown (admin only)."""
    fund = VirtualFund.objects.filter(id=fund_id).first() if fund_id else None
    if fund_id and fund is None:
        return redirect('virtual_funds')

    if request.method == 'POST':
        form = VirtualFundForm(request.POST, instance=fund)
        # Bind to the existing fund, or a transient instance for create, so the
        # composition can be validated BEFORE anything is written.
        formset = VirtualFundCompositionFormSet(request.POST, instance=fund or VirtualFund())
        if form.is_valid() and formset.is_valid():
            # Atomic so an invalid composition never leaves an orphaned fund, and a
            # later DB error rolls back the fund's field changes too.
            with transaction.atomic():
                saved_fund = form.save()
                formset.instance = saved_fund
                formset.save()
            return redirect('virtual_funds')
    else:
        form = VirtualFundForm(instance=fund)
        formset = VirtualFundCompositionFormSet(instance=fund)

    context = {
        'form': form,
        'formset': formset,
        'fund': fund,
        'is_edit': fund is not None,
        'is_admin': True,
    }
    return render(request, 'glidepath_app/virtual_fund_detail.html', context)


@admin_required
@require_POST
def delete_virtual_fund(request, fund_id):
    """Delete a virtual fund (cascades to its composition)."""
    VirtualFund.objects.filter(id=fund_id).delete()
    return redirect('virtual_funds')


def _refresh_provider_with_cooldown(provider, is_admin=True, portfolio=None):
    """Run a virtual-fund price refresh, honoring the cooldown.

    Returns (level, message) where level is 'info' (throttled), 'error', or
    'success'. Shared by the admin Virtual Funds page and the 529 dashboard;
    ``is_admin`` picks the wording for prices past the change limit (only an
    admin can accept them). Admins get the fund names (the list comes from
    every user's holdings); anyone else gets a generic notice, and only when
    one of ``portfolio``'s own holdings refuses a new price for the limit.
    last_price_refresh is stamped only when prices were retrieved, so the cooldown
    blocks re-polling without blocking retries of failed/empty fetches.
    """
    from django.utils import timezone

    if provider.last_price_refresh:
        elapsed = (timezone.now() - provider.last_price_refresh).total_seconds()
        if elapsed < PRICE_REFRESH_COOLDOWN_SECONDS:
            mins = int((PRICE_REFRESH_COOLDOWN_SECONDS - elapsed) // 60) + 1
            return ('info',
                    f"{provider.name}: prices were refreshed {int(elapsed // 60)} min ago. "
                    f"They update infrequently — try again in about {mins} min.")

    try:
        result = refresh_virtual_fund_prices(provider.slug)
    except (ValueError, requests.RequestException) as exc:
        logger.exception("Price refresh failed for provider %s", provider.slug)
        return ('error', f"Price refresh failed: {exc}")

    if result['updated'] == 0:
        detail = f"returned {result['scraped_count']} row(s) but none matched a seeded fund"
        if result['scraped_count'] == 0:
            detail = "returned no prices (the feed may have changed or be unavailable)"
        return ('error',
                f"{provider.name}: no prices were updated — the scraper {detail}. "
                "Check fund names against the provider, then try again.")

    summary = f"{provider.name}: updated {result['updated']} of {result['scraped_count']} scraped fund(s)."
    if result['not_updated']:
        summary += f" No price for {len(result['not_updated'])} fund(s)."
    if result['unmatched_scraped']:
        summary += f" {len(result['unmatched_scraped'])} scraped row(s) matched no fund."
    if result.get('undated'):
        summary += (f" {len(result['undated'])} price(s) had no date, so they don't "
                    "revalue holdings.")
    limit = f"{PRICE_CHANGE_LIMIT * 100:.0f}%"
    if is_admin and result.get('over_limit'):
        summary += (f" {len(result['over_limit'])} price(s) moved more than {limit} "
                    "from the imported prices and aren't used yet: "
                    f"{', '.join(result['over_limit'])}. If they're right, accept them "
                    "under \"Price changes to accept\" on the Virtual Funds page.")
    elif portfolio is not None and _holdings_refuse_for_limit(portfolio):
        summary += (f" A price change over {limit} for your holdings is waiting for an "
                    "admin to accept it.")
    return ('success', summary)


def _holdings_refuse_for_limit(portfolio):
    """True when one of the portfolio's own 529 holdings refuses the fund's
    current price only for the change limit (read after the refresh)."""
    from .account_services import REFUSED_LIMIT, value_position
    return any(value_position(position).refused == REFUSED_LIMIT
               for position in member_holdings(portfolio, upload_type='nysaves')['included'])


def _provider_for_education_portfolio(portfolio):
    """The FundProvider backing this education portfolio's held virtual funds, or None."""
    for position in member_holdings(portfolio, upload_type='nysaves')['included']:
        if position.virtual_fund and position.virtual_fund.provider:
            return position.virtual_fund.provider
    return None


@admin_required
@require_POST
def refresh_provider_prices(request, provider_id):
    """Manually trigger a price refresh for a provider's virtual funds (admin)."""
    provider = FundProvider.objects.filter(id=provider_id).first()
    if provider is None:
        return redirect('virtual_funds')
    level, message = _refresh_provider_with_cooldown(provider)
    session_key = {'info': 'vf_refresh_info', 'error': 'vf_refresh_error',
                   'success': 'vf_refresh_summary'}[level]
    request.session[session_key] = message
    return redirect('virtual_funds')


@admin_required
@require_POST
def accept_fund_prices(request):
    """Accept the selected virtual-fund prices that moved past the change
    limit (admin only, ADR-0014).

    Each ``accept`` value is ``<fund id>|<unit price>|<price date>`` as the
    page showed it. A price is accepted only if it is still the fund's stored
    price (``account_services.accept_fund_price``); nothing is re-fetched.
    """
    from datetime import date
    from decimal import Decimal, InvalidOperation

    accepted, stale = [], 0
    for value in request.POST.getlist('accept'):
        try:
            fund_id, price, day = value.split('|')
            fund_id = uuid.UUID(fund_id)
            price, day = Decimal(price), date.fromisoformat(day)
        except (ValueError, InvalidOperation):
            stale += 1
            continue
        if not price.is_finite():
            stale += 1
            continue
        if accept_fund_price(fund_id, price, day):
            accepted.append(fund_id)
        else:
            stale += 1
    if accepted:
        logger.info("Admin user %s accepted prices for virtual fund ids %s",
                    request.user.pk, ", ".join(str(fund_id) for fund_id in accepted))
        names = VirtualFund.objects.filter(pk__in=accepted).order_by('name')
        request.session['vf_refresh_summary'] = (
            f"Accepted {len(accepted)} price(s): "
            f"{', '.join(fund.name for fund in names)}. Holdings now use them.")
    if stale:
        request.session['vf_refresh_error'] = (
            f"{stale} price(s) weren't accepted: the price changed since the page "
            "loaded, or it is dated after today. Review the list again.")
    if not accepted and not stale:
        request.session['vf_refresh_info'] = "No prices were selected."
    return redirect('virtual_funds')


@admin_required
@require_POST
def revoke_fund_prices(request):
    """Revoke an admin's acceptance of a virtual-fund price (admin only,
    ADR-0014, #199), so holdings check newer prices against their imported
    prices again.

    Each ``revoke`` value is ``<fund id>|<accepted price>|<accepted date>`` as
    the page showed it. An acceptance is revoked only if it is still the
    fund's stored one (``account_services.revoke_fund_price``).
    """
    from datetime import date
    from decimal import Decimal, InvalidOperation

    revoked, stale, none = [], 0, 0
    for value in request.POST.getlist('revoke'):
        try:
            fund_id, price, day = value.split('|')
            fund_id = uuid.UUID(fund_id)
            price, day = Decimal(price), date.fromisoformat(day)
        except (ValueError, InvalidOperation):
            stale += 1
            continue
        if not price.is_finite():
            stale += 1
            continue
        result = revoke_fund_price(fund_id, price, day)
        if result == REVOKED:
            revoked.append(fund_id)
        elif result == REVOKE_NONE:
            none += 1
        else:
            stale += 1
    if revoked:
        logger.info("Admin user %s revoked accepted prices for virtual fund ids %s",
                    request.user.pk, ", ".join(str(fund_id) for fund_id in revoked))
        names = VirtualFund.objects.filter(pk__in=revoked).order_by('name')
        request.session['vf_refresh_summary'] = (
            f"Revoked {len(revoked)} accepted price(s): "
            f"{', '.join(fund.name for fund in names)}. Holdings check newer prices "
            f"against their imported prices again.")
    if stale:
        request.session['vf_refresh_error'] = (
            f"{stale} acceptance(s) weren't revoked: the accepted price changed since "
            "the page loaded. Review the list again.")
    if not revoked and (none or not stale):
        request.session['vf_refresh_info'] = "There was no accepted price to revoke."
    return redirect('virtual_funds')


@require_POST
def refresh_education_prices(request, portfolio_id):
    """Refresh 529 prices from the education dashboard.

    Available to the portfolio owner (not admin-only): the price feed is shared,
    read-only, and cooldown-gated, so a 529 holder can freshen their own valuation.
    Editing providers/funds stays admin-only on the Virtual Funds page.
    """
    current_user, is_admin = _acting_user(request)
    portfolio = Portfolio.objects.filter(id=portfolio_id).first()
    if portfolio is None or not _can_access(portfolio, current_user, is_admin) \
            or portfolio.account_type != 'education':
        return redirect('portfolios')

    provider = _provider_for_education_portfolio(portfolio)
    if provider is None:
        request.session['edu_refresh_level'] = 'error'
        request.session['edu_refresh_message'] = "No 529 provider found for this portfolio's holdings."
    else:
        level, message = _refresh_provider_with_cooldown(provider, is_admin, portfolio)
        request.session['edu_refresh_level'] = level
        request.session['edu_refresh_message'] = message
    return redirect('education_dashboard', portfolio_id=portfolio.id)


@sensitive_post_parameters('current_password')
def bookmarklet_import(request, source):
    """Page for one source's import token and bookmarklets (#104, #128).

    The token belongs to the *acting* account (the user an admin has switched
    to, else the signed-in user), so imports land where a CSV upload would.
    It authenticates the cross-origin POST from the bookmarklet (the
    institution's page can't send a session cookie), for this source only.

    POST ``create`` (needs step-up by the signed-in user) issues a token,
    replacing any old one for this source, and renders the page with the
    Send bookmarklet carrying it. That response is the only place the
    plaintext appears: it isn't stored, redirected through the session, or
    cached. POST ``revoke`` revokes the token without step-up.
    """
    spec = import_sources.SOURCES.get(source)
    if spec is None:
        raise Http404
    user, _is_admin = _acting_user(request)
    if user is None:
        return redirect('login')
    page_url = reverse('bookmarklet_import', kwargs={'source': spec.slug})

    new_token = None
    message = None
    if request.method == 'POST':
        if 'revoke' in request.POST:
            import_tokens.revoke(user, revoked_by=request.user, scope=spec.scope)
            return redirect(page_url)
        if 'create' in request.POST:
            if not step_up_ok(request, request.POST.get('current_password', '')):
                logger.warning('Import token: user %s, acting as %s: step-up failed',
                               request.user.pk, user.pk)
                if not request.user.is_authenticated:
                    return redirect('login')  # too many wrong current passwords
                message = STEP_UP_FAILED_MESSAGE
            else:
                _row, new_token = import_tokens.issue(user, created_by=request.user, scope=spec.scope)

    token = import_tokens.current(user, scope=spec.scope)
    now = timezone.now()
    try:
        submit_url = site_url(request, reverse('bookmarklet_import_submit', kwargs={'source': spec.slug}))
    except ImproperlyConfigured:
        submit_url = None  # the page asks the admin to set GLIDEPATH_BASE_URL
    send_code = None
    if new_token and submit_url:
        send_code = bookmarklets.render(spec.send_bookmarklet, token=new_token, submit_url=submit_url)
    response = render(request, spec.template, {
        'source': spec,
        'page_url': page_url,
        'new_token': new_token,
        'send_code': send_code,
        'csv_code': bookmarklets.render('nysaves-copy-csv') if spec.slug == 'nysaves' else None,
        'token': token,
        'token_prefix': import_tokens.TOKEN_PREFIX,
        'token_usable': token is not None and token.is_usable(now),
        'token_expired': token is not None and token.revoked_at is None and not token.is_usable(now),
        'token_expires_soon': token is not None and token.is_usable(now) and
            token.expires_at - now < timedelta(days=import_tokens.EXPIRY_WARNING_DAYS),
        'token_days': settings.IMPORT_TOKEN_DAYS,
        'message': message,
        'has_password': request.user.has_usable_password(),
        'submit_url': submit_url,
        'import_account': user,
    })
    if new_token:
        add_never_cache_headers(response)
    return response


def import_token_rejected(label):
    return ('Import token not accepted: it may have expired or been replaced or revoked. '
            f"Create a new token on Glidepath's {label} import page and drag the Send bookmarklet again.")


IMPORT_TOKEN_REJECTED = import_token_rejected('NYSaves')
NO_ACCOUNT_NUMBER = import_sources.NO_ACCOUNT_NUMBER
# Body cap: far more than any real positions page sends.
MAX_IMPORT_BODY = 64 * 1024


def _cors(response):
    """Allow the bookmarklet (running on the institution's site) to read the response.

    The endpoint is authenticated by a bearer token in the body, not by cookies,
    so a wildcard origin carries no credential risk."""
    response['Access-Control-Allow-Origin'] = '*'
    response['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
    response['Access-Control-Allow-Headers'] = 'Content-Type'
    return response


def _refuse(error, status):
    return _cors(JsonResponse({'ok': False, 'error': error}, status=status))


@login_not_required
@csrf_exempt
@require_http_methods(['POST', 'OPTIONS'])
def bookmarklet_import_submit(request, source):
    """Token-authenticated holdings import for a bookmarklet (cross-origin POST, #128).

    Body (text/plain JSON, to avoid a CORS preflight): {token, accounts:
    [{account_number, account_name, positions}]}, or the NYSaves
    single-account shape {token, account_number, account_name, positions};
    see import_sources. The token must have this source's scope, and no
    submitted number may belong to another institution. Returns {ok,
    accounts, matched, unmatched, errors, warnings, replaced, replaced_note,
    omitted, omitted_note, upload_id} with CORS headers; matched counts
    stored positions, replaced counts earlier same-day imports this one
    replaced, and omitted lists (last 4 only) accounts of the latest dated
    export of this source that the post leaves out. With "preview": true it
    stores nothing and returns {ok, preview, accounts, positions, omitted,
    omitted_note}.
    """
    spec = import_sources.SOURCES.get(source)
    if spec is None:
        return _refuse('Unknown import source.', 404)
    if request.method == 'OPTIONS':
        return _cors(HttpResponse(status=204))

    # Cap the body before reading it (Django's own limit would answer without
    # CORS), and again on what arrived.
    try:
        declared = int(request.META.get('CONTENT_LENGTH') or 0)
    except ValueError:
        declared = 0
    if declared > MAX_IMPORT_BODY or len(request.body) > MAX_IMPORT_BODY:
        return _refuse('Payload too large.', 413)
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (ValueError, UnicodeDecodeError, RecursionError):  # RecursionError: deep nesting
        return _refuse('Invalid JSON body.', 400)
    if not isinstance(payload, dict):
        return _refuse('Invalid JSON body.', 400)

    # import_tokens.authenticate checks the hash, scope, expiry, revocation,
    # and that the user is active; every failure gets the same answer.
    token = payload.get('token')
    user = import_tokens.authenticate(token.strip() if isinstance(token, str) else None, spec.scope)
    if user is None:
        return _refuse(import_token_rejected(spec.label), 401)

    # Refused before anything is written: blank account numbers (#188), too
    # many accounts or positions, and numbers another institution holds.
    try:
        accounts = import_sources.submitted_accounts(payload, spec.single_account_shape)
    except import_sources.PayloadError as exc:
        return _refuse(str(exc), 400)
    numbers = [a.number for a in accounts]
    positions = sum(len(a.positions) for a in accounts)
    # One transaction (IMMEDIATE on SQLite, so it holds the write lock from
    # the start): no other import can claim a number between the check and
    # the write.
    with transaction.atomic():
        conflicts = import_sources.institution_conflicts(user, spec.upload_type, numbers)
        if conflicts:
            logger.warning('Bookmarklet import (%s): user %s: %d account(s) belong to another institution',
                           spec.slug, user.pk, len(conflicts))
            return _refuse(import_sources.conflict_error(conflicts), 400)
        omitted, export = import_sources.omitted_from_latest_export(user, spec.upload_type, numbers)
        note = import_sources.omitted_note(spec.label, omitted, export)
        if payload.get('preview') is True:
            logger.info('Bookmarklet preview (%s): user %s, %d account(s), %d position(s), %d omitted',
                        spec.slug, user.pk, len(accounts), positions, len(omitted))
            return _cors(JsonResponse({
                'ok': True, 'preview': True, 'accounts': len(accounts),
                'positions': positions, 'omitted': omitted, 'omitted_note': note,
            }))
        try:
            result = spec.ingest(accounts, user)
        except ValueError as exc:
            return _refuse(str(exc), 422)

    logger.info('Bookmarklet import (%s): user %s, upload %s', spec.slug, user.pk, result['upload'].pk)
    return _cors(JsonResponse({
        'ok': True,
        'accounts': len(accounts),
        'matched': result['matched'],
        'unmatched': result['unmatched'],
        'errors': result['errors'],
        'warnings': result['warnings'],
        'replaced': result['replaced'],
        'replaced_note': replaced_note(result['replaced']),
        'omitted': omitted,
        'omitted_note': note,
        'upload_id': str(result['upload'].id),
    }))
