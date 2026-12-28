from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Q
from django.utils import timezone
from datetime import datetime
import re

from .models import ConsultantGroup, ConsultantGroupMembership, ConsultantGroupResident, AuditLog, format_user_display_name
from .permissions import (
    is_admin_only,
    is_consultant_user,
    is_resident_user,
    resolve_user_consultant,
    can_edit_consultant_course,
    get_months_ago,
)
from apps.patients.models import Patient
from apps.scheduler.models import TreatmentSchedule, MachineDailyPatientEntry


def _user_role_label(user) -> str:
    profile = getattr(user, 'profile', None)
    if profile and profile.role and profile.role.role_name:
        return profile.role.role_name
    return 'Admin' if user.is_superuser else 'User'


def _consultant_redirect_with_state(request):
    """Preserves group/page/q state when returning to dashboard."""
    base_url = redirect('dashboard').url
    params = []
    grp = (request.POST.get('group_id') or request.GET.get('group') or '').strip()
    page = (request.POST.get('page') or request.GET.get('page') or '').strip()
    q = (request.POST.get('q') or request.GET.get('q') or '').strip()
    if grp:
        params.append(f"group={grp}")
    if page:
        params.append(f"page={page}")
    if q:
        params.append(f"q={q}")
    if params:
        return redirect(f"{base_url}?{'&'.join(params)}")
    return redirect('dashboard')


def build_consultant_dashboard_context(request):
    """
    Builds context for a logged-in Consultant user's 2-month simulated patient queue
    and group invitation / selector controls.
    """
    today = timezone.localdate()
    two_months_ago = get_months_ago(today, months=2)
    is_res_dash = is_resident_user(request.user)
    resolved_consultant = None if is_res_dash else resolve_user_consultant(request.user)

    pending_invites = list(
        ConsultantGroupMembership.objects.filter(
            user=request.user,
            status=ConsultantGroupMembership.STATUS_PENDING,
            group__is_active=True,
        ).select_related('group', 'invited_by', 'invited_by__profile').order_by('group__name')
    )

    accepted_memberships = list(
        ConsultantGroupMembership.objects.filter(
            user=request.user,
            status=ConsultantGroupMembership.STATUS_ACCEPTED,
            group__is_active=True,
        ).select_related('group', 'group__created_by').prefetch_related(
            'group__memberships__user__profile__role',
            'group__resident_members',
        ).order_by('group__name')
    )
    accepted_groups = [m.group for m in accepted_memberships]
    accepted_group_map = {str(g.id): g for g in accepted_groups}

    if not is_res_dash:
        other_consultant_users = list(
            User.objects.filter(
                is_active=True,
                profile__is_approved=True,
            ).exclude(
                id=request.user.id
            ).filter(
                Q(profile__role__role_id=3) |
                Q(profile__role__role_name__icontains='consultant') |
                Q(profile__role__role_name__icontains='faculty')
            ).select_related('profile', 'profile__role').order_by('first_name', 'username')
        )
        resident_users = list(
            User.objects.filter(
                is_active=True,
                profile__is_approved=True,
            ).filter(
                Q(profile__role__role_id=4) |
                Q(profile__role__role_name__icontains='resident')
            ).select_related('profile', 'profile__role').order_by('first_name', 'username')
        )
        if resolved_consultant:
            assignable_patients = list(
                Patient.objects.filter(
                    is_hidden_from_dashboard=False,
                    primary_consultant=resolved_consultant,
                    schedules__treatment_type='Teletherapy',
                    schedules__date_of_sim__gte=two_months_ago,
                ).distinct().order_by('-created_at')[:150]
            )
        else:
            assignable_patients = list(
                Patient.objects.filter(
                    is_hidden_from_dashboard=False,
                    schedules__treatment_type='Teletherapy',
                    schedules__date_of_sim__gte=two_months_ago,
                ).distinct().select_related('primary_consultant').order_by('-created_at')[:150]
            )
    else:
        other_consultant_users = []
        resident_users = []
        assignable_patients = []

    selected_group_param = request.GET.get('group', '').strip()
    selected_group = accepted_group_map.get(selected_group_param) if selected_group_param else None
    is_group_view = (selected_group is not None) or is_res_dash

    q = request.GET.get('q', '').strip()

    sched_qs = TreatmentSchedule.objects.filter(
        treatment_type='Teletherapy',
        date_of_sim__isnull=False,
        date_of_sim__gte=two_months_ago,
        consultant_queue_hidden=False,
        patient__is_hidden_from_dashboard=False,
    ).exclude(
        status='Cancelled'
    ).select_related(
        'patient',
        'patient__primary_consultant',
        'patient__consultant_group',
        'machine',
        'shift',
        'simulated_for',
        'actual_treatment_status',
    ).order_by('-date_of_sim', '-id')

    if selected_group:
        sched_qs = sched_qs.filter(patient__consultant_group=selected_group)
    elif is_res_dash:
        if accepted_groups:
            sched_qs = sched_qs.filter(patient__consultant_group__in=accepted_groups)
        else:
            sched_qs = sched_qs.none()
    elif resolved_consultant:
        sched_qs = sched_qs.filter(patient__primary_consultant=resolved_consultant)
    else:
        sched_qs = sched_qs.none()

    if q:
        if q.isdigit():
            sched_qs = sched_qs.filter(
                Q(patient__mr_no=int(q)) |
                Q(patient__phone_no__icontains=q) |
                Q(patient__rt_no__icontains=q)
            )
        else:
            sched_qs = sched_qs.filter(
                Q(patient__pt_name__icontains=q) |
                Q(patient__diagnosis__icontains=q) |
                Q(patient__rt_no__icontains=q) |
                Q(patient__primary_consultant__name__icontains=q)
            )

    paginator = Paginator(sched_qs, 15)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    # Batch fetch RTT new-patient start entries for the displayed courses (no N+1)
    rows = list(page_obj.object_list)
    patient_ids = list({s.patient_id for s in rows})
    mr_nos = list({str(s.patient.mr_no) for s in rows if s.patient.mr_no is not None})

    rtt_by_patient = {}
    rtt_by_mr = {}
    if rows:
        rtt_entries = MachineDailyPatientEntry.objects.filter(
            entry_type='new_patient',
        ).filter(
            Q(patient_id__in=patient_ids) |
            Q(mr_no__in=mr_nos)
        ).select_related('daily_stat', 'daily_stat__machine').order_by('-daily_stat__stat_date', '-id')

        for entry in rtt_entries:
            if entry.patient_id:
                rtt_by_patient.setdefault(entry.patient_id, []).append(entry)
            if entry.mr_no:
                rtt_by_mr.setdefault(str(entry.mr_no).strip(), []).append(entry)

    for s in rows:
        candidates = rtt_by_patient.get(s.patient_id, []) or rtt_by_mr.get(str(s.patient.mr_no).strip(), [])
        matched_entry = None
        for c_entry in candidates:
            if s.date_of_sim and c_entry.daily_stat.stat_date >= s.date_of_sim:
                matched_entry = c_entry
                break
        if not matched_entry and candidates:
            matched_entry = candidates[0]

        s.rtt_started_entry = matched_entry
        if matched_entry:
            start_dt_str = matched_entry.daily_stat.stat_date.strftime('%d.%m.%y')
            machine_label = matched_entry.daily_stat.machine.name if matched_entry.daily_stat.machine else 'Machine'
            s.consultant_status_text = f"EBRT started - {start_dt_str} , {machine_label}"
            s.consultant_status_kind = 'started'
        elif s.plan_approved_on:
            s.consultant_status_text = f"Plan approved on {s.plan_approved_on.strftime('%d.%m.%y')}"
            s.consultant_status_kind = 'plan_approved'
        elif s.contour_submitted_on:
            s.consultant_status_text = f"Contour submitted on {s.contour_submitted_on.strftime('%d.%m.%y')}"
            s.consultant_status_kind = 'contour_submitted'
        else:
            s.consultant_status_text = "Awaiting Contouring"
            s.consultant_status_kind = 'pending'

    return {
        'is_consultant_dashboard': True,
        'is_resident_dashboard': is_res_dash,
        'resolved_consultant': resolved_consultant,
        'two_months_ago': two_months_ago,
        'pending_group_invites': pending_invites,
        'accepted_groups': accepted_groups,
        'other_consultant_users': other_consultant_users,
        'resident_users': resident_users,
        'assignable_patients': assignable_patients,
        'selected_group': selected_group,
        'selected_group_id': str(selected_group.id) if selected_group else '',
        'is_group_view': is_group_view,
        'consultant_page_obj': page_obj,
        'consultant_total_count': paginator.count,
        'consultant_query': q,
    }


@login_required
def consultant_course_dates_update_view(request, schedule_id):
    """Saves Contour Submission Date, Plan Approval Date, and optional Note from the Status popup."""
    if request.method != 'POST':
        return redirect('dashboard')

    sched = get_object_or_404(
        TreatmentSchedule.objects.select_related('patient', 'patient__primary_consultant', 'patient__consultant_group'),
        id=schedule_id,
    )
    if not can_edit_consultant_course(request.user, sched):
        messages.error(request, "You do not have permission to update this patient course.")
        return _consultant_redirect_with_state(request)

    contour_raw = request.POST.get('contour_submitted_on', '').strip()
    plan_raw = request.POST.get('plan_approved_on', '').strip()
    note_text = request.POST.get('note_text', '').strip()

    def _parse_optional_date(raw_val, label):
        if not raw_val:
            return None, None
        try:
            return datetime.strptime(raw_val, '%Y-%m-%d').date(), None
        except ValueError:
            return None, f"Invalid {label} date format."

    contour_dt, c_err = _parse_optional_date(contour_raw, "Contour Submitted On")
    if c_err:
        messages.error(request, c_err)
        return _consultant_redirect_with_state(request)

    plan_dt, p_err = _parse_optional_date(plan_raw, "Plan Approved On")
    if p_err:
        messages.error(request, p_err)
        return _consultant_redirect_with_state(request)

    sched.contour_submitted_on = contour_dt
    sched.plan_approved_on = plan_dt

    update_fields = ['contour_submitted_on', 'plan_approved_on', 'updated_at']
    if note_text:
        stamp = timezone.localtime().strftime('%d.%m.%y %H:%M')
        author = format_user_display_name(request.user)
        entry_line = f"[{stamp} — {author}] {note_text}"
        sched.consultant_notes = f"{sched.consultant_notes}\n{entry_line}".strip() if sched.consultant_notes else entry_line
        update_fields.append('consultant_notes')

    sched.save(update_fields=update_fields)

    AuditLog.objects.create(
        user=request.user,
        action="CONSULTANT_STATUS_UPDATE",
        mr_no=str(sched.patient.mr_no),
        details=(
            f"[{_user_role_label(request.user)}] Updated status for {sched.patient.pt_name} (Course #{sched.id}): "
            f"Contour={contour_dt or 'None'}, Plan={plan_dt or 'None'}"
            + (f", Note={note_text[:100]}" if note_text else "")
        ),
        ip_address=request.META.get('REMOTE_ADDR'),
    )
    messages.success(request, f"Updated status dates for {sched.patient.pt_name} (MR: {sched.patient.mr_no}).")
    return _consultant_redirect_with_state(request)


@login_required
def consultant_course_note_add_view(request, schedule_id):
    """Appends a timestamped note to TreatmentSchedule.consultant_notes from the Notes cell popup."""
    if request.method != 'POST':
        return redirect('dashboard')

    sched = get_object_or_404(
        TreatmentSchedule.objects.select_related('patient', 'patient__primary_consultant', 'patient__consultant_group'),
        id=schedule_id,
    )
    if not can_edit_consultant_course(request.user, sched):
        messages.error(request, "You do not have permission to add notes for this patient.")
        return _consultant_redirect_with_state(request)

    note_text = request.POST.get('note_text', '').strip()
    clear_existing = request.POST.get('clear_existing') == '1'

    if clear_existing and not note_text:
        sched.consultant_notes = ''
        sched.save(update_fields=['consultant_notes', 'updated_at'])
        messages.success(request, f"Cleared notes for {sched.patient.pt_name}.")
        return _consultant_redirect_with_state(request)

    if not note_text:
        messages.warning(request, "Please enter a note before saving.")
        return _consultant_redirect_with_state(request)

    stamp = timezone.localtime().strftime('%d.%m.%y %H:%M')
    author = format_user_display_name(request.user)
    entry_line = f"[{stamp} — {author}] {note_text}"
    sched.consultant_notes = f"{sched.consultant_notes}\n{entry_line}".strip() if (sched.consultant_notes and not clear_existing) else entry_line
    sched.save(update_fields=['consultant_notes', 'updated_at'])

    AuditLog.objects.create(
        user=request.user,
        action="CONSULTANT_NOTE_ADD",
        mr_no=str(sched.patient.mr_no),
        details=f"[{_user_role_label(request.user)}] Added note on Course #{sched.id} for {sched.patient.pt_name}: {note_text[:120]}",
        ip_address=request.META.get('REMOTE_ADDR'),
    )
    messages.success(request, f"Note saved for {sched.patient.pt_name} ({stamp}).")
    return _consultant_redirect_with_state(request)


@login_required
def consultant_course_hide_view(request, schedule_id):
    """Hides/acknowledges a started patient course from the Consultant dashboard queue."""
    if request.method != 'POST':
        return redirect('dashboard')
    if not (is_consultant_user(request.user) or is_admin_only(request.user)):
        messages.error(request, "Only Consultants or Administrators can hide started courses from the queue.")
        return _consultant_redirect_with_state(request)

    sched = get_object_or_404(
        TreatmentSchedule.objects.select_related('patient', 'patient__primary_consultant', 'patient__consultant_group'),
        id=schedule_id,
    )
    if not can_edit_consultant_course(request.user, sched):
        messages.error(request, "You do not have permission to dismiss this patient from the queue.")
        return _consultant_redirect_with_state(request)

    sched.consultant_queue_hidden = True
    sched.consultant_queue_hidden_by = request.user
    sched.consultant_queue_hidden_at = timezone.now()
    sched.save(update_fields=['consultant_queue_hidden', 'consultant_queue_hidden_by', 'consultant_queue_hidden_at', 'updated_at'])

    AuditLog.objects.create(
        user=request.user,
        action="CONSULTANT_QUEUE_HIDE",
        mr_no=str(sched.patient.mr_no),
        details=f"Hidden started course #{sched.id} ({sched.patient.pt_name}) from Consultant dashboard queue.",
        ip_address=request.META.get('REMOTE_ADDR'),
    )
    messages.success(request, f"Acknowledged & hidden {sched.patient.pt_name} (MR: {sched.patient.mr_no}) from dashboard queue.")
    return _consultant_redirect_with_state(request)


@login_required
def consultant_group_respond_view(request, membership_id):
    """Allows a Consultant to Accept or Decline a pending Consultant Group invitation."""
    if request.method != 'POST':
        return redirect('dashboard')

    membership = get_object_or_404(
        ConsultantGroupMembership.objects.select_related('group'),
        id=membership_id,
        user=request.user,
    )
    decision = request.POST.get('decision', '').strip().lower()
    if decision == 'accept':
        membership.status = ConsultantGroupMembership.STATUS_ACCEPTED
        membership.responded_at = timezone.now()
        membership.save(update_fields=['status', 'responded_at'])
        AuditLog.objects.create(
            user=request.user,
            action="CONSULTANT_GROUP_ACCEPT",
            details=f"[{_user_role_label(request.user)}] {format_user_display_name(request.user)} accepted membership invite in group '{membership.group.name}'.",
            ip_address=request.META.get('REMOTE_ADDR'),
        )
        messages.success(request, f"Accepted group invitation for '{membership.group.name}'. You can now select it from your dashboard.")
        return redirect(f"{redirect('dashboard').url}?group={membership.group_id}")
    elif decision == 'decline':
        membership.status = ConsultantGroupMembership.STATUS_DECLINED
        membership.responded_at = timezone.now()
        membership.save(update_fields=['status', 'responded_at'])
        AuditLog.objects.create(
            user=request.user,
            action="CONSULTANT_GROUP_DECLINE",
            details=f"[{_user_role_label(request.user)}] {format_user_display_name(request.user)} declined membership invite in group '{membership.group.name}'.",
            ip_address=request.META.get('REMOTE_ADDR'),
        )
        messages.info(request, f"Declined invitation for '{membership.group.name}'.")
    return redirect('dashboard')


def _invite_members_to_group(grp, actor, user_ids):
    """Creates Pending invitations for selected Consultant/Resident database users."""
    invited = []
    seen_ids = set()
    for uid in (user_ids or []):
        if not uid:
            continue
        try:
            uid_int = int(uid)
        except (TypeError, ValueError):
            continue
        if uid_int in seen_ids or uid_int == actor.id:
            continue
        seen_ids.add(uid_int)
        u = User.objects.filter(id=uid_int, is_active=True).select_related('profile', 'profile__role').first()
        if not u:
            continue
        mem, created = ConsultantGroupMembership.objects.get_or_create(
            group=grp,
            user=u,
            defaults={
                'status': ConsultantGroupMembership.STATUS_PENDING,
                'invited_by': actor,
            },
        )
        if not created:
            if mem.status == ConsultantGroupMembership.STATUS_DECLINED:
                mem.status = ConsultantGroupMembership.STATUS_PENDING
                mem.invited_by = actor
                mem.invited_at = timezone.now()
                mem.responded_at = None
                mem.save(update_fields=['status', 'invited_by', 'invited_at', 'responded_at'])
            else:
                continue
        invited.append(f"{format_user_display_name(u)} ({_user_role_label(u)})")
    return invited


def _can_manage_clinical_group(user, grp) -> bool:
    if is_admin_only(user):
        return True
    if not is_consultant_user(user):
        return False
    if grp.created_by_id == user.id:
        return True
    return ConsultantGroupMembership.objects.filter(
        group=grp,
        user=user,
        status=ConsultantGroupMembership.STATUS_ACCEPTED,
    ).exists()


def _attach_residents_to_group(grp, actor, user_ids=None, raw_names=''):
    added = []
    existing_names = {
        r.resident_name.strip().lower()
        for r in ConsultantGroupResident.objects.filter(group=grp)
    }
    existing_user_ids = set(
        ConsultantGroupResident.objects.filter(group=grp, user__isnull=False).values_list('user_id', flat=True)
    )

    for uid in (user_ids or []):
        if not uid:
            continue
        u = User.objects.filter(id=uid, is_active=True).first()
        if not u or u.id in existing_user_ids:
            continue
        disp = format_user_display_name(u)
        if disp.lower() in existing_names:
            continue
        ConsultantGroupResident.objects.create(
            group=grp,
            user=u,
            resident_name=disp,
            added_by=actor,
        )
        existing_user_ids.add(u.id)
        existing_names.add(disp.lower())
        added.append(disp)

    if raw_names:
        for part in re.split(r'[,;\n]+', raw_names):
            name_clean = part.strip()
            if not name_clean or name_clean.lower() in existing_names:
                continue
            ConsultantGroupResident.objects.create(
                group=grp,
                resident_name=name_clean,
                added_by=actor,
            )
            existing_names.add(name_clean.lower())
            added.append(name_clean)
    return added


@login_required
def consultant_clinical_group_create_view(request):
    """Allows a Consultant (or Admin) to create a Clinical Group directly from the Dashboard."""
    if request.method != 'POST':
        return redirect('dashboard')
    if not (is_consultant_user(request.user) or is_admin_only(request.user)):
        messages.error(request, "Only Consultants or Administrators can create clinical groups.")
        return redirect('dashboard')

    name = request.POST.get('name', '').strip()
    description = request.POST.get('description', '').strip()
    if not name:
        messages.error(request, "Group Name is required.")
        return _consultant_redirect_with_state(request)

    if ConsultantGroup.objects.filter(name__iexact=name).exists():
        messages.error(request, f"A group named '{name}' already exists.")
        return _consultant_redirect_with_state(request)

    grp = ConsultantGroup.objects.create(
        name=name,
        description=description,
        created_by=request.user,
    )
    ConsultantGroupMembership.objects.create(
        group=grp,
        user=request.user,
        status=ConsultantGroupMembership.STATUS_ACCEPTED,
        invited_by=request.user,
        responded_at=timezone.now(),
    )

    member_user_ids = (
        request.POST.getlist('consultant_user_ids')
        + request.POST.getlist('resident_user_ids')
    )
    invited_members = _invite_members_to_group(grp, request.user, member_user_ids)

    resident_names = request.POST.get('resident_names', '').strip()
    if resident_names:
        _attach_residents_to_group(grp, request.user, user_ids=[], raw_names=resident_names)

    AuditLog.objects.create(
        user=request.user,
        action="CLINICAL_GROUP_CREATE",
        details=(
            f"[{_user_role_label(request.user)}] {format_user_display_name(request.user)} created clinical group '{grp.name}'. "
            f"Invited: {', '.join(invited_members) if invited_members else 'None'}."
        ),
        ip_address=request.META.get('REMOTE_ADDR'),
    )
    messages.success(
        request,
        f"Created Clinical Group '{grp.name}'"
        + (f" and invited {', '.join(invited_members)}." if invited_members else ".")
    )
    return redirect(f"{redirect('dashboard').url}?group={grp.id}")


@login_required
def consultant_group_members_add_view(request, group_id):
    """Multi-select invites Consultants and Residents from DB to a Clinical Group."""
    if request.method != 'POST':
        return redirect('dashboard')

    grp = get_object_or_404(ConsultantGroup, id=group_id, is_active=True)
    if not _can_manage_clinical_group(request.user, grp):
        messages.error(request, "You do not have permission to add members to this group.")
        return _consultant_redirect_with_state(request)

    user_ids = (
        request.POST.getlist('consultant_user_ids')
        + request.POST.getlist('resident_user_ids')
        + request.POST.getlist('user_ids')
    )
    invited = _invite_members_to_group(grp, request.user, user_ids)
    if invited:
        AuditLog.objects.create(
            user=request.user,
            action="CLINICAL_GROUP_INVITE_MEMBER",
            details=f"[{_user_role_label(request.user)}] Invited {', '.join(invited)} to clinical group '{grp.name}'.",
            ip_address=request.META.get('REMOTE_ADDR'),
        )
        messages.success(request, f"Sent group invite to {', '.join(invited)} for '{grp.name}'.")
    else:
        messages.warning(request, "Select one or more Consultants or Residents to invite (new members only).")
    return _consultant_redirect_with_state(request)


@login_required
def consultant_group_member_remove_view(request, membership_id):
    """Removes a Consultant or Resident membership from a Clinical Group (revoking their access)."""
    if request.method != 'POST':
        return redirect('dashboard')

    membership = get_object_or_404(
        ConsultantGroupMembership.objects.select_related('group', 'user', 'user__profile', 'user__profile__role'),
        id=membership_id,
    )
    grp = membership.group
    if not _can_manage_clinical_group(request.user, grp):
        messages.error(request, "You do not have permission to remove members from this group.")
        return _consultant_redirect_with_state(request)

    if membership.user_id == grp.created_by_id and not is_admin_only(request.user):
        messages.warning(request, "Group creator cannot be removed; delete the group instead if no longer needed.")
        return _consultant_redirect_with_state(request)

    target_label = f"{format_user_display_name(membership.user)} ({_user_role_label(membership.user)})"
    g_name = grp.name
    membership.delete()
    AuditLog.objects.create(
        user=request.user,
        action="CLINICAL_GROUP_REMOVE_MEMBER",
        details=f"[{_user_role_label(request.user)}] Removed {target_label} from clinical group '{g_name}'.",
        ip_address=request.META.get('REMOTE_ADDR'),
    )
    messages.success(request, f"Removed {target_label} from '{g_name}'.")
    return _consultant_redirect_with_state(request)


@login_required
def consultant_group_patients_assign_view(request, group_id):
    """Allows Consultants in/owning a Clinical Group (or Admin) to assign patients by MR No. or selection."""
    if request.method != 'POST':
        return redirect('dashboard')

    grp = get_object_or_404(ConsultantGroup, id=group_id, is_active=True)
    if not _can_manage_clinical_group(request.user, grp):
        messages.error(request, "You do not have permission to assign patients to this group.")
        return _consultant_redirect_with_state(request)

    mr_raw = request.POST.get('mr_numbers', '').strip()
    selected_patient_ids = request.POST.getlist('patient_ids')
    assigned_mrs = []
    not_found_mrs = []

    if mr_raw:
        for tok in [t.strip() for t in re.split(r'[\s,;]+', mr_raw) if t.strip()]:
            if not tok.isdigit():
                not_found_mrs.append(tok)
                continue
            pt = Patient.objects.filter(mr_no=int(tok)).first()
            if pt:
                pt.consultant_group = grp
                pt.save(update_fields=['consultant_group', 'updated_at'])
                assigned_mrs.append(str(pt.mr_no))
            else:
                not_found_mrs.append(tok)

    if selected_patient_ids:
        pts = list(Patient.objects.filter(id__in=selected_patient_ids))
        for pt in pts:
            pt.consultant_group = grp
            pt.save(update_fields=['consultant_group', 'updated_at'])
            if str(pt.mr_no) not in assigned_mrs:
                assigned_mrs.append(str(pt.mr_no))

    if assigned_mrs:
        AuditLog.objects.create(
            user=request.user,
            action="CONSULTANT_GROUP_ASSIGN_PATIENT",
            mr_no=','.join(assigned_mrs[:10]),
            details=f"[{_user_role_label(request.user)}] Assigned {len(assigned_mrs)} patient(s) ({', '.join(assigned_mrs)}) to clinical group '{grp.name}'.",
            ip_address=request.META.get('REMOTE_ADDR'),
        )
        messages.success(request, f"Assigned {len(assigned_mrs)} patient(s) to '{grp.name}'.")
    if not_found_mrs:
        messages.warning(request, f"MR No.(s) not found: {', '.join(not_found_mrs)}")
    if not assigned_mrs and not not_found_mrs:
        messages.warning(request, "Select patient(s) or enter MR No.(s) to assign.")
    return _consultant_redirect_with_state(request)


@login_required
def consultant_group_resident_add_view(request, group_id):
    """Adds one or more Resident names/accounts to a Clinical Group."""
    if request.method != 'POST':
        return redirect('dashboard')

    grp = get_object_or_404(ConsultantGroup, id=group_id, is_active=True)
    if not _can_manage_clinical_group(request.user, grp):
        messages.error(request, "You do not have permission to edit residents in this group.")
        return _consultant_redirect_with_state(request)

    user_ids = request.POST.getlist('resident_user_ids')
    single_uid = request.POST.get('resident_user_id')
    if single_uid:
        user_ids.append(single_uid)
    raw_names = request.POST.get('resident_name', '').strip()

    added = _attach_residents_to_group(grp, request.user, user_ids=user_ids, raw_names=raw_names)
    if added:
        AuditLog.objects.create(
            user=request.user,
            action="CLINICAL_GROUP_ADD_RESIDENT",
            details=f"Added resident(s) {', '.join(added)} to group '{grp.name}'.",
            ip_address=request.META.get('REMOTE_ADDR'),
        )
        messages.success(request, f"Added {', '.join(added)} to '{grp.name}'.")
    else:
        messages.warning(request, "Select a resident or enter a new resident name to add.")
    return _consultant_redirect_with_state(request)


@login_required
def consultant_group_resident_remove_view(request, resident_id):
    """Removes a Resident entry from a Clinical Group."""
    if request.method != 'POST':
        return redirect('dashboard')

    res_entry = get_object_or_404(ConsultantGroupResident.objects.select_related('group'), id=resident_id)
    grp = res_entry.group
    if not _can_manage_clinical_group(request.user, grp):
        messages.error(request, "You do not have permission to remove residents from this group.")
        return _consultant_redirect_with_state(request)

    r_name = res_entry.resident_name
    g_name = grp.name
    res_entry.delete()
    AuditLog.objects.create(
        user=request.user,
        action="CLINICAL_GROUP_REMOVE_RESIDENT",
        details=f"Removed resident '{r_name}' from group '{g_name}'.",
        ip_address=request.META.get('REMOTE_ADDR'),
    )
    messages.success(request, f"Removed '{r_name}' from '{g_name}'.")
    return _consultant_redirect_with_state(request)


@login_required
def consultant_clinical_group_delete_view(request, group_id):
    """Allows the creating Consultant (or Admin) to delete their clinical group."""
    if request.method != 'POST':
        return redirect('dashboard')

    grp = get_object_or_404(ConsultantGroup, id=group_id)
    if not (is_admin_only(request.user) or (is_consultant_user(request.user) and grp.created_by_id == request.user.id)):
        messages.error(request, "Only the group creator or an Administrator can delete this group.")
        return _consultant_redirect_with_state(request)

    g_name = grp.name
    Patient.objects.filter(consultant_group=grp).update(consultant_group=None)
    grp.delete()
    AuditLog.objects.create(
        user=request.user,
        action="CLINICAL_GROUP_DELETE",
        details=f"Deleted clinical group '{g_name}'.",
        ip_address=request.META.get('REMOTE_ADDR'),
    )
    messages.success(request, f"Deleted Clinical Group '{g_name}'.")
    return redirect('dashboard')


@login_required
def consultant_groups_manage_view(request):
    """
    Admin-only hub to create Consultant Groups, invite Consultant users (requiring acceptance),
    and assign/remove specific patients to each Group.
    """
    if not is_admin_only(request.user):
        messages.error(request, "Access restricted. Only Administrators can manage Consultant Groups.")
        return redirect('dashboard')

    if request.method == 'POST':
        action = request.POST.get('action', '').strip()

        if action == 'create_group':
            name = request.POST.get('name', '').strip()
            description = request.POST.get('description', '').strip()
            if not name:
                messages.error(request, "Group Name is required.")
            elif ConsultantGroup.objects.filter(name__iexact=name).exists():
                messages.error(request, f"Group '{name}' already exists.")
            else:
                grp = ConsultantGroup.objects.create(
                    name=name,
                    description=description,
                    created_by=request.user,
                )
                AuditLog.objects.create(
                    user=request.user,
                    action="CONSULTANT_GROUP_CREATE",
                    details=f"Created Consultant Group '{grp.name}'.",
                    ip_address=request.META.get('REMOTE_ADDR'),
                )
                messages.success(request, f"Created Consultant Group '{grp.name}'.")
            return redirect('consultant_groups_manage')

        elif action == 'rename_group':
            grp = get_object_or_404(ConsultantGroup, id=request.POST.get('group_id'))
            new_name = request.POST.get('name', '').strip()
            new_desc = request.POST.get('description', '').strip()
            if not new_name:
                messages.error(request, "Group Name cannot be empty.")
            elif ConsultantGroup.objects.filter(name__iexact=new_name).exclude(id=grp.id).exists():
                messages.error(request, f"Another group named '{new_name}' already exists.")
            else:
                grp.name = new_name
                grp.description = new_desc
                grp.save(update_fields=['name', 'description'])
                messages.success(request, f"Updated Group '{grp.name}'.")
            return redirect('consultant_groups_manage')

        elif action == 'toggle_group':
            grp = get_object_or_404(ConsultantGroup, id=request.POST.get('group_id'))
            grp.is_active = not grp.is_active
            grp.save(update_fields=['is_active'])
            state = "activated" if grp.is_active else "deactivated"
            messages.success(request, f"Group '{grp.name}' {state}.")
            return redirect('consultant_groups_manage')

        elif action == 'delete_group':
            grp = get_object_or_404(ConsultantGroup, id=request.POST.get('group_id'))
            grp_name = grp.name
            Patient.objects.filter(consultant_group=grp).update(consultant_group=None)
            grp.delete()
            AuditLog.objects.create(
                user=request.user,
                action="CONSULTANT_GROUP_DELETE",
                details=f"Deleted Consultant Group '{grp_name}'.",
                ip_address=request.META.get('REMOTE_ADDR'),
            )
            messages.success(request, f"Deleted Consultant Group '{grp_name}'.")
            return redirect('consultant_groups_manage')

        elif action == 'invite_member':
            grp = get_object_or_404(ConsultantGroup, id=request.POST.get('group_id'))
            user_ids = request.POST.getlist('user_ids') or ([request.POST.get('user_id')] if request.POST.get('user_id') else [])
            invited_names = []
            for uid in user_ids:
                u = User.objects.filter(id=uid, is_active=True).first()
                if not u:
                    continue
                membership, created = ConsultantGroupMembership.objects.get_or_create(
                    group=grp,
                    user=u,
                    defaults={'status': ConsultantGroupMembership.STATUS_PENDING, 'invited_by': request.user},
                )
                if not created:
                    membership.status = ConsultantGroupMembership.STATUS_PENDING
                    membership.invited_by = request.user
                    membership.invited_at = timezone.now()
                    membership.responded_at = None
                    membership.save(update_fields=['status', 'invited_by', 'invited_at', 'responded_at'])
                invited_names.append(format_user_display_name(u))
            if invited_names:
                AuditLog.objects.create(
                    user=request.user,
                    action="CONSULTANT_GROUP_INVITE",
                    details=f"Invited {', '.join(invited_names)} to Group '{grp.name}'.",
                    ip_address=request.META.get('REMOTE_ADDR'),
                )
                messages.success(request, f"Sent pending group invite to {', '.join(invited_names)} for '{grp.name}'.")
            else:
                messages.warning(request, "Please select at least one Consultant user to invite.")
            return redirect('consultant_groups_manage')

        elif action == 'remove_member':
            membership = get_object_or_404(ConsultantGroupMembership, id=request.POST.get('membership_id'))
            u_name = format_user_display_name(membership.user)
            g_name = membership.group.name
            membership.delete()
            messages.success(request, f"Removed {u_name} from '{g_name}'.")
            return redirect('consultant_groups_manage')

        elif action == 'assign_patients':
            grp = get_object_or_404(ConsultantGroup, id=request.POST.get('group_id'))
            mr_raw = request.POST.get('mr_numbers', '').strip()
            selected_patient_ids = request.POST.getlist('patient_ids')

            assigned_count = 0
            not_found_mrs = []
            if mr_raw:
                tokens = [t.strip() for t in re.split(r'[\s,;]+', mr_raw) if t.strip()]
                for tok in tokens:
                    if not tok.isdigit():
                        not_found_mrs.append(tok)
                        continue
                    pt = Patient.objects.filter(mr_no=int(tok)).first()
                    if pt:
                        pt.consultant_group = grp
                        pt.save(update_fields=['consultant_group', 'updated_at'])
                        assigned_count += 1
                    else:
                        not_found_mrs.append(tok)

            if selected_patient_ids:
                updated = Patient.objects.filter(id__in=selected_patient_ids).update(consultant_group=grp)
                assigned_count += updated

            if assigned_count:
                AuditLog.objects.create(
                    user=request.user,
                    action="CONSULTANT_GROUP_ASSIGN_PATIENT",
                    details=f"Assigned {assigned_count} patient(s) to Group '{grp.name}'.",
                    ip_address=request.META.get('REMOTE_ADDR'),
                )
                messages.success(request, f"Assigned {assigned_count} patient(s) to '{grp.name}'.")
            if not_found_mrs:
                messages.warning(request, f"MR No.(s) not found: {', '.join(not_found_mrs)}")
            if not assigned_count and not not_found_mrs:
                messages.warning(request, "Enter MR number(s) or select patient(s) to assign.")
            return redirect('consultant_groups_manage')

        elif action == 'unassign_patient':
            pt = get_object_or_404(Patient, id=request.POST.get('patient_id'))
            pt.consultant_group = None
            pt.save(update_fields=['consultant_group', 'updated_at'])
            messages.success(request, f"Removed {pt.pt_name} (MR: {pt.mr_no}) from its Consultant Group.")
            return redirect('consultant_groups_manage')

    groups = list(
        ConsultantGroup.objects.prefetch_related(
            'memberships__user__profile',
            'assigned_patients__primary_consultant',
        ).order_by('name')
    )
    consultant_users = list(
        User.objects.filter(
            is_active=True,
            profile__is_approved=True,
        ).filter(
            Q(profile__role__role_id=3) |
            Q(profile__role__role_name__icontains='consultant') |
            Q(profile__role__role_name__icontains='faculty')
        ).select_related('profile', 'profile__role').order_by('first_name', 'username')
    )
    two_months_ago = get_months_ago(timezone.localdate(), months=2)
    recent_sim_patients = list(
        Patient.objects.filter(
            is_hidden_from_dashboard=False,
            schedules__treatment_type='Teletherapy',
            schedules__date_of_sim__gte=two_months_ago,
        ).distinct().select_related('primary_consultant', 'consultant_group').order_by('-created_at')[:150]
    )

    return render(request, 'core/consultant_groups.html', {
        'groups': groups,
        'consultant_users': consultant_users,
        'recent_sim_patients': recent_sim_patients,
        'two_months_ago': two_months_ago,
    })
