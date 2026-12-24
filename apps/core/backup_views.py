import os
from datetime import datetime, time as dt_time

from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.core.backup_service import build_backup_filename, execute_backup
from apps.core.models import AuditLog, BackupConfig
from apps.core.permissions import is_admin_only


def _serialize_backup_config(cfg):
    """Formats BackupConfig instance for JSON API responses."""
    now = timezone.localtime()
    next_run = cfg.next_run_at
    sched_time = cfg.schedule_time or dt_time(17, 0)
    if isinstance(sched_time, str):
        hh, mm = [int(p) for p in sched_time.split(':')[:2]]
        sched_time = dt_time(hh, mm)
    sched_time_str = sched_time.strftime('%H:%M')
    freq_label = cfg.get_frequency_display()
    if cfg.frequency in ('daily', 'weekly'):
        freq_label = f"{freq_label} at {sched_time_str} hrs"
    return {
        'is_enabled': cfg.is_enabled,
        'frequency': cfg.frequency,
        'frequency_display': freq_label,
        'frequency_choices': [{'value': val, 'label': lbl} for val, lbl in BackupConfig.FREQUENCY_CHOICES],
        'schedule_time': sched_time_str,
        'custom_interval_hours': cfg.custom_interval_hours,
        'folder_1': cfg.folder_1,
        'folder_2': cfg.folder_2,
        'include_teletherapy': cfg.include_teletherapy,
        'include_brachytherapy': cfg.include_brachytherapy,
        'include_users': cfg.include_users,
        'include_database': cfg.include_database,
        'last_run_at': timezone.localtime(cfg.last_run_at).strftime('%d-%b-%Y %H:%M') if cfg.last_run_at else 'Never',
        'last_status': cfg.last_status,
        'last_message': cfg.last_message,
        'next_run_at': timezone.localtime(next_run).strftime('%d-%b-%Y %H:%M') if next_run else 'Paused',
        'filename_example': build_backup_filename('teletherapy', 'xlsx', now),
    }


@login_required
@require_GET
def backup_config_api_view(request):
    """Returns current Automated Backup configuration JSON (Admin Only)."""
    if not is_admin_only(request.user):
        return JsonResponse({'success': False, 'error': 'Access restricted to Administrators.'}, status=403)

    cfg = BackupConfig.get_active()
    return JsonResponse({'success': True, 'config': _serialize_backup_config(cfg)})


@login_required
@require_POST
def backup_config_save_view(request):
    """Saves Admin-configured Backup Frequency and Folder paths (Admin Only)."""
    if not is_admin_only(request.user):
        return JsonResponse({'success': False, 'error': 'Access restricted to Administrators.'}, status=403)

    cfg = BackupConfig.get_active()
    is_enabled = request.POST.get('is_enabled') in ('1', 'true', 'True', 'on', 'yes')
    frequency = request.POST.get('frequency', cfg.frequency).strip()
    valid_freqs = {c[0] for c in BackupConfig.FREQUENCY_CHOICES}
    if frequency not in valid_freqs:
        return JsonResponse({'success': False, 'error': f"Invalid frequency option '{frequency}'."}, status=400)

    try:
        custom_hours = int(request.POST.get('custom_interval_hours', cfg.custom_interval_hours or 24))
    except (ValueError, TypeError):
        custom_hours = 24
    if custom_hours < 1:
        custom_hours = 1

    raw_time = request.POST.get('schedule_time', '').strip()
    if raw_time:
        parsed_time = None
        for fmt in ('%H:%M', '%H%M', '%H:%M:%S'):
            try:
                parsed_time = datetime.strptime(raw_time, fmt).time().replace(second=0, microsecond=0)
                break
            except ValueError:
                continue
        if parsed_time is None:
            return JsonResponse({'success': False, 'error': f"Invalid Export Time '{raw_time}'. Use HH:MM (e.g. 17:00)."}, status=400)
    else:
        parsed_time = cfg.schedule_time or dt_time(17, 0)

    folder_1 = request.POST.get('folder_1', '').strip()
    folder_2 = request.POST.get('folder_2', '').strip()

    include_teletherapy = request.POST.get('include_teletherapy') in ('1', 'true', 'True', 'on', 'yes')
    include_brachytherapy = request.POST.get('include_brachytherapy') in ('1', 'true', 'True', 'on', 'yes')
    include_users = request.POST.get('include_users') in ('1', 'true', 'True', 'on', 'yes')
    include_database = request.POST.get('include_database') in ('1', 'true', 'True', 'on', 'yes')

    if is_enabled and not folder_1:
        return JsonResponse({'success': False, 'error': 'Primary Backup Folder (Folder 1) is required when automated backup is enabled.'}, status=400)

    if not any([include_teletherapy, include_brachytherapy, include_users, include_database]):
        return JsonResponse({'success': False, 'error': 'Select at least one dataset (Teletherapy, Brachytherapy, Users, or Database) to back up.'}, status=400)

    # Validate folders can be created / accessed before saving
    for label, path_val in [('Backup Folder 1', folder_1), ('Backup Folder 2', folder_2)]:
        if path_val:
            try:
                os.makedirs(path_val, exist_ok=True)
                if not os.path.isdir(path_val):
                    return JsonResponse({'success': False, 'error': f"{label} path '{path_val}' is not a valid directory."}, status=400)
            except Exception as exc:
                return JsonResponse({'success': False, 'error': f"Cannot access {label} '{path_val}': {str(exc)}"}, status=400)

    cfg.is_enabled = is_enabled
    cfg.frequency = frequency
    cfg.schedule_time = parsed_time
    cfg.custom_interval_hours = custom_hours
    cfg.folder_1 = folder_1
    cfg.folder_2 = folder_2
    cfg.include_teletherapy = include_teletherapy
    cfg.include_brachytherapy = include_brachytherapy
    cfg.include_users = include_users
    cfg.include_database = include_database
    cfg.updated_by = request.user
    cfg.save()

    freq_desc = cfg.get_frequency_display()
    if cfg.frequency in ('daily', 'weekly'):
        freq_desc = f"{freq_desc} at {parsed_time.strftime('%H:%M')} hrs"

    AuditLog.objects.create(
        user=request.user,
        action="BACKUP_CONFIG_UPDATED",
        mr_no="SYSTEM_BACKUP",
        details=(
            f"Admin updated Backup Config: Enabled={is_enabled}, Frequency={freq_desc}, "
            f"Folder1='{folder_1}', Folder2='{folder_2}'."
        ),
        ip_address=request.META.get('REMOTE_ADDR'),
    )

    return JsonResponse({
        'success': True,
        'message': f"Backup settings saved ({freq_desc}, {'Enabled' if is_enabled else 'Paused'}).",
        'config': _serialize_backup_config(cfg),
    })


@login_required
@require_POST
def backup_run_now_view(request):
    """Triggers an immediate manual backup into Folder 1 and Folder 2 (Admin Only)."""
    if not is_admin_only(request.user):
        return JsonResponse({'success': False, 'error': 'Access restricted to Administrators.'}, status=403)

    cfg = BackupConfig.get_active()
    result = execute_backup(cfg=cfg, triggered_by=request.user, is_auto=False)
    cfg.refresh_from_db()
    return JsonResponse({
        'success': result['success'],
        'status': result['status'],
        'files_written': result['files_written'],
        'errors': result['errors'],
        'message': result['message'],
        'config': _serialize_backup_config(cfg),
    }, status=200 if result['success'] else 400)
