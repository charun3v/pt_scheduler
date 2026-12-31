"""Shared helpers for approving Emergency / Vacant slot requests into either
the Emergency/Vacant slot list or directly into a Regular schedule slot.
"""

from datetime import date
from django.utils import timezone

from apps.core.models import AuditLog, format_user_display_name


def process_emergency_slot_approval(
    sched,
    approver,
    ip_addr,
    approval_target="emergency",
    slot_category=None,
    intended_date=None,
    mach_obj=None,
    shift_obj=None,
    jr_resident_val=None,
    reason=None,
    extra_notes="",
    apply_date=True,
    apply_machine=True,
    apply_shift=True,
    was_already_emergency=False,
    audit_action_override=None,
):
    """Apply Admin/SubAdmin approval for a pending or direct emergency request.

    approval_target:
      - 'emergency': Remove patient from regular list (`date_of_start = None`) and place
        in the Emergency / Vacant slot list preserving the requested category unless
        explicitly overridden by `slot_category`.
      - 'regular': Keep patient out of the Emergency list (`is_emergency_slot = False`)
        and reschedule them directly onto the chosen Regular slot (`date_of_start`,
        `machine`, `shift`) without quota restrictions.

    Returns `(success: bool, error_message: str | None, meta: dict)`.
    """
    target = (approval_target or "emergency").strip().lower()
    if target not in ("emergency", "regular"):
        target = "emergency"

    approver_name = format_user_display_name(approver)
    stamp = timezone.localtime().strftime("%d-%b-%Y %H:%M:%S")
    req_by = (
        format_user_display_name(sched.emergency_requested_by)
        if sched.emergency_requested_by
        else "Direct"
    )
    req_at_str = (
        timezone.localtime(sched.emergency_requested_at).strftime("%d-%b-%Y %H:%M:%S")
        if sched.emergency_requested_at
        else "-"
    )

    if target == "regular":
        final_date = (
            intended_date
            if apply_date
            else (sched.emergency_requested_date or sched.date_of_start)
        )
        if not final_date:
            return (
                False,
                "Please select a Date before approving into a Regular slot.",
                {},
            )

        prev_date = sched.date_of_start
        prev_mach_name = sched.machine.name if sched.machine else "Unassigned"
        prev_shift_name = sched.shift.name if sched.shift else "Unassigned"

        if not sched.original_scheduled_date and sched.date_of_start:
            sched.original_scheduled_date = sched.date_of_start

        final_machine = (
            mach_obj
            if apply_machine
            else (
                sched.emergency_requested_machine
                if sched.emergency_requested_machine_id is not None
                else sched.machine
            )
        )
        final_shift = (
            shift_obj
            if apply_shift
            else (
                sched.emergency_requested_shift
                if sched.emergency_requested_shift_id is not None
                else sched.shift
            )
        )
        resolved_jr = jr_resident_val or sched.emergency_requested_jr_resident
        if resolved_jr:
            sched.jr_resident = resolved_jr

        sched.date_of_start = final_date
        sched.machine = final_machine
        sched.shift = final_shift
        sched.is_emergency_slot = False
        sched.status = "Scheduled"
        sched.slot_category = None
        sched.emergency_reason = None
        sched.intended_start_date = None
        sched.emergency_request_status = "Approved"
        sched.emergency_approved_by = approver
        sched.emergency_approved_at = timezone.now()
        sched.emergency_rejection_reason = ""

        prev_date_str = prev_date.strftime("%d-%b-%Y") if prev_date else "Unscheduled"
        new_date_str = final_date.strftime("%d-%b-%Y")
        new_mach_name = final_machine.name if final_machine else "Unassigned"
        new_shift_name = final_shift.name if final_shift else "Unassigned"

        log_line = (
            f"[{stamp}] Emergency/Vacant request APPROVED FOR REGULAR SLOT by {approver_name} "
            f"(Requested by: {req_by} on {req_at_str}). Rescheduled from {prev_date_str} "
            f"({prev_mach_name}, Shift: {prev_shift_name}) to {new_date_str} "
            f"({new_mach_name}, Shift: {new_shift_name})."
        )
        combined_notes = []
        if sched.emergency_request_notes:
            combined_notes.append(f"Request Notes: {sched.emergency_request_notes}")
        if extra_notes:
            combined_notes.append(f"Notes: {extra_notes}")
        if combined_notes:
            log_line = f"{log_line} {' | '.join(combined_notes)}"
        sched.notes = f"{sched.notes}\n{log_line}".strip() if sched.notes else log_line
        sched.save()

        AuditLog.objects.create(
            user=approver,
            action="EMERGENCY_APPROVED_REGULAR_SLOT",
            mr_no=str(sched.patient.mr_no),
            details=(
                f"[{stamp}] Approved request FOR REGULAR SLOT by {approver_name} "
                f"(Requested by: {req_by} on {req_at_str}) for {sched.patient.pt_name} "
                f"(MR: {sched.patient.mr_no}). Rescheduled from {prev_date_str} "
                f"({prev_mach_name}, Shift: {prev_shift_name}) to {new_date_str} "
                f"({new_mach_name}, Shift: {new_shift_name}) without quota restriction."
            ),
            ip_address=ip_addr,
        )
        return (
            True,
            None,
            {
                "approval_target": "regular",
                "new_date": final_date,
                "machine_name": new_mach_name,
                "shift_name": new_shift_name,
            },
        )

    # Default branch: 'emergency' — transfer to Emergency / Vacant slot list
    if not sched.original_scheduled_date:
        sched.original_scheduled_date = sched.date_of_start

    slot_cat = slot_category or sched.emergency_requested_category or sched.slot_category or "Emergency"
    if slot_cat not in ("Emergency", "Vacant"):
        slot_cat = "Emergency"

    final_date = (
        intended_date
        if apply_date
        else (sched.emergency_requested_date or sched.intended_start_date or date.today())
    )
    final_machine = (
        mach_obj
        if apply_machine
        else (
            sched.emergency_requested_machine
            if sched.emergency_requested_machine_id is not None
            else sched.machine
        )
    )
    final_shift = (
        shift_obj
        if apply_shift
        else (
            sched.emergency_requested_shift
            if sched.emergency_requested_shift_id is not None
            else sched.shift
        )
    )
    raw_reason = reason if reason is not None else (
        sched.emergency_requested_reason or sched.emergency_reason or "Emergency clinical indication"
    )
    final_reason = raw_reason if slot_cat == "Emergency" else ""

    sched.slot_category = slot_cat
    sched.emergency_reason = final_reason
    sched.intended_start_date = final_date
    sched.machine = final_machine
    sched.shift = final_shift
    resolved_jr = jr_resident_val or sched.emergency_requested_jr_resident
    if resolved_jr:
        sched.jr_resident = resolved_jr

    sched.is_emergency_slot = True
    sched.status = slot_cat
    # Clear date_of_start so the approved patient is removed from the regular schedule list
    sched.date_of_start = None
    sched.emergency_request_status = "Approved"
    sched.emergency_approved_by = approver
    sched.emergency_approved_at = timezone.now()
    sched.emergency_rejection_reason = ""

    log_line = (
        f"[{stamp}] {slot_cat} slot APPROVED by {approver_name} (Requested by: {req_by} on {req_at_str}, "
        f"Reason: {final_reason or 'None'}, Intended Start: {final_date or 'TBD'}, "
        f"Machine: {final_machine.name if final_machine else 'Unassigned'}, "
        f"Shift: {final_shift.name if final_shift else 'Unassigned'})."
    )
    combined_notes = []
    if sched.emergency_request_notes:
        combined_notes.append(f"Request Notes: {sched.emergency_request_notes}")
    if extra_notes:
        combined_notes.append(f"Notes: {extra_notes}")
    if combined_notes:
        log_line = f"{log_line} {' | '.join(combined_notes)}"
    sched.notes = f"{sched.notes}\n{log_line}".strip() if sched.notes else log_line
    sched.save()

    if audit_action_override:
        audit_action = audit_action_override
    elif was_already_emergency:
        audit_action = "EMERGENCY_SLOT_UPDATE"
    else:
        audit_action = "EMERGENCY_SLOT_APPROVED"

    AuditLog.objects.create(
        user=approver,
        action=audit_action,
        mr_no=str(sched.patient.mr_no),
        details=(
            f"[{stamp}] Approved {slot_cat} slot by {approver_name} (Requested by: {req_by} on {req_at_str}) "
            f"for {sched.patient.pt_name} (MR: {sched.patient.mr_no}). "
            f"Removed from main list and moved to Emergency/Vacant list "
            f"(Machine: {final_machine.name if final_machine else 'Unassigned'}, Intended Start: {final_date or 'TBD'}, "
            f"Reason: {final_reason or 'None'})."
        ),
        ip_address=ip_addr,
    )
    return (
        True,
        None,
        {
            "approval_target": "emergency",
            "slot_category": slot_cat,
            "new_date": final_date,
            "machine_name": final_machine.name if final_machine else "Unassigned",
            "shift_name": final_shift.name if final_shift else "Unassigned",
        },
    )


def undo_emergency_slot_approval(sched, actor, ip_addr):
    """Undo an approved Emergency/Vacant slot (allowed only within 24 hours of approval)
    and return it to the Pending Emergency / Vacant Slot Requests queue above.

    Returns `(success: bool, error_message: str | None)`.
    """
    if not sched.is_emergency_slot:
        return False, "Only approved Emergency / Vacant slots can be undone."

    if not sched.can_undo_emergency_approval:
        return False, "Undo is only allowed within 24 hours of Emergency / Vacant slot approval."

    prev_cat = sched.slot_category or "Emergency"
    prev_date = sched.intended_start_date
    prev_machine = sched.machine
    prev_shift = sched.shift

    # Populate pending request fields so the row reappears cleanly in Pending Requests above
    sched.emergency_requested_category = prev_cat if prev_cat in ("Emergency", "Vacant") else (
        sched.emergency_requested_category or "Emergency"
    )
    sched.emergency_requested_date = prev_date or sched.emergency_requested_date
    sched.emergency_requested_reason = sched.emergency_reason or sched.emergency_requested_reason or ""
    if prev_machine is not None:
        sched.emergency_requested_machine = prev_machine
    if prev_shift is not None:
        sched.emergency_requested_shift = prev_shift
    if not sched.emergency_requested_by:
        sched.emergency_requested_by = sched.emergency_approved_by or actor
    if not sched.emergency_requested_at:
        sched.emergency_requested_at = timezone.now()

    sched.is_emergency_slot = False
    sched.emergency_request_status = "Pending"
    sched.emergency_approved_by = None
    sched.emergency_approved_at = None
    sched.emergency_rejection_reason = ""
    sched.slot_category = None
    sched.emergency_reason = None
    sched.intended_start_date = None

    if sched.original_scheduled_date:
        sched.date_of_start = sched.original_scheduled_date
        sched.status = "Scheduled"
    else:
        sched.date_of_start = None
        sched.status = "Pending"

    stamp = timezone.localtime().strftime("%d-%b-%Y %H:%M:%S")
    actor_name = format_user_display_name(actor)
    log_line = (
        f"[{stamp}] {prev_cat} slot approval UNDONE by {actor_name} "
        f"(returned to Pending Requests; restored start date: "
        f"{sched.date_of_start.strftime('%d-%b-%Y') if sched.date_of_start else 'Pending'})."
    )
    sched.notes = f"{sched.notes}\n{log_line}".strip() if sched.notes else log_line
    sched.save()

    AuditLog.objects.create(
        user=actor,
        action="EMERGENCY_APPROVAL_UNDONE",
        mr_no=str(sched.patient.mr_no),
        details=(
            f"[{stamp}] Undid {prev_cat} approval by {actor_name} for {sched.patient.pt_name} "
            f"(MR: {sched.patient.mr_no}) within 24h window and moved back to Pending Requests queue."
        ),
        ip_address=ip_addr,
    )
    return True, None
