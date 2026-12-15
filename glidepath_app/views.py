import json
import csv
import io
import logging
import math

import requests

from django.db import transaction
from django.http import HttpResponse, JsonResponse, HttpResponseForbidden
from django.shortcuts import render, redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from .timeutil import current_calendar_year
from django.views.decorators.http import require_POST, require_http_methods
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.debug import sensitive_post_parameters
from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
from django.contrib.auth.hashers import check_password

from .encryption import RECOVERY_COMMAND, development_key_in_use
from .fields import development_key_values_exist
from .forms import GlidepathRuleUploadForm, APISettingsForm, FundForm, UserForm, IdentityProviderForm, AccountUploadForm, PortfolioForm, AssumptionUploadForm, SessionSettingsForm, FundProviderForm, VirtualFundForm, VirtualFundCompositionFormSet
from .models import GlidepathRule, RuleSet, APISettings, Fund, AssetCategory, User, IdentityProvider, Account, AccountUpload, AccountPosition, Portfolio, PortfolioAccount, PortfolioItem, AssumptionUpload, AssumptionData, SessionSettings, FundProvider, VirtualFund
from .services import export_glidepath_rules, import_glidepath_rules, import_blackrock_assumptions
from .ticker_service import query_ticker as query_ticker_service
from .account_services import import_fidelity_csv, NYSAVES_UNSTORABLE_SUFFIX, import_etrade_csv, parse_nysaves_csv, ingest_nysaves_rows, replaced_note, get_portfolio_analysis, analyze_portfolio, float_payload, calculate_rebalance_recommendations, describe_unvalued, unvalued_warning, current_uploads, missing_from_newer_exports, sync_accounts, member_holdings, portfolio_membership, excluded_warning, Membership
from .scraper_service import refresh_virtual_fund_prices
from .decorators import admin_required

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
    """Home page view - provides overview and navigation."""
    is_admin = request.session.get('is_admin', False)
    return render(request, "glidepath_app/home.html", {'is_admin': is_admin})


# Error reports never show these POST values.
@sensitive_post_parameters(
    'alpha_vantage_api_key', 'finnhub_api_key', 'polygon_api_key', 'eodhd_api_key',
    'new_password', 'confirm_password',
)
def settings_view(request):
    """Settings page view - manage API keys, users, identity providers, and session settings."""
    from django.contrib.auth.hashers import make_password

    api_settings = APISettings.get_settings()
    session_settings = SessionSettings.get_settings()
    api_success_message = None
    session_success_message = None
    password_success_message = None
    password_error_message = None

    # Check if user is admin
    is_admin = request.session.get('is_admin', False)
    user_id = request.session.get('user_id')

    # Initialize forms
    api_form = APISettingsForm(instance=api_settings)
    session_form = SessionSettingsForm(instance=session_settings)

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
        # Handle Password Change form (for regular users)
        elif 'password_change_submit' in request.POST:
            if user_id:
                try:
                    user = User.objects.get(id=user_id)
                    new_password = request.POST.get('new_password', '')
                    confirm_password = request.POST.get('confirm_password', '')

                    if not new_password:
                        password_error_message = "Password cannot be empty."
                    elif new_password != confirm_password:
                        password_error_message = "Passwords do not match."
                    elif len(new_password) < 8:
                        password_error_message = "Password must be at least 8 characters long."
                    else:
                        # Update password
                        user.password = make_password(new_password)
                        user.save()
                        password_success_message = "Password changed successfully!"
                except User.DoesNotExist:
                    password_error_message = "User not found."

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
        "password_error_message": password_error_message,
        "users": users,
        "identity_providers": identity_providers,
        "funds_upload_success": funds_upload_success,
        "funds_upload_error": funds_upload_error,
        "api_settings": api_settings,
        "is_admin": is_admin,
        "encryption_warning": encryption_warning,
        "encryption_recovery_command": RECOVERY_COMMAND,
    }

    return render(request, "glidepath_app/settings.html", context)


def rules_view(request):
    """Rules management view - upload, manage, and visualize glidepath rules."""
    error = None
    new_set = None
    is_admin = request.session.get('is_admin', False)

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
    is_admin = request.session.get('is_admin', False)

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


def accounts_view(request):
    """Accounts management view - manage investment accounts."""
    error = None
    success = None
    warning = None

    # Determine which user's data to show
    # Get the logged-in user
    user_id = request.session.get('user_id')
    is_admin = request.session.get('is_admin', False)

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
        form = AccountUploadForm(request.POST, request.FILES)
        if form.is_valid():
            try:
                upload_type = form.cleaned_data['upload_type']
                file_obj = form.cleaned_data['file']
                filename = file_obj.name

                # Import based on type
                if upload_type in ('fidelity', 'etrade'):
                    importer = import_fidelity_csv if upload_type == 'fidelity' else import_etrade_csv
                    upload = importer(file_obj, current_user, filename)
                    success = " ".join(filter(None, [
                        f"Successfully uploaded {upload.entry_count} positions from {filename}.",
                        replaced_note(upload.replaced_uploads)]))
                    unvalued = [
                        {'account_number': p.account_number, 'ticker': p.symbol,
                         'text': p.current_value}
                        for p in upload.positions.filter(current_value_decimal__isnull=True)
                    ]
                    if unvalued:
                        warning = (
                            f"{len(unvalued)} position(s) have a blank or unreadable value "
                            "and will be left out of portfolio totals: "
                            f"{describe_unvalued(unvalued)}."
                        )
                elif upload_type == 'nysaves':
                    result = parse_nysaves_csv(file_obj, current_user, filename)
                    success = " ".join(filter(None, [
                        f"Successfully uploaded {result['matched']} position(s) from {filename}.",
                        replaced_note(result['replaced'])]))
                    warnings = []
                    if result['unmatched']:
                        unmatched = sorted(set(result['unmatched']))
                        warnings.append(
                            f"{len(unmatched)} portfolio name(s) did not match a known "
                            f"NYSaves fund and were skipped: {', '.join(unmatched)}."
                        )
                    if result.get('errors'):
                        too_big = [e for e in result['errors'] if e.endswith(NYSAVES_UNSTORABLE_SUFFIX)]
                        unvalued_errs = [e for e in result['errors'] if e not in too_big]
                        if unvalued_errs:
                            warnings.append(
                                f"{len(unvalued_errs)} position(s) could not be valued and were "
                                f"skipped: {'; '.join(unvalued_errs)}. Refresh prices or supply "
                                "Unit Price/Current Value, then re-upload."
                            )
                        if too_big:
                            warnings.append(
                                f"{len(too_big)} position(s) were skipped: {'; '.join(too_big)}. "
                                "Correct Units or Unit Price, then re-upload."
                            )
                    warnings.extend(result.get('warnings') or [])
                    if warnings:
                        warning = " ".join(warnings)
                else:
                    error = f"Unsupported upload type: {upload_type}"

            except ValueError as exc:
                error = str(exc)
            except Exception as exc:
                error = f"Error uploading file: {str(exc)}"
    else:
        form = AccountUploadForm()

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
        'success': success,
        'warning': warning,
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
    """Resolve (current_user, is_admin) for the session, honoring an admin's
    selected_user. current_user is None when not logged in."""
    user_id = request.session.get('user_id')
    is_admin = request.session.get('is_admin', False)
    if is_admin and request.session.get('selected_user_id'):
        current_user = User.objects.filter(id=request.session['selected_user_id']).first() \
            or (User.objects.filter(id=user_id).first() if user_id else None)
    else:
        current_user = User.objects.filter(id=user_id).first() if user_id else None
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
    user_id = request.session.get('user_id')
    is_admin = request.session.get('is_admin', False)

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
    user_id = request.session.get('user_id')
    is_admin = request.session.get('is_admin', False)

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

    def _amount(field):
        amount = _parse_money(request.POST.get(field))
        if amount is None:
            raise ValueError("Enter a valid dollar amount (e.g. 12345.67).")
        if amount <= 0:
            raise ValueError("Amount must be greater than zero.")
        return amount

    if request.method == 'POST':
        action = request.POST.get('action', '')
        try:
            if action == 'add_value':
                account = (request.POST.get('account_number') or '').strip()
                symbol = (request.POST.get('symbol') or '').strip()
                if bool(account) == bool(symbol):
                    raise ValueError("Enter an account number OR a fund/symbol (exactly one).")
                HistoricalValue.objects.update_or_create(
                    user=current_user, year=_year(),
                    account_number=account, symbol=symbol,
                    defaults={'value': _amount('value')},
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

    # Group entries per year for display; totals accumulate in the same pass
    # so the headers always agree with the rows beneath them.
    values = HistoricalValue.objects.filter(user=current_user)
    flows = HistoricalCashFlow.objects.filter(user=current_user)
    years = {}

    def _bucket(year):
        return years.setdefault(year, {
            'year': year, 'values': [], 'value_total': Decimal('0'), 'flows': [],
            'contributions': Decimal('0'), 'withdrawals': Decimal('0'),
        })

    for entry in values:
        bucket = _bucket(entry.year)
        bucket['values'].append(entry)
        bucket['value_total'] += entry.value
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
    }
    return render(request, 'glidepath_app/history.html', context)


def history_csv_template(request):
    """Serve a downloadable starter CSV for history batch uploads."""
    content = (
        "Year,Type,Account Number,Symbol,Label,Amount\n"
        "2023,value,224191631,,,150000.00\n"
        "2023,value,,VTI,,25000.00\n"
        "2023,contribution,224191631,,Annual contribution,6500\n"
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
    # plus price staleness.
    from .file_dates import is_stale
    holdings = []
    provider = None
    members = member_holdings(portfolio, upload_type='nysaves')
    for position in members['included']:
        upload = position.upload
        vf = position.virtual_fund
        if vf and vf.provider:
            provider = vf.provider
        holdings.append({
            'account_number': position.account_number,
            'fund_name': vf.name if vf else position.symbol,
            'units': position.quantity,
            'unit_price': position.last_price,
            'value': position.current_value,
            'price_as_of': vf.price_as_of if vf else None,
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


def login_view(request):
    """Login view - handle user authentication."""
    # If already logged in, redirect to home
    if request.session.get('user_id'):
        return redirect('home')

    # Get enabled identity providers
    enabled_providers = IdentityProvider.objects.filter(disabled=False).order_by('name')

    error = None
    if request.method == 'POST':
        username = request.POST.get('username', '').strip()
        password = request.POST.get('password', '')
        remember_me = request.POST.get('remember_me') == 'on'

        # Authenticate user
        try:
            user = User.objects.get(username=username)

            # Check if user is disabled
            if user.disabled:
                error = "This account has been disabled."
            # Check if password is set (internal user)
            elif not user.password:
                error = "This account uses external authentication."
            # Verify password
            elif check_password(password, user.password):
                # New session key on login (prevents session fixation).
                request.session.cycle_key()
                request.session['user_id'] = str(user.id)
                request.session['username'] = user.username
                request.session['user_email'] = user.email
                request.session['user_name'] = user.name
                request.session['identity_provider_name'] = user.identity_provider.name if user.identity_provider else ''
                request.session['is_admin'] = user.is_admin()

                # Set session expiry based on remember me
                session_settings = SessionSettings.get_settings()
                if remember_me:
                    # Remember me - session persists for configured timeout
                    request.session.set_expiry(session_settings.session_timeout_minutes * 60)
                else:
                    # Session expires when browser closes
                    request.session.set_expiry(0)

                # Explicitly save the session
                request.session.save()

                # Redirect to home
                return redirect('home')
            else:
                error = "Invalid username or password."
        except User.DoesNotExist:
            error = "Invalid username or password."

    return render(request, "glidepath_app/login.html", {
        'error': error,
        'enabled_providers': enabled_providers,
    })


def logout_view(request):
    """Logout view - handle user logout."""
    # Clear session
    request.session.flush()
    return redirect('login')


def oauth_login(request, provider_id):
    """Initiate OAuth2/OIDC login flow."""
    import urllib.parse
    import secrets
    import logging

    logger = logging.getLogger(__name__)

    logger.info(f"=== OAuth Login Initiated ===")
    logger.info(f"Provider ID: {provider_id}")
    logger.info(f"Request Host: {request.get_host()}")
    logger.info(f"Request is_secure: {request.is_secure()}")

    try:
        provider = IdentityProvider.objects.get(id=provider_id, disabled=False)
        logger.info(f"Provider found: {provider.name}")
    except IdentityProvider.DoesNotExist:
        error_msg = f"Identity provider {provider_id} not found or disabled."
        logger.warning(f"OAuth login attempt: {error_msg}")
        return render(request, "glidepath_app/login.html", {
            'error': error_msg,
            'enabled_providers': IdentityProvider.objects.filter(disabled=False).order_by('name'),
        })

    # Log raw provider configuration
    logger.info(f"Provider configuration:")
    logger.info(f"  - name: {provider.name}")
    logger.info(f"  - authorization_url: {provider.authorization_url}")
    logger.info(f"  - token_url: {provider.token_url}")
    client_id_display = f"{provider.client_id[:20]}..." if len(provider.client_id) > 20 else provider.client_id
    logger.info(f"  - client_id: {client_id_display}")
    logger.info(f"  - scopes: {provider.scopes}")
    logger.info(f"  - redirect_url: {provider.redirect_url}")
    logger.info(f"  - disabled: {provider.disabled}")

    # Validate required configuration
    validation_errors = []
    if not provider.authorization_url:
        validation_errors.append("Authorization URL not configured")
    if not provider.client_id:
        validation_errors.append("Client ID not configured")
    if not provider.scopes:
        validation_errors.append("Scopes not configured")
    if not provider.redirect_url:
        validation_errors.append("Redirect URL not configured")

    if validation_errors:
        error_msg = f"Identity provider '{provider.name}' is misconfigured: {'; '.join(validation_errors)}"
        logger.error(f"OAuth login attempt: {error_msg}")
        return render(request, "glidepath_app/login.html", {
            'error': error_msg,
            'enabled_providers': IdentityProvider.objects.filter(disabled=False).order_by('name'),
        })

    # Generate state for CSRF protection
    state = secrets.token_urlsafe(32)
    request.session['oauth_state'] = state
    request.session['oauth_provider_id'] = str(provider.id)
    request.session.save()  # Explicitly save session before redirect
    logger.info(f"Session state saved with state token: {state[:20]}...")

    # Build authorization URL
    redirect_uri = provider.redirect_url.replace('<glidepath fqdn>', request.get_host())
    logger.info(f"Initial redirect_uri: {redirect_uri}")

    # Determine protocol - check X-Forwarded-Proto header first (set by reverse proxies)
    # Fall back to request.is_secure() if behind proxy, default to https
    protocol = 'https'
    forwarded_proto = request.META.get('HTTP_X_FORWARDED_PROTO')
    if forwarded_proto:
        protocol = forwarded_proto
        logger.info(f"Protocol from X-Forwarded-Proto header: {protocol}")
    elif request.is_secure():
        protocol = 'https'
        logger.info(f"Protocol from request.is_secure(): {protocol}")
    else:
        # Default to https for OAuth (assume behind reverse proxy if is_secure is False)
        logger.info(f"Using default protocol: {protocol} (assuming reverse proxy)")

    # Add protocol if redirect_uri doesn't have one
    if not redirect_uri.startswith(('http://', 'https://')):
        redirect_uri = f"{protocol}://{redirect_uri}"
        logger.info(f"Added protocol, redirect_uri updated to: {redirect_uri}")

    params = {
        'client_id': provider.client_id,
        'redirect_uri': redirect_uri,
        'response_type': 'code',
        'scope': provider.scopes,
        'state': state,
    }

    logger.info(f"OAuth parameters:")
    for key, value in params.items():
        if key in ['client_id', 'state']:
            display_value = f"{value[:20]}..." if len(value) > 20 else value
        else:
            display_value = value
        logger.info(f"  - {key}: {display_value}")

    auth_url = f"{provider.authorization_url}?{urllib.parse.urlencode(params)}"
    logger.info(f"Constructed auth_url: {auth_url}")

    logger.info(f"Redirecting to OAuth provider: {provider.name}")

    logger.info(f"=== OAuth Login Redirect ===")

    response = redirect(auth_url)
    logger.info(f"Redirect response status: {response.status_code}")

    logger.info(f"Redirect response location: {response.get('Location', 'NOT SET')}")

    return response


def oauth_callback(request, provider_id):
    """Handle OAuth2/OIDC callback."""
    import urllib.parse
    import requests
    import json
    import logging
    from django.contrib.auth.hashers import make_password

    logger = logging.getLogger(__name__)

    logger.info("=== OAuth Callback Initiated ===")
    logger.info(f"Provider ID from URL: {provider_id}")

    # Verify state to prevent CSRF
    state = request.GET.get('state')
    session_state = request.session.get('oauth_state')
    session_provider_id = request.session.get('oauth_provider_id')

    logger.info(f"State from URL: {state[:20] if state else 'MISSING'}...")
    logger.info(f"State from session: {session_state[:20] if session_state else 'MISSING'}...")
    logger.info(f"Provider ID from session: {session_provider_id}")

    if not state or state != session_state or str(provider_id) != session_provider_id:
        error_msg = "Invalid state parameter or provider mismatch."
        if not state:
            error_msg += " (Missing state in URL)"
        elif state != session_state:
            error_msg += f" (State mismatch: {state[:20]}... != {session_state[:20] if session_state else 'None'}...)"
        if str(provider_id) != session_provider_id:
            error_msg += f" (Provider mismatch: {provider_id} != {session_provider_id})"
        logger.warning(error_msg)
        return HttpResponseForbidden(error_msg)

    # Clean up session state
    del request.session['oauth_state']
    del request.session['oauth_provider_id']
    logger.info("Session state cleaned up")

    # Get authorization code
    code = request.GET.get('code')
    logger.info(f"Authorization code from URL: {code[:20] if code else 'MISSING'}...")

    if not code:
        error_msg = "Authorization code not provided."
        logger.error(error_msg)
        return HttpResponseForbidden(error_msg)

    try:
        provider = IdentityProvider.objects.get(id=provider_id, disabled=False)
        logger.info(f"Provider found: {provider.name}")
    except IdentityProvider.DoesNotExist:
        error_msg = "Identity provider not found or disabled."
        logger.error(error_msg)
        return HttpResponseForbidden(error_msg)

    # Exchange code for tokens
    # Build redirect_uri with protocol (must match the one sent to authorization endpoint)
    token_redirect_uri = provider.redirect_url.replace('<glidepath fqdn>', request.get_host())

    # Determine protocol - same logic as oauth_login
    protocol = 'https'
    forwarded_proto = request.META.get('HTTP_X_FORWARDED_PROTO')
    if forwarded_proto:
        protocol = forwarded_proto
    elif request.is_secure():
        protocol = 'https'

    # Add protocol if redirect_uri doesn't have one
    if not token_redirect_uri.startswith(('http://', 'https://')):
        token_redirect_uri = f"{protocol}://{token_redirect_uri}"

    token_data = {
        'grant_type': 'authorization_code',
        'code': code,
        'redirect_uri': token_redirect_uri,
        'client_id': provider.client_id,
        'client_secret': provider.client_secret,
    }

    logger.info(f"Token redirect_uri: {token_redirect_uri}")

    logger.info(f"Exchanging code for tokens at: {provider.token_url}")

    try:
        token_response = requests.post(provider.token_url, data=token_data, timeout=15)
        logger.info(f"Token response status: {token_response.status_code}")

        token_response.raise_for_status()
        tokens = token_response.json()
        access_token = tokens.get('access_token')
        id_token = tokens.get('id_token')
        logger.info(f"Got access_token: {bool(access_token)}, id_token: {bool(id_token)}")

        # Fetch user info (try userinfo endpoint or decode ID token)
        user_info = None

        # Try to get userinfo from ID token (JWT)
        if id_token:
            logger.info("Attempting to decode ID token")
            # Simple JWT decode (not verifying signature for simplicity)
            # In production, you should verify the signature
            parts = id_token.split('.')
            if len(parts) == 3:
                import base64
                # Decode payload
                payload = parts[1]
                # Add padding if needed
                padding = 4 - len(payload) % 4
                if padding != 4:
                    payload += '=' * padding
                user_info = json.loads(base64.urlsafe_b64decode(payload))
                logger.info(f"Decoded user info from ID token: {list(user_info.keys())}")

        # If no user info from ID token, try a userinfo endpoint (common pattern)
        if not user_info and access_token:
            logger.info("Attempting to get user info from userinfo endpoint")
            # Try common userinfo endpoint pattern
            userinfo_url = provider.authorization_url.replace('/authorize', '/userinfo').replace('/oauth/authorize', '/oauth/userinfo')
            logger.info(f"Userinfo URL: {userinfo_url}")
            headers = {'Authorization': f'Bearer {access_token}'}
            userinfo_response = requests.get(userinfo_url, headers=headers, timeout=15)
            logger.info(f"Userinfo response status: {userinfo_response.status_code}")
            if userinfo_response.status_code == 200:
                user_info = userinfo_response.json()
                logger.info(f"Got user info: {list(user_info.keys())}")

        if not user_info:
            error_msg = "Could not retrieve user information from provider."
            logger.error(error_msg)
            return HttpResponseForbidden(error_msg)

        # Extract user data using JSON paths
        def get_nested_value(data, path):
            """Get nested value from dict using dot notation."""
            keys = path.split('.')
            value = data
            for key in keys:
                if isinstance(value, dict):
                    value = value.get(key)
                else:
                    return None
            return value

        external_id = get_nested_value(user_info, provider.identity_path)
        email = get_nested_value(user_info, provider.email_path)
        name = get_nested_value(user_info, provider.name_path) if provider.name_path else None

        logger.info(f"Extracted from provider: external_id={external_id}, email={email}, name={name}")

        if not external_id or not email:
            error_msg = "Could not extract required user information (identity or email)."
            logger.error(error_msg)
            return HttpResponseForbidden(error_msg)

        # Find or create user - using best practices lookup strategy
        # Step 1: Primary lookup - by provider + external_provider_id
        user = User.objects.filter(
            identity_provider=provider,
            external_provider_id=external_id
        ).first()

        logger.info(f"Primary lookup (provider+external_id): {'Found' if user else 'Not found'}")

        if not user:
            # Step 2: Secondary lookup - by email (for existing local users)
            user = User.objects.filter(email=email).first()

            if user:
                logger.info(f"Secondary lookup (email): Found user {user.username}")
                # Link existing user to provider
                user.identity_provider = provider
                user.external_provider_id = external_id
                logger.info(f"Linking existing user {user.username} to provider")
            elif provider.auto_provision_users:
                # Step 3: Create new user if auto-provisioning is enabled
                logger.info("Creating new user (auto-provisioning enabled)")

                # Generate username from email or external_id
                username = email.split('@')[0]
                # Ensure username is unique
                base_username = username
                counter = 1
                while User.objects.filter(username=username).exists():
                    username = f"{base_username}{counter}"
                    counter += 1

                user = User.objects.create(
                    username=username,
                    email=email,
                    name=name or email,
                    identity_provider=provider,
                    external_provider_id=external_id,
                    role=1,  # Default to regular user
                    disabled=False,
                    password='',  # No local password for OAuth users
                )
            else:
                return HttpResponseForbidden("User not found and auto-provisioning is disabled for this provider.")

        # Sync user information from provider on each login (best practice)
        # This keeps the user's profile up to date with the IdP
        user.email = email
        if name:
            user.name = name
        user.save()
        logger.info(f"Synced user info: email={email}, name={name}")

        # Check if user is disabled
        if user.disabled:
            return HttpResponseForbidden("This account has been disabled.")

        # Log the user in under a new session key (prevents session fixation).
        request.session.cycle_key()
        request.session['user_id'] = str(user.id)
        request.session['username'] = user.username
        request.session['user_email'] = user.email
        request.session['user_name'] = user.name
        request.session['identity_provider_name'] = provider.name
        request.session['is_admin'] = user.is_admin()

        # Set session expiry
        session_settings = SessionSettings.get_settings()
        request.session.set_expiry(session_settings.session_timeout_minutes * 60)

        # Explicitly save the session
        request.session.save()

        logger.info("Successfully authenticated user, redirecting to home")
        return redirect('home')

    except requests.RequestException as e:
        error_msg = f"Error communicating with identity provider: {str(e)}"
        logger.error(error_msg, exc_info=True)
        return HttpResponseForbidden(error_msg)
    except Exception as e:
        error_msg = f"Error processing authentication: {str(e)}"
        logger.error(error_msg, exc_info=True)
        return HttpResponseForbidden(error_msg)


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
    is_admin = request.session.get('is_admin', False)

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
            form.save()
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
            # Save the provider to get an ID
            provider = form.save(commit=False)
            # Set the system-generated redirect URL
            # Will be updated with actual FQDN placeholder
            provider.redirect_url = f"<glidepath fqdn>/auth/idp/{provider.id or 'NEW'}/oidc/callback"
            provider.save()
            # After save, update with actual ID if it was new
            if '/NEW/' in provider.redirect_url:
                provider.redirect_url = f"<glidepath fqdn>/auth/idp/{provider.id}/oidc/callback"
                provider.save()
            return redirect('settings')
    else:
        form = IdentityProviderForm(instance=provider)

    # Generate the redirect URL for display
    if provider and provider.id:
        redirect_url_display = f"<glidepath fqdn>/auth/idp/{provider.id}/oidc/callback"
    else:
        redirect_url_display = "<glidepath fqdn>/auth/idp/{id}/oidc/callback (will be generated after creation)"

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
    user_id = request.session.get('user_id')
    is_admin = request.session.get('is_admin', False)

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

    is_admin = request.session.get('is_admin', False)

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


def _refresh_provider_with_cooldown(provider):
    """Run a virtual-fund price refresh, honoring the cooldown.

    Returns (level, message) where level is 'info' (throttled), 'error', or
    'success'. Shared by the admin Virtual Funds page and the 529 dashboard.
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
    return ('success', summary)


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
        level, message = _refresh_provider_with_cooldown(provider)
        request.session['edu_refresh_level'] = level
        request.session['edu_refresh_message'] = message
    return redirect('education_dashboard', portfolio_id=portfolio.id)


def nysaves_import(request):
    """Page that shows the holdings-import token and the bookmarklets.

    The token belongs to the *acting* account (the user an admin has switched to,
    else the logged-in user), so imports land on the same account as a CSV upload
    would. POST rotates that account's token. The token authenticates the
    cross-origin POST from the bookmarklet (the NYSaves page can't send a session
    cookie)."""
    user, is_admin = _acting_user(request)
    if user is None:
        return redirect('login')

    if request.method == 'POST' and 'rotate' in request.POST:
        user.rotate_import_token()
        return redirect('nysaves_import')

    token = user.ensure_import_token()
    submit_url = request.build_absolute_uri(reverse('nysaves_import_submit'))
    return render(request, 'glidepath_app/nysaves_import.html', {
        'import_token': token,
        'submit_url': submit_url,
        'import_account': user,
    })


def _cors(response):
    """Allow the bookmarklet (running on nysaves.org) to read the response.

    The endpoint is authenticated by a bearer token in the body, not by cookies,
    so a wildcard origin carries no credential risk."""
    response['Access-Control-Allow-Origin'] = '*'
    response['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
    response['Access-Control-Allow-Headers'] = 'Content-Type'
    return response


@csrf_exempt
@require_http_methods(['POST', 'OPTIONS'])
def nysaves_import_submit(request):
    """Token-authenticated holdings import for the bookmarklet (cross-origin POST).

    Body (text/plain JSON, to avoid a CORS preflight):
        {token, account_number, account_name, positions: [{portfolio_name, units}]}
    Returns {ok, matched, unmatched, errors, warnings, replaced, replaced_note,
    upload_id} with CORS headers; replaced counts earlier same-day imports of
    the account that this one replaced.
    """
    if request.method == 'OPTIONS':
        return _cors(HttpResponse(status=204))

    # Cap the body before parsing — a token-holder could otherwise post a huge
    # positions array. 64 KB is far more than any real NYSaves account.
    if len(request.body) > 64 * 1024:
        return _cors(JsonResponse({'ok': False, 'error': 'Payload too large.'}, status=413))

    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        return _cors(JsonResponse({'ok': False, 'error': 'Invalid JSON body.'}, status=400))
    if not isinstance(payload, dict):
        return _cors(JsonResponse({'ok': False, 'error': 'Invalid JSON body.'}, status=400))

    token = (payload.get('token') or '').strip()
    # Exclude disabled accounts, matching the login / OIDC paths.
    user = User.objects.filter(import_token=token, disabled=False).first() if token else None
    if user is None:
        return _cors(JsonResponse({'ok': False, 'error': 'Invalid or missing import token.'}, status=401))

    account_number = (payload.get('account_number') or '').strip()
    account_name = (payload.get('account_name') or '').strip()
    positions = payload.get('positions') or []
    if not isinstance(positions, list) or not positions:
        return _cors(JsonResponse({'ok': False, 'error': 'No positions provided.'}, status=400))
    if not all(isinstance(p, dict) for p in positions):
        return _cors(JsonResponse({'ok': False, 'error': 'Each position must be an object.'}, status=400))

    # _parse_money (in ingest) strips $ and commas, so raw values pass through fine.
    rows = [{
        'Account Number': account_number,
        'Account Name': account_name,
        'Portfolio Name': (p.get('portfolio_name') or '').strip(),
        'Units': str(p.get('units') or '').strip(),
        'Unit Price': str(p.get('unit_price') or '').strip(),
        'Current Value': str(p.get('current_value') or '').strip(),
    } for p in positions]

    filename = f"NYSaves bookmarklet — acct {account_number or 'unknown'}"
    try:
        result = ingest_nysaves_rows(rows, user, filename, file_datetime='Bookmarklet import')
    except ValueError as exc:
        return _cors(JsonResponse({'ok': False, 'error': str(exc)}, status=422))

    return _cors(JsonResponse({
        'ok': True,
        'matched': result['matched'],
        'unmatched': result['unmatched'],
        'errors': result['errors'],
        'warnings': result.get('warnings', []),
        'replaced': result['replaced'],
        'replaced_note': replaced_note(result['replaced']),
        'upload_id': str(result['upload'].id),
    }))
