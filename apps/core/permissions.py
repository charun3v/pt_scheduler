"""
Centralized Role-Based Access Control (RBAC) & Authority Checks.
Admin and SubAdmin have administrative control as per user specifications.
"""
import calendar
from datetime import date


def get_four_months_ago(ref_date=None) -> date:
    """
    Returns the exact date 4 calendar months prior to ref_date (defaults to today).
    Used to enforce the 4-month historical search and print boundary for SubAdmin and non-Admin roles.
    """
    if ref_date is None:
        ref_date = date.today()
    y = ref_date.year
    m = ref_date.month - 4
    while m <= 0:
        m += 12
        y -= 1
    d = min(ref_date.day, calendar.monthrange(y, m)[1])
    return date(y, m, d)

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


def is_resident(user) -> bool:
    """True if user is a Junior / Senior Resident (restricted to max 4 brachytherapy appointments unless authorized)."""
    if not user or not user.is_authenticated:
        return False
    profile = getattr(user, 'profile', None)
    if not profile or not profile.role or not profile.role.is_active:
        return False
    role_name = (profile.role.role_name or '').lower()
    return profile.role.role_id == 4 or 'resident' in role_name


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
