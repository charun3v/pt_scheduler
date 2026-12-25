from datetime import date, datetime, timedelta
import io

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from apps.core.models import AuditLog, PrintTemplateConfig, format_user_display_name
from apps.core.permissions import (
    can_approve_machine_stats,
    can_enter_machine_stats,
    can_view_machine_stats_summary,
    is_admin_or_subadmin,
)
from apps.patients.models import Patient
from apps.reports.views import ensure_calibri_registered
from .models import (
    Machine,
    MachineDailyPatientEntry,
    MachineDailyShiftStat,
    MachineDailyStats,
    Shift,
    TreatmentSchedule,
)


def _get_teletherapy_machines():
    qs = Machine.objects.filter(is_active=True, treatment_mode='Teletherapy').order_by('display_order', 'name')
    if not qs.exists():
        qs = Machine.objects.filter(is_active=True).order_by('display_order', 'name')
    return qs


def _get_week_ranges(ref_date=None):
    """Returns Monday..Saturday bounds for previous week, this week, and next week."""
    if ref_date is None:
        ref_date = date.today()
    this_mon = ref_date - timedelta(days=ref_date.weekday())
    this_sat = this_mon + timedelta(days=5)
    prev_mon = this_mon - timedelta(days=7)
    prev_sat = prev_mon + timedelta(days=5)
    next_mon = this_mon + timedelta(days=7)
    next_sat = next_mon + timedelta(days=5)
    return {
        'prev': (prev_mon, prev_sat),
        'this': (this_mon, this_sat),
        'next': (next_mon, next_sat),
    }


@login_required
def rtt_patient_list_view(request):
    """
    RTT & Chief RTT Patient List:
    Shows new Teletherapy patients scheduled for Previous Week (Mon-Sat),
    This Week (Mon-Sat), and Next Week (Mon-Sat), with Machine filter.
    Emergency/Vacant scheduled patients are included in the same list and tagged.
    """
    if not (can_enter_machine_stats(request.user) or is_admin_or_subadmin(request.user)):
        messages.error(request, "Access restricted. RT Technician, Chief RTT, or Administrator access required.")
        return redirect('dashboard')

    week_filter = request.GET.get('week', 'all').strip()
    if week_filter not in ('all', 'prev', 'this', 'next'):
        week_filter = 'all'
    machine_id_raw = request.GET.get('machine_id', '').strip()
    selected_machine_id = int(machine_id_raw) if machine_id_raw.isdigit() else None

    machines = _get_teletherapy_machines()
    weeks = _get_week_ranges()
    win_start = weeks['prev'][0]
    win_end = weeks['next'][1]

    base_qs = TreatmentSchedule.objects.select_related(
        'patient', 'patient__primary_consultant', 'machine', 'shift', 'technique', 'special_technique'
    ).filter(
        treatment_type='Teletherapy'
    ).filter(
        # Regular scheduled new patients
        Q(is_emergency_slot=False, date_of_start__range=[win_start, win_end]) & ~Q(status__in=['Draft', 'Cancelled'])
        |
        # Emergency / Vacant slot scheduled patients
        (
            (Q(is_emergency_slot=True) | Q(status__in=['Emergency', 'Vacant']))
            & (Q(intended_start_date__range=[win_start, win_end]) | Q(date_of_start__range=[win_start, win_end]))
        )
    )

    if selected_machine_id:
        base_qs = base_qs.filter(machine_id=selected_machine_id)

    prev_rows, this_rows, next_rows = [], [], []
    seen_ids = set()

    for s in base_qs:
        if s.id in seen_ids:
            continue
        seen_ids.add(s.id)

        is_emerg = bool(s.is_emergency_slot or s.status in ('Emergency', 'Vacant'))
        eff_date = (s.intended_start_date or s.date_of_start) if is_emerg else s.date_of_start
        if not eff_date:
            continue

        if is_emerg:
            if s.status == 'Vacant' or s.slot_category == 'Vacant':
                tag_label = 'Vacant Slot'
            else:
                tag_label = 'Emergency'
        else:
            tag_label = 'Regular'

        row = {
            'schedule': s,
            'patient': s.patient,
            'effective_date': eff_date,
            'is_emergency': is_emerg,
            'tag_label': tag_label,
            'emergency_reason': s.emergency_reason or '',
            'shift_order': s.shift.display_order if s.shift else 999,
            'machine_order': s.machine.display_order if s.machine else 999,
        }

        if weeks['prev'][0] <= eff_date <= weeks['prev'][1]:
            prev_rows.append(row)
        elif weeks['this'][0] <= eff_date <= weeks['this'][1]:
            this_rows.append(row)
        elif weeks['next'][0] <= eff_date <= weeks['next'][1]:
            next_rows.append(row)

    sort_key = lambda r: (r['effective_date'], r['machine_order'], r['shift_order'], (r['patient'].pt_name or '').lower())
    prev_rows.sort(key=sort_key)
    this_rows.sort(key=sort_key)
    next_rows.sort(key=sort_key)

    all_sections = [
        {
            'key': 'prev',
            'title': 'Previous Week (Mon – Sat)',
            'start': weeks['prev'][0],
            'end': weeks['prev'][1],
            'rows': prev_rows,
            'badge_bg': '#64748b',
        },
        {
            'key': 'this',
            'title': 'This Week (Mon – Sat)',
            'start': weeks['this'][0],
            'end': weeks['this'][1],
            'rows': this_rows,
            'badge_bg': '#003366',
        },
        {
            'key': 'next',
            'title': 'Next Week (Mon – Sat)',
            'start': weeks['next'][0],
            'end': weeks['next'][1],
            'rows': next_rows,
            'badge_bg': '#047857',
        },
    ]

    if week_filter == 'all':
        sections = all_sections
    else:
        sections = [sec for sec in all_sections if sec['key'] == week_filter]

    total_shown = sum(len(sec['rows']) for sec in sections)
    total_emergency = sum(1 for sec in sections for r in sec['rows'] if r['is_emergency'])

    context = {
        'machines': machines,
        'selected_machine_id': selected_machine_id,
        'week_filter': week_filter,
        'weeks': weeks,
        'sections': sections,
        'prev_count': len(prev_rows),
        'this_count': len(this_rows),
        'next_count': len(next_rows),
        'total_shown': total_shown,
        'total_emergency': total_emergency,
        'can_print': can_approve_machine_stats(request.user) or is_admin_or_subadmin(request.user),
    }
    return render(request, 'scheduler/rtt_patient_list.html', context)


@login_required
def rtt_patient_lookup_api(request):
    """Live MR No lookup returning Patient Name, Diagnosis & Emergency status for RTT Machine Stats confirmation."""
    if not (can_enter_machine_stats(request.user) or is_admin_or_subadmin(request.user)):
        return JsonResponse({'found': False, 'error': 'Permission denied.'}, status=403)

    mr_raw = request.GET.get('mr_no', '').strip()
    machine_id_raw = request.GET.get('machine_id', '').strip()
    if not mr_raw:
        return JsonResponse({'found': False, 'error': 'Enter MR number.'})

    patient = None
    if mr_raw.isdigit():
        patient = Patient.objects.filter(mr_no=int(mr_raw)).select_related('primary_consultant').first()

    if not patient:
        return JsonResponse({'found': False, 'error': f"MR No '{mr_raw}' not found."})

    scheds = list(patient.schedules.select_related('shift', 'machine').filter(treatment_type='Teletherapy').order_by('-date_of_start', '-created_at'))
    has_emergency = any(s.is_emergency_slot or s.status in ('Emergency', 'Vacant') for s in scheds)

    matched_shift_id = None
    if machine_id_raw.isdigit():
        m_id = int(machine_id_raw)
        for s in scheds:
            if s.machine_id == m_id and s.shift_id:
                matched_shift_id = s.shift_id
                break
    if not matched_shift_id:
        for s in scheds:
            if s.shift_id:
                matched_shift_id = s.shift_id
                break

    return JsonResponse({
        'found': True,
        'patient_id': patient.id,
        'mr_no': str(patient.mr_no),
        'pt_name': patient.pt_name,
        'diagnosis': patient.diagnosis or 'Not specified',
        'is_emergency': has_emergency,
        'shift_id': matched_shift_id,
    })


@login_required
def rtt_enter_machine_stats_view(request):
    """
    2-Half "Enter Machine Stats" Page for RTT & Chief RTT:
      - Left half: Shift selection & Number of patients treated per shift + Notes for the day.
      - Right half:
          Top: Enter MR numbers of new patients treated (including Emergency/Vacant slots) with live Name & Diagnosis.
          Bottom: Enter MR numbers of patients whose treatment ended on that day with live Name & Diagnosis.
    """
    if not can_enter_machine_stats(request.user):
        messages.error(request, "Access restricted. RT Technician, Chief RTT, or Administrator access required.")
        return redirect('dashboard')

    machines = list(_get_teletherapy_machines())
    shifts = list(Shift.objects.filter(is_active=True).order_by('display_order', 'name'))

    # Resolve selected date and machine
    date_str = (request.POST.get('stat_date') if request.method == 'POST' else request.GET.get('date')) or date.today().isoformat()
    try:
        stat_date = datetime.strptime(date_str.strip(), '%Y-%m-%d').date()
    except ValueError:
        stat_date = date.today()

    machine_id_raw = (request.POST.get('machine_id') if request.method == 'POST' else request.GET.get('machine_id')) or ''
    selected_machine = None
    if str(machine_id_raw).isdigit():
        selected_machine = Machine.objects.filter(id=int(machine_id_raw)).first()
    if not selected_machine and machines:
        selected_machine = machines[0]

    existing_stat = None
    if selected_machine:
        existing_stat = MachineDailyStats.objects.prefetch_related(
            'shift_stats__shift', 'patient_entries__patient'
        ).filter(stat_date=stat_date, machine=selected_machine).first()

    can_approve = can_approve_machine_stats(request.user)
    is_locked_for_user = bool(existing_stat and existing_stat.status == 'Approved' and not can_approve)

    if request.method == 'POST':
        if not selected_machine:
            messages.error(request, "Please select a valid radiotherapy machine.")
            return redirect('rtt_enter_machine_stats')

        if is_locked_for_user:
            messages.error(
                request,
                f"Entry for {selected_machine.name} on {stat_date.strftime('%d-%b-%Y')} is already Approved by Chief RTT and locked from editing."
            )
            return redirect(f"{request.path}?date={stat_date.isoformat()}&machine_id={selected_machine.id}")

        notes = request.POST.get('notes', '').strip()
        shift_ids = request.POST.getlist('shift_id')
        shift_counts = request.POST.getlist('patients_treated')

        new_mr_nos = request.POST.getlist('new_mr_no')
        new_shift_ids = request.POST.getlist('new_shift_id')
        new_slot_types = request.POST.getlist('new_slot_type')
        new_emerg_flags = request.POST.getlist('new_is_emergency')
        has_slot_type_field = ('new_slot_type' in request.POST)
        valid_slot_types = {c[0] for c in MachineDailyPatientEntry.SLOT_TYPE_CHOICES}
        ended_mr_nos = request.POST.getlist('ended_mr_no')

        # Parse and aggregate shift stats
        shift_totals_by_id = {}
        for idx, sid_raw in enumerate(shift_ids):
            sid_raw = (sid_raw or '').strip()
            if not sid_raw.isdigit():
                continue
            sid = int(sid_raw)
            cnt_raw = (shift_counts[idx] if idx < len(shift_counts) else '0').strip()
            try:
                cnt = max(0, int(cnt_raw)) if cnt_raw else 0
            except ValueError:
                cnt = 0
            shift_totals_by_id[sid] = shift_totals_by_id.get(sid, 0) + cnt

        def _resolve_patient_entry(mr_text):
            mr_clean = (mr_text or '').strip()
            if not mr_clean:
                return None
            pt_obj = Patient.objects.filter(mr_no=int(mr_clean)).first() if mr_clean.isdigit() else None
            return {
                'mr_no': mr_clean,
                'patient': pt_obj,
                'patient_name': pt_obj.pt_name if pt_obj else 'Unregistered / Not Found',
                'diagnosis': (pt_obj.diagnosis or '') if pt_obj else '',
            }

        valid_shifts = {s.id: s for s in shifts}
        new_entries = []
        slot_type_errors = []
        for idx, mr_raw in enumerate(new_mr_nos):
            info = _resolve_patient_entry(mr_raw)
            if not info:
                continue
            slot_val = (new_slot_types[idx] if idx < len(new_slot_types) else '').strip()
            if not slot_val and not has_slot_type_field and 'new_is_emergency' in request.POST:
                flag_val = (new_emerg_flags[idx] if idx < len(new_emerg_flags) else '0').strip()
                slot_val = 'Emergency/vacant slot' if flag_val == '1' else 'Regular slot'
            if slot_val not in valid_slot_types:
                slot_type_errors.append(
                    f"Slot Type is mandatory for new patient MR {info['mr_no']} (choose Regular slot, Emergency/vacant slot, or Off slot)."
                )
            info['slot_type'] = slot_val
            info['is_emergency'] = (slot_val == 'Emergency/vacant slot')
            sh_raw = (new_shift_ids[idx] if idx < len(new_shift_ids) else '').strip()
            resolved_shift = valid_shifts.get(int(sh_raw)) if sh_raw.isdigit() else None
            if not resolved_shift and info['patient']:
                sched_match = (
                    info['patient'].schedules.filter(machine=selected_machine, shift__isnull=False)
                    .order_by('-date_of_start', '-created_at').first()
                    or info['patient'].schedules.filter(shift__isnull=False)
                    .order_by('-date_of_start', '-created_at').first()
                )
                if sched_match:
                    resolved_shift = sched_match.shift
            info['shift'] = resolved_shift
            new_entries.append(info)

        ended_entries = []
        for mr_raw in ended_mr_nos:
            info = _resolve_patient_entry(mr_raw)
            if not info:
                continue
            info['is_emergency'] = False
            ended_entries.append(info)

        if slot_type_errors:
            for err in slot_type_errors:
                messages.error(request, err)
            submitted_shift_rows = []
            for idx, sid_raw in enumerate(shift_ids):
                sid_clean = (sid_raw or '').strip()
                cnt_clean = (shift_counts[idx] if idx < len(shift_counts) else '').strip()
                if sid_clean.isdigit() or cnt_clean:
                    submitted_shift_rows.append({
                        'shift_id': int(sid_clean) if sid_clean.isdigit() else None,
                        'patients_treated': cnt_clean,
                    })
            submitted_new_rows = [
                {
                    'mr_no': item['mr_no'],
                    'patient_name': item['patient_name'],
                    'diagnosis': item['diagnosis'],
                    'shift_id': item['shift'].id if item.get('shift') else None,
                    'slot_type': item.get('slot_type', ''),
                    'is_emergency': item.get('is_emergency', False),
                }
                for item in new_entries
            ]
            submitted_ended_rows = [
                {
                    'mr_no': item['mr_no'],
                    'patient_name': item['patient_name'],
                    'diagnosis': item['diagnosis'],
                }
                for item in ended_entries
            ]
            return render(request, 'scheduler/rtt_enter_machine_stats.html', {
                'machines': machines,
                'shifts': shifts,
                'selected_machine': selected_machine,
                'stat_date': stat_date,
                'stat_date_str': stat_date.isoformat(),
                'existing_stat': existing_stat,
                'is_locked_for_user': is_locked_for_user,
                'shift_rows': submitted_shift_rows,
                'new_patient_rows': submitted_new_rows,
                'ended_patient_rows': submitted_ended_rows,
                'notes_val': notes,
                'can_approve': can_approve,
            })

        with transaction.atomic():
            if existing_stat:
                daily_stat = existing_stat
                daily_stat.notes = notes
                daily_stat.updated_by = request.user
                daily_stat.save()
                daily_stat.shift_stats.all().delete()
                daily_stat.patient_entries.all().delete()
            else:
                daily_stat = MachineDailyStats.objects.create(
                    stat_date=stat_date,
                    machine=selected_machine,
                    notes=notes,
                    status='Pending',
                    entered_by=request.user,
                    updated_by=request.user,
                )

            for sid, cnt in shift_totals_by_id.items():
                if sid in valid_shifts:
                    MachineDailyShiftStat.objects.create(
                        daily_stat=daily_stat,
                        shift=valid_shifts[sid],
                        patients_treated=cnt,
                    )

            for item in new_entries:
                MachineDailyPatientEntry.objects.create(
                    daily_stat=daily_stat,
                    entry_type='new_patient',
                    patient=item['patient'],
                    shift=item.get('shift'),
                    mr_no=item['mr_no'],
                    patient_name=item['patient_name'],
                    diagnosis=item['diagnosis'],
                    slot_type=item['slot_type'],
                    is_emergency=item['is_emergency'],
                )

            for item in ended_entries:
                MachineDailyPatientEntry.objects.create(
                    daily_stat=daily_stat,
                    entry_type='treatment_ended',
                    patient=item['patient'],
                    mr_no=item['mr_no'],
                    patient_name=item['patient_name'],
                    diagnosis=item['diagnosis'],
                    slot_type='',
                    is_emergency=False,
                )

            AuditLog.objects.create(
                user=request.user,
                action="MACHINE_DAILY_STATS_SAVED",
                details=(
                    f"Saved Machine Daily Stats for {selected_machine.name} on {stat_date.strftime('%d-%b-%Y')}: "
                    f"{len(shift_totals_by_id)} shift(s), total treated={sum(shift_totals_by_id.values())}, "
                    f"new patients={len(new_entries)}, ended={len(ended_entries)}."
                ),
                ip_address=request.META.get('REMOTE_ADDR'),
            )

        messages.success(
            request,
            f"Machine stats saved for {selected_machine.name} on {stat_date.strftime('%d-%b-%Y')}."
        )
        return redirect(f"{request.path}?date={stat_date.isoformat()}&machine_id={selected_machine.id}")

    # Prepare form rows from existing entry (or sensible blanks)
    shift_rows = []
    new_patient_rows = []
    ended_patient_rows = []
    notes_val = ''

    if existing_stat:
        shift_rows = list(existing_stat.shift_stats.all())
        new_patient_rows = list(existing_stat.new_patient_entries)
        ended_patient_rows = list(existing_stat.ended_patient_entries)
        notes_val = existing_stat.notes

    context = {
        'machines': machines,
        'shifts': shifts,
        'selected_machine': selected_machine,
        'stat_date': stat_date,
        'stat_date_str': stat_date.isoformat(),
        'existing_stat': existing_stat,
        'is_locked_for_user': is_locked_for_user,
        'shift_rows': shift_rows,
        'new_patient_rows': new_patient_rows,
        'ended_patient_rows': ended_patient_rows,
        'notes_val': notes_val,
        'can_approve': can_approve,
    }
    return render(request, 'scheduler/rtt_enter_machine_stats.html', context)


def _filter_machine_stats_queryset(request):
    machine_id_raw = request.GET.get('machine_id', '').strip()
    status_filter = request.GET.get('status', 'all').strip()
    start_str = request.GET.get('start_date', '').strip()
    end_str = request.GET.get('end_date', '').strip()

    qs = MachineDailyStats.objects.select_related(
        'machine', 'entered_by', 'approved_by'
    ).prefetch_related(
        'shift_stats__shift', 'patient_entries__patient'
    ).all()

    selected_machine_id = int(machine_id_raw) if machine_id_raw.isdigit() else None
    if selected_machine_id:
        qs = qs.filter(machine_id=selected_machine_id)

    if status_filter in ('Pending', 'Approved'):
        qs = qs.filter(status=status_filter)

    start_date = None
    end_date = None
    if start_str:
        try:
            start_date = datetime.strptime(start_str, '%Y-%m-%d').date()
            qs = qs.filter(stat_date__gte=start_date)
        except ValueError:
            pass
    if end_str:
        try:
            end_date = datetime.strptime(end_str, '%Y-%m-%d').date()
            qs = qs.filter(stat_date__lte=end_date)
        except ValueError:
            pass

    return qs.order_by('-stat_date', 'machine__display_order', 'machine__name'), {
        'selected_machine_id': selected_machine_id,
        'status_filter': status_filter,
        'start_date_str': start_date.isoformat() if start_date else '',
        'end_date_str': end_date.isoformat() if end_date else '',
    }


@login_required
def rtt_machine_stats_approvals_view(request):
    """
    Chief RTT & Admin Review, Single/Bulk Multi-Day Approval & Printouts Hub.
    """
    if not can_approve_machine_stats(request.user):
        messages.error(request, "Access restricted. Only Chief RTT or Administrators can approve or print machine stats.")
        return redirect('dashboard')

    if request.method == 'POST':
        action = request.POST.get('action', 'approve')
        stat_ids_raw = request.POST.getlist('stat_ids')
        single_id = request.POST.get('single_stat_id', '').strip()
        if single_id and single_id.isdigit():
            stat_ids_raw = [single_id]

        valid_ids = [int(i) for i in stat_ids_raw if str(i).isdigit()]
        if not valid_ids:
            messages.warning(request, "Please select at least one machine stats entry.")
            return redirect('rtt_machine_stats_approvals')

        if action == 'unapprove':
            updated = MachineDailyStats.objects.filter(id__in=valid_ids, status='Approved').update(
                status='Pending',
                approved_by=None,
                approved_at=None,
            )
            AuditLog.objects.create(
                user=request.user,
                action="MACHINE_STATS_REOPENED",
                details=f"Chief RTT / Admin {request.user.username} reopened {updated} machine daily stat(s) for editing.",
                ip_address=request.META.get('REMOTE_ADDR'),
            )
            messages.info(request, f"Reopened {updated} machine stats entry/entries to Pending Approval.")
        else:
            now = timezone.now()
            updated = MachineDailyStats.objects.filter(id__in=valid_ids, status='Pending').update(
                status='Approved',
                approved_by=request.user,
                approved_at=now,
            )
            AuditLog.objects.create(
                user=request.user,
                action="MACHINE_STATS_BULK_APPROVED",
                details=f"Chief RTT / Admin {request.user.username} approved {updated} machine daily stat(s) (IDs: {valid_ids}).",
                ip_address=request.META.get('REMOTE_ADDR'),
            )
            messages.success(request, f"Successfully approved {updated} machine daily stats entry/entries.")

        return redirect('rtt_machine_stats_approvals')

    stats_qs, filter_ctx = _filter_machine_stats_queryset(request)
    machines = _get_teletherapy_machines()
    pending_count = MachineDailyStats.objects.filter(status='Pending').count()
    approved_count = MachineDailyStats.objects.filter(status='Approved').count()

    context = {
        'stats_list': list(stats_qs),
        'machines': machines,
        'pending_count': pending_count,
        'approved_count': approved_count,
        **filter_ctx,
    }
    return render(request, 'scheduler/rtt_machine_stats_approvals.html', context)


def _get_selected_stats_for_print(request):
    stat_ids_str = request.GET.get('stat_ids', '').strip()
    single_id = request.GET.get('stat_id', '').strip()
    if single_id and single_id.isdigit():
        return list(
            MachineDailyStats.objects.select_related('machine', 'entered_by', 'approved_by')
            .prefetch_related('shift_stats__shift', 'patient_entries__patient')
            .filter(id=int(single_id))
        )
    if stat_ids_str:
        ids = [int(x) for x in stat_ids_str.split(',') if x.strip().isdigit()]
        if ids:
            return list(
                MachineDailyStats.objects.select_related('machine', 'entered_by', 'approved_by')
                .prefetch_related('shift_stats__shift', 'patient_entries__patient')
                .filter(id__in=ids)
                .order_by('stat_date', 'machine__display_order', 'machine__name')
            )
    qs, _ = _filter_machine_stats_queryset(request)
    return list(qs.order_by('stat_date', 'machine__display_order', 'machine__name'))


@login_required
def rtt_machine_stats_print_view(request):
    """Printable HTML report for Chief RTT & Admin."""
    if not can_approve_machine_stats(request.user):
        messages.error(request, "Access restricted. Only Chief RTT or Administrators can print machine stats.")
        return redirect('dashboard')

    from apps.reports.print_config_utils import build_print_font_styles

    entries = _get_selected_stats_for_print(request)
    cfg = PrintTemplateConfig.get_active()
    grand_total_treated = sum(e.total_patients_treated for e in entries)

    return render(request, 'scheduler/rtt_machine_stats_print.html', {
        'entries': entries,
        'cfg': cfg,
        'font_styles': build_print_font_styles(cfg),
        'grand_total_treated': grand_total_treated,
        'printed_at': timezone.now(),
        'printed_by': request.user,
    })


@login_required
def rtt_machine_stats_pdf_view(request):
    """Official A4 PDF export of daily machine stats for Chief RTT & Admin."""
    if not can_approve_machine_stats(request.user):
        messages.error(request, "Access restricted. Only Chief RTT or Administrators can download machine stats PDF.")
        return redirect('dashboard')

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import cm, mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    entries = _get_selected_stats_for_print(request)
    cfg = PrintTemplateConfig.get_active()
    font_reg, font_bold = ensure_calibri_registered()

    from apps.reports.print_config_utils import build_print_font_styles
    f = build_print_font_styles(cfg)

    m_cm = float(getattr(cfg, 'rtt_margin_cm', 1.4) or 1.4) * cm
    t_pt = f['rtt_title']['size_pt']
    s_pt = f['rtt_sub']['size_pt']
    b_pt = float(getattr(cfg, 'rtt_font_body_pt', 8.5) or 8.5)
    v_pad = float(getattr(cfg, 'row_vertical_padding_pt', 2.0) or 2.0)
    h_pad = float(getattr(cfg, 'cell_horizontal_padding_pt', 2.5) or 2.5)

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=m_cm,
        rightMargin=m_cm,
        topMargin=m_cm,
        bottomMargin=m_cm,
    )
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle('InstTitle', parent=styles['Normal'], fontName=f['rtt_title']['pdf_font'], fontSize=t_pt, alignment=1, leading=t_pt + 3)
    sub_style = ParagraphStyle('SubTitle', parent=styles['Normal'], fontName=f['rtt_sub']['pdf_font'], fontSize=s_pt, alignment=1, leading=s_pt + 3)
    sec_style = ParagraphStyle('SecHdr', parent=styles['Normal'], fontName=font_bold, fontSize=b_pt + 1.5, textColor=colors.HexColor('#003366'), leading=b_pt + 4)
    cell_style = ParagraphStyle('CellTxt', parent=styles['Normal'], fontName=font_reg, fontSize=b_pt, leading=b_pt + 2.5)
    cell_bold = ParagraphStyle('CellBold', parent=styles['Normal'], fontName=font_bold, fontSize=b_pt, leading=b_pt + 2.5)

    elements = [
        Paragraph(cfg.header_line_1 or 'KIDWAI MEMORIAL INSTITUTE OF ONCOLOGY', title_style),
        Paragraph(cfg.header_line_2 or 'Department of Radiation Oncology', sub_style),
        Paragraph(getattr(cfg, 'rtt_stats_header_line_3', 'Daily Radiotherapy Machine Statistics Report (RTT Log)'), sub_style),
        Spacer(1, 0.5 * cm),
    ]

    if not entries:
        elements.append(Paragraph("No machine stats records found matching the selected filters.", cell_style))
    else:
        for idx, stat in enumerate(entries):
            if idx > 0:
                elements.append(Spacer(1, 5 * mm))

            approver = format_user_display_name(stat.approved_by) if stat.approved_by else '-'
            entered = format_user_display_name(stat.entered_by) if stat.entered_by else '-'
            status_str = f"Approved by {approver}" if stat.status == 'Approved' else "Pending Approval"

            elements.append(
                Paragraph(
                    f"{stat.stat_date.strftime('%d-%b-%Y')} | Machine: {stat.machine.name} | Total Treated: {stat.total_patients_treated} | Status: {status_str}",
                    sec_style,
                )
            )
            elements.append(Spacer(1, 1.5 * mm))

            # Shift breakdown table
            shift_rows = [[Paragraph('Shift', cell_bold), Paragraph('Patients Treated', cell_bold)]]
            for ss in stat.shift_stats.all():
                shift_rows.append([Paragraph(ss.shift.name, cell_style), Paragraph(str(ss.patients_treated), cell_style)])
            shift_rows.append([Paragraph('Total Treated', cell_bold), Paragraph(str(stat.total_patients_treated), cell_bold)])

            t_shifts = Table(shift_rows, colWidths=[60 * mm, 35 * mm])
            t_shifts.setStyle(TableStyle([
                ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#e2e8f0')),
                ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#f8fafc')),
                ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#94a3b8')),
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('TOPPADDING', (0, 0), (-1, -1), v_pad),
                ('BOTTOMPADDING', (0, 0), (-1, -1), v_pad),
                ('LEFTPADDING', (0, 0), (-1, -1), h_pad),
                ('RIGHTPADDING', (0, 0), (-1, -1), h_pad),
            ]))
            elements.append(t_shifts)
            elements.append(Spacer(1, 2 * mm))

            # New Patients & Treatment Ended side-by-side / stacked cleanly
            new_pts = list(stat.new_patient_entries)
            ended_pts = list(stat.ended_patient_entries)

            if new_pts:
                pt_rows = [[
                    Paragraph('New Patients Treated (MR No)', cell_bold),
                    Paragraph('Patient Name', cell_bold),
                    Paragraph('Diagnosis', cell_bold),
                    Paragraph('Slot Type', cell_bold),
                ]]
                for p in new_pts:
                    pt_rows.append([
                        Paragraph(p.mr_no, cell_style),
                        Paragraph(p.patient_name or '-', cell_style),
                        Paragraph(p.diagnosis or '-', cell_style),
                        Paragraph(p.slot_type_display, cell_style),
                    ])
                t_new = Table(pt_rows, colWidths=[35 * mm, 52 * mm, 63 * mm, 32 * mm])
                t_new.setStyle(TableStyle([
                    ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#e0f2fe')),
                    ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#94a3b8')),
                    ('TOPPADDING', (0, 0), (-1, -1), v_pad),
                    ('BOTTOMPADDING', (0, 0), (-1, -1), v_pad),
                    ('LEFTPADDING', (0, 0), (-1, -1), h_pad),
                    ('RIGHTPADDING', (0, 0), (-1, -1), h_pad),
                ]))
                elements.append(t_new)
                elements.append(Spacer(1, 2 * mm))

            if ended_pts:
                end_rows = [[
                    Paragraph('Treatment Ended (MR No)', cell_bold),
                    Paragraph('Patient Name', cell_bold),
                    Paragraph('Diagnosis', cell_bold),
                ]]
                for p in ended_pts:
                    end_rows.append([
                        Paragraph(p.mr_no, cell_style),
                        Paragraph(p.patient_name or '-', cell_style),
                        Paragraph(p.diagnosis or '-', cell_style),
                    ])
                t_end = Table(end_rows, colWidths=[40 * mm, 62 * mm, 80 * mm])
                t_end.setStyle(TableStyle([
                    ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#dcfce7')),
                    ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#94a3b8')),
                    ('TOPPADDING', (0, 0), (-1, -1), v_pad),
                    ('BOTTOMPADDING', (0, 0), (-1, -1), v_pad),
                    ('LEFTPADDING', (0, 0), (-1, -1), h_pad),
                    ('RIGHTPADDING', (0, 0), (-1, -1), h_pad),
                ]))
                elements.append(t_end)
                elements.append(Spacer(1, 2 * mm))

            notes_disp = stat.notes if stat.notes else '-'
            elements.append(Paragraph(f"<b>Notes:</b> {notes_disp} &nbsp;&nbsp;|&nbsp;&nbsp; <b>Entered by:</b> {entered}", cell_style))

    doc.build(elements)
    buf.seek(0)
    resp = HttpResponse(buf.read(), content_type='application/pdf')
    resp['Content-Disposition'] = f'attachment; filename="Machine_Daily_Stats_{date.today().isoformat()}.pdf"'
    return resp


@login_required
def machine_stats_summary_view(request):
    """
    Consultant / Clinical Spreadsheet View of Daily Machine Stats:
      - Header Row 1: Machine Names (spanning their respective shifts)
      - Header Row 2: Shifts
      - 1st Column: Dates
      - Cells: Patients Treated (inclusive of new cases) / New Cases
    """
    if not can_view_machine_stats_summary(request.user):
        messages.error(request, "Access restricted. You do not have permission to view Machine Stats.")
        return redirect('dashboard')

    today = date.today()
    start_str = request.GET.get('start_date', '').strip()
    end_str = request.GET.get('end_date', '').strip()
    status_filter = request.GET.get('status', 'all').strip()

    try:
        end_date = datetime.strptime(end_str, '%Y-%m-%d').date() if end_str else today
    except ValueError:
        end_date = today

    try:
        start_date = datetime.strptime(start_str, '%Y-%m-%d').date() if start_str else (end_date - timedelta(days=13))
    except ValueError:
        start_date = end_date - timedelta(days=13)

    if start_date > end_date:
        start_date, end_date = end_date, start_date

    machines = list(
        _get_teletherapy_machines().select_related('mapping').prefetch_related('mapping__allowed_shifts')
    )
    all_active_shifts = list(Shift.objects.filter(is_active=True).order_by('display_order', 'name'))

    stats_qs = MachineDailyStats.objects.select_related('machine').prefetch_related(
        'shift_stats__shift', 'patient_entries__shift', 'patient_entries__patient'
    ).filter(stat_date__range=[start_date, end_date])

    if status_filter in ('Pending', 'Approved'):
        stats_qs = stats_qs.filter(status=status_filter)

    stats_list = list(stats_qs)

    # Index shift treated counts and new-case counts by (date, machine_id, shift_id)
    shift_treated_map = {}   # (date, machine_id, shift_id) -> int
    shift_new_map = {}       # (date, machine_id, shift_id) -> int
    recorded_shifts_by_mach = {}  # machine_id -> {shift_id: Shift}
    dates_with_data = set()

    for st in stats_list:
        dates_with_data.add(st.stat_date)
        m_id = st.machine_id
        rec_map = recorded_shifts_by_mach.setdefault(m_id, {})
        for ss in st.shift_stats.all():
            rec_map[ss.shift_id] = ss.shift
            key = (st.stat_date, m_id, ss.shift_id)
            shift_treated_map[key] = shift_treated_map.get(key, 0) + ss.patients_treated

    # Determine shift columns per machine cleanly
    machine_headers = []
    flat_columns = []  # list of (machine, shift)
    first_shift_by_mach = {}

    for m in machines:
        shift_dict = {sh.id: sh for sh in all_active_shifts}
        try:
            mapping = m.mapping
            for sh in mapping.allowed_shifts.filter(is_active=True):
                shift_dict[sh.id] = sh
        except Exception:
            pass

        for sid, sh in recorded_shifts_by_mach.get(m.id, {}).items():
            shift_dict[sid] = sh

        m_shifts = sorted(shift_dict.values(), key=lambda s: (s.display_order, s.name))
        if m_shifts:
            first_shift_by_mach[m.id] = m_shifts[0].id
            machine_headers.append({
                'machine': m,
                'shifts': m_shifts,
                'colspan': len(m_shifts),
            })
            for sh in m_shifts:
                flat_columns.append((m, sh))

    # Count new cases per (date, machine_id, shift_id)
    for st in stats_list:
        m_id = st.machine_id
        fallback_sid = first_shift_by_mach.get(m_id)
        for pe in st.patient_entries.all():
            if pe.entry_type != 'new_patient':
                continue
            sid = pe.shift_id
            if not sid and pe.patient:
                # Fallback from schedule if saved earlier without explicit shift
                sched = (
                    TreatmentSchedule.objects.filter(patient=pe.patient, machine_id=m_id, shift__isnull=False)
                    .order_by('-date_of_start', '-created_at').first()
                )
                if sched:
                    sid = sched.shift_id
            if not sid:
                sid = fallback_sid
            if sid:
                key = (st.stat_date, m_id, sid)
                shift_new_map[key] = shift_new_map.get(key, 0) + 1

    # Build date rows (descending from end_date to start_date; omit empty Sundays)
    date_rows = []
    col_totals_treated = [0] * len(flat_columns)
    col_totals_new = [0] * len(flat_columns)

    cur = end_date
    while cur >= start_date:
        if cur.weekday() == 6 and cur not in dates_with_data:
            cur -= timedelta(days=1)
            continue

        cells = []
        for idx, (m, sh) in enumerate(flat_columns):
            key = (cur, m.id, sh.id)
            has_treated = key in shift_treated_map
            treated_val = shift_treated_map.get(key, 0)
            new_val = shift_new_map.get(key, 0)

            if has_treated or new_val > 0:
                col_totals_treated[idx] += treated_val
                col_totals_new[idx] += new_val
                cells.append({
                    'has_data': True,
                    'treated': treated_val,
                    'new_cases': new_val,
                    'display': f"{treated_val} / {new_val}",
                })
            else:
                cells.append({
                    'has_data': False,
                    'treated': 0,
                    'new_cases': 0,
                    'display': '-',
                })

        date_rows.append({
            'date': cur,
            'cells': cells,
        })
        cur -= timedelta(days=1)

    total_cells = [
        {
            'treated': col_totals_treated[i],
            'new_cases': col_totals_new[i],
            'display': f"{col_totals_treated[i]} / {col_totals_new[i]}",
        }
        for i in range(len(flat_columns))
    ]

    return render(request, 'scheduler/machine_stats_summary.html', {
        'machine_headers': machine_headers,
        'flat_columns': flat_columns,
        'date_rows': date_rows,
        'total_cells': total_cells,
        'start_date_str': start_date.isoformat(),
        'end_date_str': end_date.isoformat(),
        'status_filter': status_filter,
        'total_entries_found': len(stats_list),
    })
