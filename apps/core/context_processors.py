from django.conf import settings
from .models import format_user_display_name
from .permissions import (
    is_admin_or_subadmin,
    is_admin_only,
    can_manage_validation_rules,
    can_edit_locked_identity,
    can_manage_mappings,
    can_manage_users,
    can_approve_users,
    can_manage_roles,
    can_manage_lookups,
    can_delete_patient,
    can_remove_from_schedule,
    can_manual_schedule,
    can_export_data,
    can_schedule_patient,
    can_register_patient,
    can_edit_patient,
    can_print_schedules,
    is_frontdesk_nursing_or_physics,
    is_frontdesk_or_nursing,
    can_view_pending_patients,
    is_rtt,
    is_chief_rtt,
    is_rtt_or_chief_rtt,
    can_enter_machine_stats,
    can_approve_machine_stats,
    can_view_machine_stats_summary,
)

def role_permissions(request):
    if not request.user.is_authenticated:
        return {
            'APP_TITLE': 'Radiotherapy Patient Scheduler',
            'APP_VERSION': 'v2.0 Django',
        }
    
    profile = getattr(request.user, 'profile', None)
    current_role = profile.role if profile else None
    is_admin_sub = is_admin_or_subadmin(request.user)
    pending_em_count = 0
    if is_admin_sub:
        from apps.scheduler.models import TreatmentSchedule
        pending_em_count = TreatmentSchedule.objects.filter(
            is_emergency_slot=False,
            emergency_request_status='Pending',
        ).count()
    
    return {
        'APP_TITLE': 'Radiotherapy Patient Scheduler',
        'APP_VERSION': 'v2.0 Django',
        'INACTIVITY_TIMEOUT_SECONDS': getattr(settings, 'INACTIVITY_TIMEOUT_SECONDS', 300),
        'CURRENT_ROLE': current_role,
        'IS_ADMIN_OR_SUBADMIN': is_admin_sub,
        'PENDING_EMERGENCY_REQUESTS_COUNT': pending_em_count,
        'IS_ADMIN_ONLY': is_admin_only(request.user),
        'CAN_MANAGE_VALIDATION_RULES': can_manage_validation_rules(request.user),
        'CAN_EDIT_LOCKED_IDENTITY': can_edit_locked_identity(request.user),
        'CAN_MANAGE_MAPPINGS': can_manage_mappings(request.user),
        'CAN_MANAGE_USERS': can_manage_users(request.user),
        'CAN_APPROVE_USERS': can_approve_users(request.user),
        'CURRENT_USER_DISPLAY_NAME': format_user_display_name(request.user),
        'CAN_MANAGE_ROLES': can_manage_roles(request.user),
        'CAN_MANAGE_LOOKUPS': can_manage_lookups(request.user),
        'CAN_DELETE_PATIENT': can_delete_patient(request.user),
        'CAN_REMOVE_FROM_SCHEDULE': can_remove_from_schedule(request.user),
        'CAN_MANUAL_SCHEDULE': can_manual_schedule(request.user),
        'CAN_EXPORT_DATA': can_export_data(request.user),
        'CAN_SCHEDULE_PATIENT': can_schedule_patient(request.user),
        'CAN_REGISTER_PATIENT': can_register_patient(request.user),
        'CAN_EDIT_PATIENT': can_edit_patient(request.user),
        'CAN_PRINT_SCHEDULES': can_print_schedules(request.user),
        'CAN_VIEW_PENDING_PATIENTS': can_view_pending_patients(request.user),
        'IS_FRONTDESK_NURSING_PHYSICS': is_frontdesk_nursing_or_physics(request.user),
        'IS_FRONTDESK_OR_NURSING': is_frontdesk_or_nursing(request.user),
        'IS_RTT': is_rtt(request.user),
        'IS_CHIEF_RTT': is_chief_rtt(request.user),
        'IS_RTT_OR_CHIEF_RTT': is_rtt_or_chief_rtt(request.user),
        'CAN_ENTER_MACHINE_STATS': can_enter_machine_stats(request.user),
        'CAN_APPROVE_MACHINE_STATS': can_approve_machine_stats(request.user),
        'CAN_VIEW_MACHINE_STATS_SUMMARY': can_view_machine_stats_summary(request.user),
    }
