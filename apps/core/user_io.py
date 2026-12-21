import csv
import os
from datetime import datetime

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect
from django.utils import timezone

from apps.core.io_utils import (
    build_two_sheet_excel,
    get_row_val,
    map_header_indices,
    parse_bool_cell,
    read_tabular_upload,
)
from apps.core.models import AuditLog, PREFIX_CHOICES, Role, UserProfile
from apps.core.permissions import is_admin_only


USERS_EXPORT_HEADERS = [
    'Username', 'Prefix', 'First_Name', 'Last_Name', 'Email',
    'Role', 'Is_Approved', 'Is_Active', 'Is_Hidden_From_Dashboard', 'Password'
]

DEFAULT_IMPORT_PASSWORD = 'ChangeMe@123'


def process_users_import(file_obj, filename, current_user):
    """
    Parses and imports User + UserProfile records from Excel (.xlsx) or CSV (.csv).

    De-duplication & Safety:
      - Users are de-duplicated case-insensitively by Username.
      - Existing users preserve their current password unless a non-blank Password is provided.
      - An administrator importing data cannot accidentally deactivate their own active account.
      - Roles are matched by Role Name (case-insensitive) or Role ID.
    """
    empty_stats = {
        'total_rows': 0,
        'users_created': 0,
        'users_updated': 0,
        'users_skipped': 0,
    }

    raw_headers, data_rows, err = read_tabular_upload(
        file_obj, filename, preferred_sheets=['Users Data', 'Users']
    )
    if err:
        return empty_stats, [{'row': 1, 'username': '-', 'error': err}]

    header_aliases = {
        'username': ['username', 'user_name', 'login', 'user_id', 'userid'],
        'prefix': ['prefix', 'salutation', 'title'],
        'first_name': ['first_name', 'firstname', 'full_name', 'fullname', 'name'],
        'last_name': ['last_name', 'lastname', 'surname'],
        'email': ['email', 'email_address', 'e_mail', 'mail'],
        'role': ['role', 'role_name', 'user_role', 'role_id', 'designation_role'],
        'is_approved': ['is_approved', 'approved', 'approval_status'],
        'is_active': ['is_active', 'active', 'account_active', 'status'],
        'is_hidden': ['is_hidden_from_dashboard', 'is_hidden', 'hidden_from_dashboard', 'hidden'],
        'password': ['password', 'pwd', 'pass', 'temp_password'],
    }

    col_index_map = map_header_indices(raw_headers, header_aliases)
    if 'username' not in col_index_map:
        return empty_stats, [{
            'row': 1,
            'username': '-',
            'error': "Required column 'Username' not found in file headers. Please use the Users import template."
        }]

    valid_prefixes = {choice[0].lower(): choice[0] for choice in PREFIX_CHOICES}
    roles_by_name = {r.role_name.strip().lower(): r for r in Role.objects.all()}
    roles_by_id = {str(r.role_id): r for r in Role.objects.all()}

    def resolve_role(val):
        if val is None:
            return None
        s = str(val).strip()
        if not s:
            return None
        if s.endswith('.0'):
            s = s[:-2]
        s_low = s.lower()
        if s_low in roles_by_name:
            return roles_by_name[s_low]
        if s in roles_by_id:
            return roles_by_id[s]
        paren_matches = [r for rn, r in roles_by_name.items() if f"({s_low})" in rn]
        if len(paren_matches) == 1:
            return paren_matches[0]
        prefix_matches = [r for rn, r in roles_by_name.items() if rn.startswith(s_low)]
        if len(prefix_matches) == 1:
            return prefix_matches[0]
        raise ValueError(f"Unknown Role '{s}'. Available roles: {', '.join(r.role_name for r in roles_by_name.values())}")

    def resolve_prefix(val, default='Dr.'):
        if not val:
            return default
        s = str(val).strip().lower()
        if s in valid_prefixes:
            return valid_prefixes[s]
        if s == 'dr':
            return 'Dr.'
        if s == 'mr.':
            return 'Mr'
        if s == 'mrs.':
            return 'Mrs'
        if s == 'miss.':
            return 'Miss'
        return default

    stats = dict(empty_stats)
    stats['total_rows'] = len(data_rows)
    errors = []

    raw_usernames = set()
    for _, rv in data_rows:
        uv = get_row_val(rv, col_index_map, 'username')
        if uv is not None:
            raw_usernames.add(str(uv).strip().lower())

    existing_users_map = {
        u.username.lower(): u
        for u in User.objects.filter(username__in=raw_usernames).select_related('profile', 'profile__role')
    }
    # Fallback case-insensitive map for non-lowercased usernames in SQLite
    for u in User.objects.all().select_related('profile', 'profile__role'):
        if u.username.lower() in raw_usernames:
            existing_users_map.setdefault(u.username.lower(), u)

    now = timezone.now()

    with transaction.atomic():
        for r_num, row_vals in data_rows:
            uname_raw = get_row_val(row_vals, col_index_map, 'username')
            uname = str(uname_raw).strip().lower() if uname_raw else ''
            if not uname:
                errors.append({'row': r_num, 'username': '-', 'error': 'Missing Username.'})
                continue

            try:
                prefix_raw = get_row_val(row_vals, col_index_map, 'prefix')
                fname_raw = get_row_val(row_vals, col_index_map, 'first_name')
                lname_raw = get_row_val(row_vals, col_index_map, 'last_name')
                email_raw = get_row_val(row_vals, col_index_map, 'email')
                role_raw = get_row_val(row_vals, col_index_map, 'role')
                approved_raw = get_row_val(row_vals, col_index_map, 'is_approved')
                active_raw = get_row_val(row_vals, col_index_map, 'is_active')
                hidden_raw = get_row_val(row_vals, col_index_map, 'is_hidden')
                pwd_raw = get_row_val(row_vals, col_index_map, 'password')

                fname = str(fname_raw).strip() if fname_raw is not None else ''
                lname = str(lname_raw).strip() if lname_raw is not None else ''
                email = str(email_raw).strip() if email_raw is not None else ''
                pwd = str(pwd_raw).strip() if pwd_raw is not None else ''

                role_obj = resolve_role(role_raw) if role_raw is not None else None
                is_approved_val = parse_bool_cell(approved_raw, default=None)
                is_active_val = parse_bool_cell(active_raw, default=None)
                is_hidden_val = parse_bool_cell(hidden_raw, default=None)

                created_now = False
                updated_now = False

                with transaction.atomic():
                    target_user = existing_users_map.get(uname)
                    if target_user is None:
                        prefix_val = resolve_prefix(prefix_raw, default='Dr.')
                        is_staff = bool(role_obj and role_obj.role_name.lower() in ('admin', 'subadmin'))
                        final_active = True if is_active_val is None else is_active_val
                        final_approved = True if is_approved_val is None else is_approved_val
                        final_hidden = False if is_hidden_val is None else is_hidden_val

                        target_user = User.objects.create_user(
                            username=uname,
                            first_name=fname,
                            last_name=lname,
                            email=email,
                            password=pwd or DEFAULT_IMPORT_PASSWORD,
                            is_staff=is_staff,
                            is_active=final_active,
                        )
                        profile = UserProfile.objects.create(
                            user=target_user,
                            prefix=prefix_val,
                            role=role_obj,
                            user_level=role_obj.role_name.upper() if role_obj else 'USER',
                            is_approved=final_approved,
                            approved_by=current_user if (final_approved and current_user and current_user.is_authenticated) else None,
                            approved_at=now if final_approved else None,
                            is_hidden_from_dashboard=final_hidden,
                            hidden_by=current_user if (final_hidden and current_user and current_user.is_authenticated) else None,
                            hidden_at=now if final_hidden else None,
                        )
                        created_now = True
                    else:
                        u_changed = False
                        p_changed = False
                        profile, p_created = UserProfile.objects.get_or_create(user=target_user)
                        if p_created:
                            p_changed = True

                        if fname and target_user.first_name != fname:
                            target_user.first_name = fname
                            u_changed = True
                        if lname and target_user.last_name != lname:
                            target_user.last_name = lname
                            u_changed = True
                        if email and target_user.email != email:
                            target_user.email = email
                            u_changed = True
                        if pwd:
                            target_user.set_password(pwd)
                            u_changed = True

                        if is_active_val is not None and target_user.id != getattr(current_user, 'id', None):
                            if target_user.is_active != is_active_val:
                                target_user.is_active = is_active_val
                                u_changed = True

                        if role_obj is not None:
                            if profile.role_id != role_obj.role_id:
                                profile.role = role_obj
                                profile.user_level = role_obj.role_name.upper()
                                p_changed = True
                            desired_staff = role_obj.role_name.lower() in ('admin', 'subadmin')
                            if target_user.is_staff != desired_staff:
                                target_user.is_staff = desired_staff
                                u_changed = True

                        if prefix_raw is not None:
                            prefix_val = resolve_prefix(prefix_raw, default=profile.prefix or 'Dr.')
                            if profile.prefix != prefix_val:
                                profile.prefix = prefix_val
                                p_changed = True

                        if is_approved_val is not None and profile.is_approved != is_approved_val:
                            profile.is_approved = is_approved_val
                            if is_approved_val:
                                profile.approved_by = current_user if current_user and current_user.is_authenticated else None
                                profile.approved_at = now
                            p_changed = True

                        if is_hidden_val is not None and profile.is_hidden_from_dashboard != is_hidden_val:
                            profile.is_hidden_from_dashboard = is_hidden_val
                            if is_hidden_val:
                                profile.hidden_by = current_user if current_user and current_user.is_authenticated else None
                                profile.hidden_at = now
                            else:
                                profile.hidden_by = None
                                profile.hidden_at = None
                            p_changed = True

                        if u_changed:
                            target_user.save()
                        if p_changed:
                            profile.save()
                        updated_now = u_changed or p_changed

                if created_now:
                    existing_users_map[uname] = target_user
                    stats['users_created'] += 1
                elif updated_now:
                    stats['users_updated'] += 1
                else:
                    stats['users_skipped'] += 1

            except Exception as exc:
                errors.append({'row': r_num, 'username': uname, 'error': str(exc)})

    return stats, errors


@login_required
def users_import_view(request):
    """Bulk User Accounts Import View (Admin Only)."""
    is_ajax = (
        request.headers.get('x-requested-with') == 'XMLHttpRequest'
        or request.content_type == 'application/json'
        or request.POST.get('is_ajax') == '1'
    )

    if not is_admin_only(request.user):
        err_msg = "Access restricted. Only Administrators can import user accounts."
        if is_ajax:
            return JsonResponse({'success': False, 'error': err_msg}, status=403)
        messages.error(request, err_msg)
        return redirect('dashboard')

    if request.method != 'POST':
        return redirect('user_list')

    uploaded_file = request.FILES.get('import_file')
    if not uploaded_file:
        err_msg = "Please select a valid Excel (.xlsx) or CSV (.csv) file to import."
        if is_ajax:
            return JsonResponse({'success': False, 'error': err_msg}, status=400)
        messages.error(request, err_msg)
        return redirect('user_list')

    filename = uploaded_file.name
    ext = os.path.splitext(filename)[1].lower()
    if ext not in ('.xlsx', '.xls', '.csv'):
        err_msg = f"Unsupported file format '{ext}'. Please upload an Excel (.xlsx) or CSV (.csv) file."
        if is_ajax:
            return JsonResponse({'success': False, 'error': err_msg}, status=400)
        messages.error(request, err_msg)
        return redirect('user_list')

    try:
        stats, errors = process_users_import(uploaded_file, filename, request.user)

        AuditLog.objects.create(
            user=request.user,
            action="USERS_DATA_IMPORT",
            mr_no="BULK_IMPORT",
            details=(
                f"Imported users file '{filename}': "
                f"{stats['users_created']} created, {stats['users_updated']} updated, "
                f"{stats['users_skipped']} unchanged, {len(errors)} errors."
            ),
            ip_address=request.META.get('REMOTE_ADDR'),
        )

        msg = (
            f"Users import completed! Processed {stats['total_rows']} rows: "
            f"{stats['users_created']} created, {stats['users_updated']} updated, "
            f"{stats['users_skipped']} unchanged."
        )
        if errors:
            msg += f" Encountered {len(errors)} row warning(s)."

        if is_ajax:
            return JsonResponse({'success': True, 'message': msg, 'stats': stats, 'errors': errors})
        messages.success(request, msg)
    except Exception as exc:
        err_msg = f"Users import failed: {str(exc)}"
        if is_ajax:
            return JsonResponse({'success': False, 'error': err_msg}, status=500)
        messages.error(request, err_msg)

    return redirect('user_list')


def generate_users_export_excel(users_qs, filter_summary="All Users"):
    """Generates a 2-sheet Excel (.xlsx) workbook: 'Users Data' + 'Data Dictionary'."""
    roles_list = ", ".join(Role.objects.filter(is_active=True).order_by('display_order').values_list('role_name', flat=True)) or "Admin, SubAdmin, Consultant, Resident, Front Desk, Physics, Nursing, RT Technician, Chief RTT"
    prefixes_list = ", ".join(choice[0] for choice in PREFIX_CHOICES)

    dict_rows = [
        ["Username", "String (150)", "Required", "Unique login username (stored lowercase); used for de-duplication.", "dr_sharma", "Lowercase alphanumeric / underscore"],
        ["Prefix", "String (20)", "Optional", "Salutation / academic prefix displayed before user's name.", "Dr.", prefixes_list],
        ["First_Name", "String (150)", "Optional", "User's full name / first name shown in lists and sheets.", "Naveen T", "Free text"],
        ["Last_Name", "String (150)", "Optional", "Optional surname / last name.", "Kumar", "Free text"],
        ["Email", "Email (254)", "Optional", "Departmental or institutional email address.", "naveen@hospital.org", "Valid email format"],
        ["Role", "String (50)", "Optional", "Assigned RBAC role controlling permissions.", "Consultant", roles_list],
        ["Is_Approved", "Boolean", "Optional", "Whether the user account has Admin approval.", "Yes", "Yes / No (or True / False)"],
        ["Is_Active", "Boolean", "Optional", "Whether the account can currently log in.", "Yes", "Yes / No (or True / False)"],
        ["Is_Hidden_From_Dashboard", "Boolean", "Optional", "Whether a pending user is hidden from the Admin dashboard queue.", "No", "Yes / No (or True / False)"],
        ["Password", "String", "Optional", "Blank on export for security. On import: sets initial password (default ChangeMe@123 if blank for new users) or resets existing password when filled.", "", "Leave blank on re-import to keep current password"],
    ]

    export_rows = []
    for u in users_qs:
        prof = getattr(u, 'profile', None)
        export_rows.append([
            u.username,
            prof.prefix if (prof and prof.prefix) else 'Dr.',
            u.first_name or '',
            u.last_name or '',
            u.email or '',
            prof.role.role_name if (prof and prof.role) else '',
            'Yes' if (prof.is_approved if prof else True) else 'No',
            'Yes' if u.is_active else 'No',
            'Yes' if (prof.is_hidden_from_dashboard if prof else False) else 'No',
            '',
        ])

    dict_subtitle = (
        f"Scope: {filter_summary}  |  "
        f"Exported: {timezone.localtime().strftime('%d-%b-%Y %H:%M IST')}  |  "
        f"Total Accounts: {len(export_rows)}  |  Note: Password column is intentionally blank for security."
    )

    col_widths = [20, 10, 24, 18, 28, 18, 14, 12, 24, 18]
    center_cols = {2, 6, 7, 8, 9}

    return build_two_sheet_excel(
        data_sheet_title="Users Data",
        headers=USERS_EXPORT_HEADERS,
        rows=export_rows,
        col_widths=col_widths,
        center_cols=center_cols,
        right_cols=None,
        dict_title="SCHEDULER USER ACCOUNTS — DATA DICTIONARY",
        dict_subtitle=dict_subtitle,
        dict_rows=dict_rows,
    ), export_rows


@login_required
def users_export_view(request):
    """Exports User accounts as Excel (.xlsx with Data Dictionary) or CSV (.csv) (Admin Only)."""
    if not is_admin_only(request.user):
        if request.GET.get('meta') == '1':
            return JsonResponse({'roles': []}, status=403)
        messages.error(request, "Access restricted. Only Administrators can export user accounts.")
        return redirect('dashboard')

    if request.GET.get('meta') == '1':
        roles_data = list(
            Role.objects.filter(is_active=True)
            .order_by('display_order')
            .values('role_id', 'role_name')
        )
        return JsonResponse({'roles': roles_data})

    export_fmt = request.GET.get('format', 'excel').lower()
    role_id = request.GET.get('role_id', '').strip()
    status_filter = request.GET.get('status', 'all').strip().lower()

    users_qs = User.objects.select_related('profile', 'profile__role').order_by('username')
    filter_parts = []

    if role_id:
        users_qs = users_qs.filter(profile__role_id=role_id)
        role_obj = Role.objects.filter(role_id=role_id).first()
        if role_obj:
            filter_parts.append(f"Role: {role_obj.role_name}")

    if status_filter == 'active':
        users_qs = users_qs.filter(is_active=True)
        filter_parts.append("Active Only")
    elif status_filter == 'inactive':
        users_qs = users_qs.filter(is_active=False)
        filter_parts.append("Inactive Only")
    elif status_filter == 'pending':
        users_qs = users_qs.filter(profile__is_approved=False)
        filter_parts.append("Pending Approval")
    elif status_filter == 'approved':
        users_qs = users_qs.filter(profile__is_approved=True)
        filter_parts.append("Approved Only")

    filter_summary = ", ".join(filter_parts) if filter_parts else "All Users"
    date_stamp = datetime.now().strftime('%Y%m%d_%H%M')
    buf, export_rows = generate_users_export_excel(users_qs, filter_summary=filter_summary)

    AuditLog.objects.create(
        user=request.user,
        action="USERS_DATA_EXPORT",
        mr_no="BULK_EXPORT",
        details=f"Admin exported {len(export_rows)} user account(s) in {export_fmt.upper()} format ({filter_summary}).",
        ip_address=request.META.get('REMOTE_ADDR'),
    )

    if export_fmt == 'excel':
        response = HttpResponse(
            buf.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        response['Content-Disposition'] = f'attachment; filename="users_data_export_{date_stamp}.xlsx"'
        return response

    response = HttpResponse(content_type='text/csv; charset=utf-8-sig')
    response['Content-Disposition'] = f'attachment; filename="users_export_{date_stamp}.csv"'
    writer = csv.writer(response)
    writer.writerow(USERS_EXPORT_HEADERS)
    for r in export_rows:
        writer.writerow(r)
    return response


@login_required
def users_import_template_view(request):
    """Downloads a sample CSV template for Users bulk import (Admin Only)."""
    if not is_admin_only(request.user):
        messages.error(request, "Access restricted. Only Administrators can download import templates.")
        return redirect('dashboard')

    response = HttpResponse(content_type='text/csv; charset=utf-8-sig')
    response['Content-Disposition'] = 'attachment; filename="Users_Import_Template.csv"'
    writer = csv.writer(response)
    writer.writerow(USERS_EXPORT_HEADERS)
    writer.writerow([
        'dr_sample_cons', 'Dr.', 'Sample Consultant', '', 'sample.cons@kmio.org',
        'Consultant', 'Yes', 'Yes', 'No', 'ChangeMe@123'
    ])
    writer.writerow([
        'rtt_sample', 'Mr', 'Sample Technician', '', 'sample.rtt@kmio.org',
        'RT Technician (RTT)', 'Yes', 'Yes', 'No', 'ChangeMe@123'
    ])
    return response
