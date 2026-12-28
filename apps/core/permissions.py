"""
Centralized Role-Based Access Control (RBAC) & Authority Checks.
Admin and SubAdmin have administrative control as per user specifications.
"""
import calendar
from datetime import date


def get_months_ago(ref_date=None, months: int = 4) -> date:
    """
    Returns the exact date `months` calendar months prior to ref_date (defaults to today).
    """
    if ref_date is None:
        ref_date = date.today()
    y = ref_date.year
    m = ref_date.month - months
    while m <= 0:
        m += 12
        y -= 1
    d = min(ref_date.day, calendar.monthrange(y, m)[1])
    return date(y, m, d)


def get_four_months_ago(ref_date=None) -> date:
    """
    Returns the exact date 4 calendar months prior to ref_date (defaults to today).
    Used to enforce the 4-month historical search and print boundary for SubAdmin and non-Admin roles.
    """
    return get_months_ago(ref_date=ref_date, months=4)

def is_admin_or_subadmin(user) -> bool:
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    profile = getattr(user, 'profile', None)
    if profile and profile.role and profile.role.is_active:
        r_name = profile.role.role_name.strip().lower()
        if r_name in ('admin', 'subadmin'):
            return True
        if profile.role.cap_manage_users and profile.role.cap_manage_mappings:
            return True
    if user.is_staff:
        return True
    return False


def can_edit_locked_identity(user) -> bool:
    """Once registered, MR No and Patient Name can only be edited by Admin/SubAdmin."""
    if is_admin_or_subadmin(user):
        return True
    profile = getattr(user, 'profile', None)
    if profile and profile.role and profile.role.is_active:
        return bool(profile.role.cap_edit_locked_identity)
    return False


def can_manage_mappings(user) -> bool:
    """Can map Machines with Shifts, Techniques, Special Techniques, and Sites."""
    if is_admin_or_subadmin(user):
        return True
    profile = getattr(user, 'profile', None)
    if profile and profile.role and profile.role.is_active:
        return bool(profile.role.cap_manage_mappings)
    return False


def can_manage_users(user) -> bool:
    """Only Admin (not SubAdmin) can create, edit, deactivate, or delete user profiles."""
    return is_admin_only(user)


def can_approve_users(user) -> bool:
    """Admin and SubAdmin can review and approve pending user registrations after confirming."""
    return is_admin_or_subadmin(user)


def can_manage_roles(user) -> bool:
    """Only Admin (not SubAdmin) can manage roles."""
    return is_admin_only(user)


def is_admin_only(user) -> bool:
    """Strictly checks for Administrator role (excluding SubAdmin)."""
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    profile = getattr(user, 'profile', None)
    if profile and profile.role and profile.role.is_active:
        r_name = profile.role.role_name.strip().lower()
        if r_name == 'admin':
            return True
    return False


def can_manage_validation_rules(user) -> bool:
    """Only Admin (not SubAdmin) can configure character length and format validation rules."""
    return is_admin_only(user)


def can_manage_lookups(user) -> bool:
    """Only Admin (not SubAdmin) can add, edit, or inactivate dropdown reference options."""
    return is_admin_only(user)


def is_frontdesk_or_nursing(user) -> bool:
    """Checks if the user belongs to Front Desk or Nursing roles."""
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return False
    profile = getattr(user, 'profile', None)
    if profile and profile.role and profile.role.is_active:
        r_name = profile.role.role_name.strip().lower()
        if any(keyword in r_name for keyword in ('front desk', 'front office', 'nursing', 'nurse')):
            return True
    return False


def is_frontdesk_nursing_or_physics(user) -> bool:
    """Checks if the user belongs to Front Desk, Nursing, or Physics roles."""
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return False
    profile = getattr(user, 'profile', None)
    if profile and profile.role and profile.role.is_active:
        r_name = profile.role.role_name.strip().lower()
        if any(keyword in r_name for keyword in ('front desk', 'front office', 'nursing', 'nurse', 'physics')):
            return True
    return False


def can_view_pending_patients(user) -> bool:
    """Controls whether user can view the pending/unscheduled patients queue on dashboard."""
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    profile = getattr(user, 'profile', None)
    if profile and profile.role and profile.role.is_active:
        if is_frontdesk_or_nursing(user) and not getattr(profile.role, 'cap_view_pending_queue', False):
            return False
        if hasattr(profile.role, 'cap_view_pending_queue'):
            return bool(profile.role.cap_view_pending_queue)
        return bool(profile.role.cap_view_patients)
    return True


def can_register_patient(user) -> bool:
    if is_admin_or_subadmin(user):
        return True
    profile = getattr(user, 'profile', None)
    if profile and profile.role and profile.role.is_active:
        return bool(profile.role.cap_register_patient)
    return True  # default clinical user


def is_consultant_or_admin(user) -> bool:
    """True if user is Administrator, SubAdmin, or Consultant (who can authorize >4 brachytherapy appointments)."""
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    profile = getattr(user, 'profile', None)
    if not profile or not profile.role or not profile.role.is_active:
        return False
    role_name = (profile.role.role_name or '').lower()
    return profile.role.role_id in [1, 2, 3] or 'admin' in role_name or 'consultant' in role_name or 'faculty' in role_name


def is_consultant_user(user) -> bool:
    """True strictly when authenticated user has Consultant/Faculty role (excluding Admin/SubAdmin)."""
    if not user or not user.is_authenticated or is_admin_or_subadmin(user):
        return False
    profile = getattr(user, 'profile', None)
    if not profile or not profile.role or not profile.role.is_active:
        return False
    role_name = (profile.role.role_name or '').lower()
    return profile.role.role_id == 3 or 'consultant' in role_name or 'faculty' in role_name


def _normalize_person_tokens(raw: str) -> list:
    import re
    if not raw:
        return []
    cleaned = re.sub(r'[.,_/()-]+', ' ', raw.lower()).strip()
    prefixes = {'dr', 'mr', 'mrs', 'miss', 'ms', 'prof'}
    return [t for t in cleaned.split() if t and t not in prefixes]


def resolve_user_consultant(user):
    """
    Resolves a Django User to their linked Consultant record:
    1. Explicit UserProfile.consultant_record override if set.
    2. Exact or best token match against Consultant table.
    """
    if not user or not user.is_authenticated:
        return None
    from .models import Consultant

    profile = getattr(user, 'profile', None)
    if profile and getattr(profile, 'consultant_record_id', None):
        return profile.consultant_record

    raw_candidates = [
        (user.get_full_name() or '').strip(),
        (user.first_name or '').strip(),
        (user.username or '').strip(),
    ]
    user_token_sets = []
    for raw in raw_candidates:
        toks = _normalize_person_tokens(raw)
        if toks:
            user_token_sets.append((' '.join(toks), toks))
    if not user_token_sets:
        return None

    consultants = list(Consultant.objects.all())
    for norm_u, _ in user_token_sets:
        for c in consultants:
            norm_c = ' '.join(_normalize_person_tokens(c.name))
            if norm_c and norm_c == norm_u:
                return c

    best_score = None
    best_consultant = None
    for _, u_toks in user_token_sets:
        for c in consultants:
            c_toks = _normalize_person_tokens(c.name)
            if not c_toks:
                continue
            shared = [t for t in c_toks if t in u_toks]
            if not shared:
                continue
            all_c_in_u = all(t in u_toks for t in c_toks)
            all_u_in_c = all(t in c_toks for t in u_toks)
            if not (all_c_in_u or all_u_in_c):
                continue
            score = (len(shared), 1 if all_c_in_u else 0, -abs(len(u_toks) - len(c_toks)))
            if best_score is None or score > best_score:
                best_score = score
                best_consultant = c
    return best_consultant


def can_edit_consultant_course(user, sched) -> bool:
    """
    True if user is:
    - Admin, OR
    - Consultant owning the patient's primary_consultant or with Accepted membership in active patient.consultant_group, OR
    - Resident strictly with Accepted membership in active patient.consultant_group.
    """
    if not user or not user.is_authenticated or not sched:
        return False
    if is_admin_only(user):
        return True

    patient = sched.patient
    if is_consultant_user(user):
        consultant_rec = resolve_user_consultant(user)
        if consultant_rec and patient.primary_consultant_id == consultant_rec.id:
            return True
        if patient.consultant_group_id and patient.consultant_group and patient.consultant_group.is_active:
            from .models import ConsultantGroupMembership
            return ConsultantGroupMembership.objects.filter(
                group_id=patient.consultant_group_id,
                user=user,
                status=ConsultantGroupMembership.STATUS_ACCEPTED,
            ).exists()
        return False

    if is_resident_user(user):
        if patient.consultant_group_id and patient.consultant_group and patient.consultant_group.is_active:
            from .models import ConsultantGroupMembership
            return ConsultantGroupMembership.objects.filter(
                group_id=patient.consultant_group_id,
                user=user,
                status=ConsultantGroupMembership.STATUS_ACCEPTED,
            ).exists()
    return False


def is_resident(user) -> bool:
    """True if user is a Junior / Senior Resident (restricted to max 4 brachytherapy appointments unless authorized)."""
    if not user or not user.is_authenticated:
        return False
    profile = getattr(user, 'profile', None)
    if not profile or not profile.role or not profile.role.is_active:
        return False
    role_name = (profile.role.role_name or '').lower()
    return profile.role.role_id == 4 or 'resident' in role_name


def is_resident_user(user) -> bool:
    """True strictly when authenticated user has Resident role (excluding Admin/SubAdmin/Consultant)."""
    if not user or not user.is_authenticated or is_admin_or_subadmin(user) or is_consultant_user(user):
        return False
    return is_resident(user)


def can_schedule_patient(user) -> bool:
    """Front desk, Nursing, and Physics staff cannot schedule patients unless role capability is enabled."""
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    profile = getattr(user, 'profile', None)
    if profile and profile.role and profile.role.is_active:
        if is_frontdesk_nursing_or_physics(user) and not profile.role.cap_schedule_patient:
            return False
        return bool(profile.role.cap_schedule_patient)
    if is_frontdesk_nursing_or_physics(user):
        return False
    if is_admin_or_subadmin(user):
        return True
    return True


def can_edit_patient(user) -> bool:
    """Front desk, Nursing, and Physics staff can view patient details but cannot edit unless permitted."""
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    profile = getattr(user, 'profile', None)
    if profile and profile.role and profile.role.is_active:
        if is_frontdesk_nursing_or_physics(user) and not getattr(profile.role, 'cap_edit_patient', False):
            return False
        if hasattr(profile.role, 'cap_edit_patient'):
            return bool(profile.role.cap_edit_patient)
        return bool(profile.role.cap_register_patient or profile.role.cap_edit_locked_identity)
    if is_frontdesk_nursing_or_physics(user):
        return False
    if is_admin_or_subadmin(user):
        return True
    return True


def can_print_schedules(user) -> bool:
    """Admin, SubAdmin, Chief RTT, Doctors, Residents, Front Desk, Nursing, and Physics can take printouts."""
    if not user or not user.is_authenticated:
        return False
    if is_admin_or_subadmin(user) or is_chief_rtt(user):
        return True
    if is_frontdesk_nursing_or_physics(user):
        return True
    if is_rtt(user):
        profile = getattr(user, 'profile', None)
        if profile and profile.role and profile.role.is_active:
            return bool(profile.role.cap_view_reports or profile.role.cap_approve_machine_stats)
        return False
    profile = getattr(user, 'profile', None)
    if profile and profile.role and profile.role.is_active:
        return bool(profile.role.cap_view_reports or profile.role.cap_view_patients)
    return True


def is_chief_rtt(user) -> bool:
    """Checks if user has Chief RTT role or approve_machine_stats capability."""
    if not user or not user.is_authenticated:
        return False
    profile = getattr(user, 'profile', None)
    if profile and profile.role and profile.role.is_active:
        r_name = (profile.role.role_name or '').strip().lower()
        if 'chief rtt' in r_name or 'chief technician' in r_name:
            return True
        if getattr(profile.role, 'cap_approve_machine_stats', False) and not is_admin_or_subadmin(user):
            return True
    return False


def is_rtt(user) -> bool:
    """Checks if user has RT Technician (RTT) role (non-Chief)."""
    if not user or not user.is_authenticated:
        return False
    if is_chief_rtt(user):
        return False
    profile = getattr(user, 'profile', None)
    if profile and profile.role and profile.role.is_active:
        r_name = (profile.role.role_name or '').strip().lower()
        if 'rtt' in r_name or 'technician' in r_name:
            return True
        if getattr(profile.role, 'cap_enter_machine_stats', False) and not is_admin_or_subadmin(user):
            return True
    return False


def is_rtt_or_chief_rtt(user) -> bool:
    """True for RT Technician (RTT) or Chief RTT roles."""
    return is_rtt(user) or is_chief_rtt(user)


def can_enter_machine_stats(user) -> bool:
    """Admin, Chief RTT, and RT Technician (RTT) can enter daily machine treatment stats."""
    if not user or not user.is_authenticated:
        return False
    if is_admin_only(user) or is_rtt_or_chief_rtt(user):
        return True
    profile = getattr(user, 'profile', None)
    if profile and profile.role and profile.role.is_active:
        return bool(getattr(profile.role, 'cap_enter_machine_stats', False))
    return False


def can_approve_machine_stats(user) -> bool:
    """Only Admin and Chief RTT can approve machine stats (including bulk approval) and print reports."""
    if not user or not user.is_authenticated:
        return False
    if is_admin_only(user) or is_chief_rtt(user):
        return True
    profile = getattr(user, 'profile', None)
    if profile and profile.role and profile.role.is_active:
        return bool(getattr(profile.role, 'cap_approve_machine_stats', False))
    return False


def can_view_machine_stats_summary(user) -> bool:
    """Consultants, Admin, SubAdmin, Residents, and Chief RTT can view the Machine Stats spreadsheet."""
    if not user or not user.is_authenticated:
        return False
    if is_consultant_or_admin(user) or is_chief_rtt(user) or is_resident(user):
        return True
    profile = getattr(user, 'profile', None)
    if profile and profile.role and profile.role.is_active:
        return bool(getattr(profile.role, 'cap_approve_machine_stats', False))
    return False


def can_delete_patient(user) -> bool:
    """Only Admin (not SubAdmin) has the right to delete patient records."""
    return is_admin_only(user)


def can_remove_from_schedule(user) -> bool:
    """Only Admin (not SubAdmin) has the right to remove a patient from the schedule list."""
    return is_admin_only(user)


def can_manual_schedule(user) -> bool:
    """Manual treatment scheduling in Excel grid format is available to Admin and SubAdmin or roles with cap_manual_schedule."""
    if not user or not user.is_authenticated:
        return False
    if is_admin_or_subadmin(user):
        return True
    profile = getattr(user, 'profile', None)
    if profile and profile.role and profile.role.is_active:
        return bool(getattr(profile.role, 'cap_manual_schedule', False))
    return False


def can_export_data(user) -> bool:
    if is_admin_or_subadmin(user):
        return True
    profile = getattr(user, 'profile', None)
    if profile and profile.role and profile.role.is_active:
        return bool(profile.role.cap_export_data)
    return True
