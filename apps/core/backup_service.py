import os
import sqlite3
import sys
import tempfile
import threading
import time

from django.conf import settings
from django.contrib.auth.models import User
from django.db import close_old_connections
from django.utils import timezone


_BACKUP_LOCK = threading.Lock()
_SCHEDULER_STARTED = False
_SCHEDULER_LOCK = threading.Lock()


def build_backup_filename(data_type, ext, dt=None):
    """
    Formats backup filename as date, time, data type:
      dd_mm_yyyy_HH_MM_<data_type>.<ext>
    Example: 23_12_2026_21_44_teletherapy.xlsx
    """
    local_dt = timezone.localtime(dt or timezone.now())
    stamp = local_dt.strftime('%d_%m_%Y_%H_%M')
    clean_ext = ext.lstrip('.')
    return f"{stamp}_{data_type}.{clean_ext}"


def _build_sqlite_backup_bytes():
    """Creates a transactionally consistent snapshot of the SQLite DB using sqlite3 backup API."""
    db_cfg = settings.DATABASES.get('default', {})
    engine = db_cfg.get('ENGINE', '')
    db_name = str(db_cfg.get('NAME', ''))
    if 'sqlite3' not in engine or not db_name or db_name == ':memory:' or not os.path.exists(db_name):
        return None

    tmp_fd, tmp_path = tempfile.mkstemp(suffix='.sqlite3')
    os.close(tmp_fd)
    try:
        src_conn = sqlite3.connect(db_name)
        dst_conn = sqlite3.connect(tmp_path)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()
        with open(tmp_path, 'rb') as fh:
            return fh.read()
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def generate_backup_payloads(cfg, timestamp=None):
    """
    Generates filename -> bytes mapping for each enabled dataset in BackupConfig.
    """
    from apps.scheduler.models import TreatmentSchedule
    from apps.scheduler.views import generate_teletherapy_export_excel
    from apps.scheduler.brachy_io import _serialize_brachy_rows, generate_brachytherapy_export_excel
    from apps.core.user_io import generate_users_export_excel

    ts = timestamp or timezone.now()
    payloads = []

    if cfg.include_teletherapy:
        tele_qs = TreatmentSchedule.objects.filter(
            treatment_type='Teletherapy'
        ).select_related(
            'patient', 'patient__primary_consultant', 'machine', 'shift',
            'technique', 'special_technique', 'intent', 'simulated_for'
        ).order_by('date_of_sim', 'patient__mr_no', 'date_of_start')
        buf = generate_teletherapy_export_excel(tele_qs)
        payloads.append((build_backup_filename('teletherapy', 'xlsx', ts), buf.getvalue()))

    if cfg.include_brachytherapy:
        brachy_rows = _serialize_brachy_rows()
        buf = generate_brachytherapy_export_excel(brachy_rows)
        payloads.append((build_backup_filename('brachytherapy', 'xlsx', ts), buf.getvalue()))

    if cfg.include_users:
        users_qs = User.objects.select_related('profile', 'profile__role').order_by('username')
        buf, _ = generate_users_export_excel(users_qs, filter_summary="Automated Full Users Backup")
        payloads.append((build_backup_filename('users', 'xlsx', ts), buf.getvalue()))

    if cfg.include_database:
        db_bytes = _build_sqlite_backup_bytes()
        if db_bytes is not None:
            payloads.append((build_backup_filename('database', 'sqlite3', ts), db_bytes))

    return payloads


def execute_backup(cfg=None, triggered_by=None, is_auto=False, force_now=None):
    """
    Executes a backup run across all configured folders (Folder 1 & Folder 2).
    Updates BackupConfig status/last_run_at and creates an AuditLog record.
    """
    from apps.core.models import AuditLog, BackupConfig

    with _BACKUP_LOCK:
        cfg = cfg or BackupConfig.get_active()
        run_dt = force_now or timezone.now()

        folders = []
        for idx, raw_dir in enumerate([cfg.folder_1, cfg.folder_2], start=1):
            cleaned = (raw_dir or '').strip()
            if cleaned and cleaned not in [f[1] for f in folders]:
                folders.append((f"Folder {idx}", cleaned))

        if not folders:
            err_msg = "No backup destination folder configured. Please specify at least Backup Folder 1."
            cfg.last_status = 'Failed'
            cfg.last_message = err_msg
            cfg.save(update_fields=['last_status', 'last_message', 'updated_at'])
            return {
                'success': False,
                'status': 'Failed',
                'files_written': [],
                'errors': [err_msg],
                'message': err_msg,
            }

        payloads = generate_backup_payloads(cfg, timestamp=run_dt)
        if not payloads:
            err_msg = "No backup datasets selected. Enable at least one dataset to back up."
            cfg.last_status = 'Failed'
            cfg.last_message = err_msg
            cfg.save(update_fields=['last_status', 'last_message', 'updated_at'])
            return {
                'success': False,
                'status': 'Failed',
                'files_written': [],
                'errors': [err_msg],
                'message': err_msg,
            }

        files_written = []
        errors = []
        folder_results = []

        for label, dir_path in folders:
            try:
                os.makedirs(dir_path, exist_ok=True)
                written_here = []
                for fname, raw_bytes in payloads:
                    full_path = os.path.join(dir_path, fname)
                    with open(full_path, 'wb') as out_f:
                        out_f.write(raw_bytes)
                    files_written.append(full_path)
                    written_here.append(fname)
                folder_results.append(f"{label} ({dir_path}): {len(written_here)} file(s)")
            except Exception as exc:
                errors.append(f"{label} ({dir_path}): {str(exc)}")

        if files_written and not errors:
            status = 'Success'
        elif files_written and errors:
            status = 'Partial'
        else:
            status = 'Failed'

        summary_msg = " | ".join(folder_results + [f"ERROR {e}" for e in errors])
        cfg.last_run_at = run_dt
        cfg.last_status = status
        cfg.last_message = summary_msg[:1500]
        cfg.save(update_fields=['last_run_at', 'last_status', 'last_message', 'updated_at'])

        AuditLog.objects.create(
            user=triggered_by if (triggered_by and getattr(triggered_by, 'is_authenticated', False)) else None,
            action="AUTOMATED_BACKUP" if is_auto else "MANUAL_BACKUP",
            mr_no="SYSTEM_BACKUP",
            details=f"{'Scheduled auto-backup' if is_auto else 'Manual backup'} [{status}]: {summary_msg}",
        )

        return {
            'success': status in ('Success', 'Partial'),
            'status': status,
            'files_written': files_written,
            'errors': errors,
            'message': summary_msg,
            'last_run_at': timezone.localtime(run_dt).strftime('%d-%b-%Y %H:%M'),
        }


def _backup_worker_loop():
    """Background daemon loop checking every 30 seconds if an auto-backup is due."""
    # Allow Django initialization to settle briefly before first check
    time.sleep(10)
    while True:
        try:
            close_old_connections()
            from apps.core.models import BackupConfig
            cfg = BackupConfig.objects.first()
            if cfg and cfg.is_enabled and cfg.is_due():
                execute_backup(cfg=cfg, triggered_by=None, is_auto=True)
        except Exception:
            pass
        finally:
            try:
                close_old_connections()
            except Exception:
                pass
        time.sleep(30)


def start_backup_scheduler():
    """
    Starts the in-process automated backup scheduler daemon thread once
    in the active web server process.
    """
    global _SCHEDULER_STARTED
    skip_cmds = {'makemigrations', 'migrate', 'collectstatic', 'shell', 'createsuperuser', 'test', 'run_backup', 'check'}
    argv_str = " ".join(sys.argv).lower()
    if any(cmd in sys.argv for cmd in skip_cmds) or 'test_scheduler_workflows' in argv_str or '-c' in sys.argv:
        return

    # Under runserver with autoreload, avoid starting duplicate thread in the outer reloader process
    if 'runserver' in sys.argv and '--noreload' not in sys.argv and os.environ.get('RUN_MAIN') != 'true':
        return

    with _SCHEDULER_LOCK:
        if _SCHEDULER_STARTED:
            return
        _SCHEDULER_STARTED = True
        t = threading.Thread(target=_backup_worker_loop, name='SchedulerAutoBackupWorker', daemon=True)
        t.start()
