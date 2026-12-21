import csv
import os
from datetime import datetime

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect
from django.utils import timezone

from apps.core.io_utils import (
    build_two_sheet_excel,
    clean_decimal_val,
    clean_int_val,
    clean_phone_str,
    get_row_val,
    map_header_indices,
    norm_unit_str,
    parse_date_cell,
    read_tabular_upload,
)
from apps.core.models import AuditLog, Consultant
from apps.core.permissions import is_admin_only
from apps.patients.models import Patient
from apps.scheduler.models import (
    BrachyAnesthesia,
    BrachyApplicator,
    BrachytherapyAppointment,
    Machine,
    TreatmentCompletionStatus,
    TreatmentIntent,
    TreatmentSchedule,
)


BRACHY_EXPORT_HEADERS = [
    'MR_No', 'Pt_name', 'Age', 'Sex', 'Diagnosis', 'Site_of_treatment',
    'Phone_no', 'Unit', 'Primary Consultant', 'RT_No', 'Intent',
    'Machine', 'Course_Tag', 'Applicator_Type', 'Anesthesia_Type',
    'Application_No', 'Appointment_Date', 'Dose_planned', 'No_of_fractions',
    'Fractions_Treated', 'Status', 'Completion_Status', 'Jr_Resident', 'Remarks'
]


def process_brachytherapy_import(file_obj, filename, current_user):
    """
    Parses and imports Brachytherapy patient, course (TreatmentSchedule), and session
    (BrachytherapyAppointment) records from Excel (.xlsx) or CSV (.csv).

    De-duplication & Multi-course support:
      - Patients are de-duplicated by MR_No. Empty/missing demographics are populated without overwriting non-empty values.
      - Multiple Brachytherapy courses for the same MR_No are supported via Course_Tag or distinct (Applicator/Site/Intent) attributes.
      - Multiple applications/fractions within the same course are grouped under the same Brachytherapy TreatmentSchedule.
      - BrachytherapyAppointments are de-duplicated by (schedule, appointment_date, fraction_number) or (patient, appointment_date, fraction_number).
    """
    empty_stats = {
        'total_rows': 0,
        'patients_created': 0,
        'patients_updated': 0,
        'schedules_created': 0,
        'schedules_updated': 0,
        'schedules_skipped': 0,
        'appointments_created': 0,
        'appointments_updated': 0,
        'appointments_skipped': 0,
    }

    raw_headers, data_rows, err = read_tabular_upload(
        file_obj, filename, preferred_sheets=['Brachytherapy Data', 'Brachytherapy']
    )
    if err:
        return empty_stats, [{'row': 1, 'mr_no': '-', 'error': err}]

    header_aliases = {
        'mr_no': ['mr_no', 'mrno', 'mr_num', 'mr_number', 'hospital_mr_no', 'hospital_mr_number', 'mr'],
        'pt_name': ['pt_name', 'patient_name', 'patientname', 'name'],
        'age': ['age'],
        'sex': ['sex', 'gender'],
        'diagnosis': ['diagnosis', 'diag'],
        'site_of_treatment': ['site_of_treatment', 'site_of__treatment', 'site', 'treatment_site'],
        'phone_no': ['phone_no', 'phoneno', 'phone', 'mobile', 'contact_no'],
        'unit': ['unit', 'clinical_unit'],
        'primary_consultant': ['primary_consultant', 'consultant', 'doctor', 'primary_doctor'],
        'rt_no': ['rt_no', 'rtno', 'rt_number'],
        'intent': ['intent', 'treatment_intent'],
        'machine': ['machine', 'machine_name', 'brachy_machine'],
        'course_tag': ['course_tag', 'course', 'course_name', 'course_id'],
        'applicator_type': ['applicator_type', 'applicator', 'brachy_applicator', 'procedure'],
        'anesthesia_type': ['anesthesia_type', 'anaesthesia_type', 'anesthesia', 'anaesthesia'],
        'application_no': ['application_no', 'app_no', 'fraction_number', 'fraction_no', 'session_no', 'application'],
        'appointment_date': ['appointment_date', 'appt_date', 'date_of_application', 'application_date', 'date_of_start', 'date', 'procedure_date'],
        'dose_planned': ['dose_planned', 'dose', 'total_dose'],
        'no_of_fractions': ['no_of_fractions', 'fractions', 'fractions_planned', 'total_applications'],
        'fractions_treated': ['fractions_treated', 'fractions_delivered', 'fx_treated'],
        'status': ['status', 'appointment_status', 'schedule_status'],
        'completion_status': ['completion_status', 'actual_treatment_status', 'outcome'],
        'jr_resident': ['jr_resident', 'resident', 'junior_resident'],
        'remarks': ['remarks', 'notes', 'comment', 'comments'],
    }

    col_index_map = map_header_indices(raw_headers, header_aliases)
    if 'mr_no' not in col_index_map:
        return empty_stats, [{
            'row': 1,
            'mr_no': '-',
            'error': "Required column 'MR_No' not found in file headers. Please use the Brachytherapy import template."
        }]

    # Pre-fetch lookup caches
    consultants = {c.name.lower(): c for c in Consultant.objects.all()}
    intents = {i.name.lower(): i for i in TreatmentIntent.objects.all()}
    applicators = {a.name.lower(): a for a in BrachyApplicator.objects.all()}
    anesthesias = {a.name.lower(): a for a in BrachyAnesthesia.objects.all()}
    brachy_machines_qs = Machine.objects.filter(treatment_mode='Brachytherapy')
    machines = {m.name.lower(): m for m in Machine.objects.all()}
    default_brachy_machine = brachy_machines_qs.filter(is_active=True).first() or brachy_machines_qs.first()
    comp_statuses = {c.name.lower(): c for c in TreatmentCompletionStatus.objects.all()}

    def get_or_cache_consultant(name_str):
        if not name_str:
            return None
        s = str(name_str).strip()
        if not s:
            return None
        c = consultants.get(s.lower())
        if not c:
            max_ord = Consultant.objects.count() + 1
            c = Consultant.objects.create(name=s, display_order=max_ord, is_active=True)
            consultants[s.lower()] = c
        return c

    def match_applicator(name_str):
        if not name_str:
            return None
        s = str(name_str).strip()
        if not s:
            return None
        key = s.lower()
        if key in applicators:
            return applicators[key]
        for a_name, a_obj in applicators.items():
            if key in a_name or a_name in key or key == (a_obj.applicator_type or '').lower():
                return a_obj
        # Create cleanly so imported applicator categories appear on Brachy calendar
        app_obj = BrachyApplicator.objects.create(
            name=s[:100],
            applicator_type='Others',
            display_order=BrachyApplicator.objects.count() + 1,
            is_active=True,
        )
        applicators[key] = app_obj
        return app_obj

    def match_anesthesia(name_str):
        if not name_str:
            return None
        s = str(name_str).strip()
        if not s:
            return None
        key = s.lower()
        if key in anesthesias:
            return anesthesias[key]
        for a_name, a_obj in anesthesias.items():
            if key in a_name or a_name in key:
                return a_obj
        anes_obj = BrachyAnesthesia.objects.create(
            name=s[:100],
            display_order=BrachyAnesthesia.objects.count() + 1,
            is_active=True,
        )
        anesthesias[key] = anes_obj
        return anes_obj

    def match_machine(name_str):
        if not name_str:
            return default_brachy_machine
        s = str(name_str).strip().lower()
        if s in machines:
            return machines[s]
        for m_name, m_obj in machines.items():
            if s in m_name or m_name in s or (m_obj.code and m_obj.code.lower() == s):
                return m_obj
        return default_brachy_machine

    stats = dict(empty_stats)
    stats['total_rows'] = len(data_rows)
    errors = []

    raw_mr_nos = set()
    for _, rv in data_rows:
        mv = clean_int_val(get_row_val(rv, col_index_map, 'mr_no'))
        if mv is not None:
            raw_mr_nos.add(mv)

    patients_by_mr = {p.mr_no: p for p in Patient.objects.filter(mr_no__in=raw_mr_nos)}
    brachy_schedules_by_patient_id = {}
    for s in TreatmentSchedule.objects.filter(
        patient__mr_no__in=raw_mr_nos, treatment_type='Brachytherapy'
    ).select_related('machine', 'applicator_type', 'anesthesia_type', 'intent'):
        brachy_schedules_by_patient_id.setdefault(s.patient_id, []).append(s)

    appts_by_patient_id = {}
    for ap in BrachytherapyAppointment.objects.filter(patient__mr_no__in=raw_mr_nos).select_related(
        'schedule', 'applicator_type', 'anesthesia_type', 'completion_status'
    ):
        appts_by_patient_id.setdefault(ap.patient_id, []).append(ap)

    def sync_brachy_schedule_summary(sched, app_date, app_no, no_frac, applicator_obj, anesthesia_obj, comp_obj):
        changed = False
        if app_date and (not sched.date_of_start or app_date < sched.date_of_start):
            sched.date_of_start = app_date
            changed = True
        desired_fracs = max(sched.no_of_fractions or 0, no_frac or 0, app_no or 0)
        if desired_fracs and sched.no_of_fractions != desired_fracs:
            sched.no_of_fractions = desired_fracs
            changed = True
        if applicator_obj and not sched.applicator_type:
            sched.applicator_type = applicator_obj
            changed = True
        if anesthesia_obj and not sched.anesthesia_type:
            sched.anesthesia_type = anesthesia_obj
            changed = True
        if comp_obj and not sched.actual_treatment_status:
            sched.actual_treatment_status = comp_obj
            changed = True
        if changed:
            sched.save()
        return changed

    valid_appt_statuses = {'Scheduled', 'Completed', 'Cancelled'}

    with transaction.atomic():
        for r_num, row_vals in data_rows:
            mr_no = clean_int_val(get_row_val(row_vals, col_index_map, 'mr_no'))
            if mr_no is None:
                errors.append({'row': r_num, 'mr_no': str(get_row_val(row_vals, col_index_map, 'mr_no') or '-'), 'error': 'Invalid or missing MR_No.'})
                continue

            matching_course = None
            matching_appt = None
            sched_created_now = None
            try:
                pt_name_raw = get_row_val(row_vals, col_index_map, 'pt_name')
                age_val = clean_int_val(get_row_val(row_vals, col_index_map, 'age'))
                sex_raw = get_row_val(row_vals, col_index_map, 'sex')
                diag_raw = get_row_val(row_vals, col_index_map, 'diagnosis')
                site_raw = get_row_val(row_vals, col_index_map, 'site_of_treatment')
                phone_raw = clean_phone_str(get_row_val(row_vals, col_index_map, 'phone_no'))
                unit_raw = norm_unit_str(get_row_val(row_vals, col_index_map, 'unit'))
                cons_raw = get_row_val(row_vals, col_index_map, 'primary_consultant')
                rt_no_raw = get_row_val(row_vals, col_index_map, 'rt_no')

                sex_val = 'O'
                if sex_raw:
                    su = str(sex_raw).strip().upper()
                    if su in ('M', 'MALE'):
                        sex_val = 'M'
                    elif su in ('F', 'FEMALE'):
                        sex_val = 'F'

                cons_obj = get_or_cache_consultant(cons_raw)
                rt_no_str = str(rt_no_raw).strip() if rt_no_raw else ''
                if rt_no_str.endswith('.0'):
                    rt_no_str = rt_no_str[:-2]
                site = str(site_raw).strip() if site_raw else ''
                diag = str(diag_raw).strip() if diag_raw else ''

                pt_created_now = False
                pt_updated_now = False

                with transaction.atomic():
                    patient = patients_by_mr.get(mr_no)
                    if patient is None:
                        if not pt_name_raw:
                            raise ValueError("Patient Name (Pt_name) is required when registering a new MR_No.")
                        patient = Patient.objects.create(
                            mr_no=mr_no,
                            pt_name=str(pt_name_raw).strip(),
                            age=age_val,
                            sex=sex_val,
                            diagnosis=diag or 'Not Specified',
                            site_of_treatment=site or None,
                            phone_no=phone_raw or None,
                            unit=unit_raw,
                            primary_consultant=cons_obj,
                            rt_no=rt_no_str or None,
                            created_by=current_user if current_user and current_user.is_authenticated else None,
                        )
                        pt_created_now = True
                    else:
                        changed = False
                        if not patient.age and age_val:
                            patient.age = age_val
                            changed = True
                        if (not patient.diagnosis or patient.diagnosis == 'Not Specified') and diag:
                            patient.diagnosis = diag
                            changed = True
                        if not patient.site_of_treatment and site:
                            patient.site_of_treatment = site
                            changed = True
                        if not patient.phone_no and phone_raw:
                            patient.phone_no = phone_raw
                            changed = True
                        if not patient.primary_consultant and cons_obj:
                            patient.primary_consultant = cons_obj
                            changed = True
                        if not patient.rt_no and rt_no_str:
                            patient.rt_no = rt_no_str
                            changed = True
                        if changed:
                            patient.save()
                            pt_updated_now = True

                    # Extract Brachytherapy course & appointment fields
                    intent_raw = get_row_val(row_vals, col_index_map, 'intent')
                    mach_raw = get_row_val(row_vals, col_index_map, 'machine')
                    course_tag_raw = get_row_val(row_vals, col_index_map, 'course_tag')
                    applicator_raw = get_row_val(row_vals, col_index_map, 'applicator_type')
                    anesthesia_raw = get_row_val(row_vals, col_index_map, 'anesthesia_type')
                    app_no = clean_int_val(get_row_val(row_vals, col_index_map, 'application_no'))
                    app_date = parse_date_cell(get_row_val(row_vals, col_index_map, 'appointment_date'))
                    dose = clean_decimal_val(get_row_val(row_vals, col_index_map, 'dose_planned'))
                    no_frac = clean_int_val(get_row_val(row_vals, col_index_map, 'no_of_fractions'))
                    fx_treated = clean_int_val(get_row_val(row_vals, col_index_map, 'fractions_treated')) or 1
                    status_raw = get_row_val(row_vals, col_index_map, 'status')
                    comp_raw = get_row_val(row_vals, col_index_map, 'completion_status')
                    jr_res_raw = get_row_val(row_vals, col_index_map, 'jr_resident')
                    remarks_raw = get_row_val(row_vals, col_index_map, 'remarks')

                    intent_obj = intents.get(str(intent_raw).strip().lower()) if intent_raw else None
                    mach_obj = match_machine(mach_raw)
                    applicator_obj = match_applicator(applicator_raw)
                    anesthesia_obj = match_anesthesia(anesthesia_raw)
                    course_tag = str(course_tag_raw).strip() if course_tag_raw else ''
                    jr_res = str(jr_res_raw).strip() if jr_res_raw else ''
                    remarks = str(remarks_raw).strip() if remarks_raw else ''
                    comp_obj = comp_statuses.get(str(comp_raw).strip().lower()) if comp_raw else None

                    appt_status = 'Scheduled'
                    if status_raw:
                        s_cap = str(status_raw).strip().capitalize()
                        if s_cap in valid_appt_statuses:
                            appt_status = s_cap

                    # Match or create Brachytherapy TreatmentSchedule (multi-course capable)
                    existing_courses = brachy_schedules_by_patient_id.get(patient.id, [])
                    for ec in existing_courses:
                        ec_tag = (ec.course_tag or '').strip().lower()
                        if course_tag:
                            if ec_tag == course_tag.lower():
                                matching_course = ec
                                break
                        else:
                            # If no explicit tag, group applications into the matching Brachytherapy course
                            # unless course signature differs clearly (distinct site/applicator on App #1)
                            same_site = (ec.site_of_treatment or '').strip().lower() == (site or '').lower() or not site or not ec.site_of_treatment
                            same_app = (
                                (ec.applicator_type_id == (applicator_obj.id if applicator_obj else None))
                                or not applicator_obj or not ec.applicator_type_id
                            )
                            is_new_course_restart = (app_no == 1 and ec.date_of_start and app_date and app_date != ec.date_of_start and not (same_site and same_app))
                            if same_site and same_app and not ec_tag and not is_new_course_restart:
                                matching_course = ec
                                break

                    sched_created_now = None
                    sched_updated_now = False
                    sched_skipped_now = False

                    if matching_course is not None:
                        c_changed = False
                        if dose is not None and matching_course.dose_planned is None:
                            matching_course.dose_planned = dose
                            c_changed = True
                        if jr_res and not matching_course.jr_resident:
                            matching_course.jr_resident = jr_res
                            c_changed = True
                        if intent_obj and not matching_course.intent:
                            matching_course.intent = intent_obj
                            c_changed = True
                        if mach_obj and not matching_course.machine:
                            matching_course.machine = mach_obj
                            c_changed = True
                        if sync_brachy_schedule_summary(
                            matching_course, app_date, app_no, no_frac, applicator_obj, anesthesia_obj, comp_obj
                        ):
                            c_changed = True
                        elif c_changed:
                            matching_course.save()

                        if c_changed:
                            sched_updated_now = True
                        else:
                            sched_skipped_now = True
                    else:
                        sched_status = 'Scheduled' if app_date else 'Draft'
                        if appt_status == 'Completed':
                            sched_status = 'Completed'
                        elif appt_status == 'Cancelled':
                            sched_status = 'Cancelled'

                        sched_created_now = TreatmentSchedule.objects.create(
                            patient=patient,
                            treatment_type='Brachytherapy',
                            intent=intent_obj,
                            site_of_treatment=site or patient.site_of_treatment,
                            dose_planned=dose,
                            no_of_fractions=no_frac or (app_no or 1),
                            applicator_type=applicator_obj,
                            anesthesia_type=anesthesia_obj,
                            jr_resident=jr_res,
                            machine=mach_obj,
                            date_of_start=app_date,
                            course_tag=course_tag or None,
                            notes=remarks or None,
                            status=sched_status,
                            actual_treatment_status=comp_obj,
                            created_by=current_user if current_user and current_user.is_authenticated else None,
                        )
                        matching_course = sched_created_now

                    # Create or update BrachytherapyAppointment if appointment_date is provided
                    appt_created_now = None
                    appt_updated_now = False
                    appt_skipped_now = False

                    if app_date:
                        pt_appts = appts_by_patient_id.get(patient.id, [])
                        for existing_ap in pt_appts:
                            if existing_ap.appointment_date == app_date and existing_ap.schedule_id == matching_course.id:
                                if app_no is None or existing_ap.fraction_number == app_no:
                                    matching_appt = existing_ap
                                    break

                        if matching_appt is not None:
                            a_changed = False
                            if applicator_obj and matching_appt.applicator_type_id != applicator_obj.id:
                                matching_appt.applicator_type = applicator_obj
                                a_changed = True
                            if anesthesia_obj and matching_appt.anesthesia_type_id != anesthesia_obj.id:
                                matching_appt.anesthesia_type = anesthesia_obj
                                a_changed = True
                            if site and not matching_appt.site_of_treatment:
                                matching_appt.site_of_treatment = site
                                a_changed = True
                            if remarks and not matching_appt.remarks:
                                matching_appt.remarks = remarks
                                a_changed = True
                            if comp_obj and matching_appt.completion_status_id != comp_obj.id:
                                matching_appt.completion_status = comp_obj
                                a_changed = True
                            if status_raw and matching_appt.status != appt_status:
                                matching_appt.status = appt_status
                                a_changed = True
                            if a_changed:
                                matching_appt.save()
                                appt_updated_now = True
                            else:
                                appt_skipped_now = True
                        else:
                            if app_no is None:
                                course_appts = [a.fraction_number for a in pt_appts if a.schedule_id == matching_course.id]
                                next_frac = (max(course_appts) + 1) if course_appts else 1
                            else:
                                next_frac = app_no

                            appt_created_now = BrachytherapyAppointment.objects.create(
                                schedule=matching_course,
                                patient=patient,
                                fraction_number=next_frac,
                                appointment_date=app_date,
                                applicator_type=applicator_obj,
                                anesthesia_type=anesthesia_obj,
                                site_of_treatment=site or patient.site_of_treatment,
                                remarks=remarks or None,
                                status=appt_status,
                                completion_status=comp_obj,
                                fractions_treated=fx_treated,
                                created_by=current_user if current_user and current_user.is_authenticated else None,
                            )

                # Commit updates into in-memory caches
                if pt_created_now:
                    patients_by_mr[mr_no] = patient
                    brachy_schedules_by_patient_id[patient.id] = []
                    appts_by_patient_id[patient.id] = []
                    stats['patients_created'] += 1
                elif pt_updated_now:
                    stats['patients_updated'] += 1

                if sched_created_now is not None:
                    brachy_schedules_by_patient_id.setdefault(patient.id, []).append(sched_created_now)
                    stats['schedules_created'] += 1
                elif sched_updated_now:
                    stats['schedules_updated'] += 1
                elif sched_skipped_now:
                    stats['schedules_skipped'] += 1

                if appt_created_now is not None:
                    appts_by_patient_id.setdefault(patient.id, []).append(appt_created_now)
                    stats['appointments_created'] += 1
                elif appt_updated_now:
                    stats['appointments_updated'] += 1
                elif appt_skipped_now:
                    stats['appointments_skipped'] += 1

            except Exception as exc:
                if mr_no in patients_by_mr:
                    patients_by_mr[mr_no].refresh_from_db()
                if matching_course is not None and sched_created_now is None and matching_course.pk:
                    matching_course.refresh_from_db()
                if matching_appt is not None and matching_appt.pk:
                    matching_appt.refresh_from_db()
                errors.append({'row': r_num, 'mr_no': str(mr_no), 'error': str(exc)})

    return stats, errors


@login_required
def brachytherapy_import_view(request):
    """Brachytherapy Data Bulk Import View (Admin Only)."""
    is_ajax = (
        request.headers.get('x-requested-with') == 'XMLHttpRequest'
        or request.content_type == 'application/json'
        or request.POST.get('is_ajax') == '1'
    )

    if not is_admin_only(request.user):
        err_msg = "Access restricted. Only Administrators can import Brachytherapy data into the database."
        if is_ajax:
            return JsonResponse({'success': False, 'error': err_msg}, status=403)
        messages.error(request, err_msg)
        return redirect('dashboard')

    if request.method != 'POST':
        return redirect('brachy_calendar')

    uploaded_file = request.FILES.get('import_file')
    if not uploaded_file:
        err_msg = "Please select a valid Excel (.xlsx) or CSV (.csv) file to import."
        if is_ajax:
            return JsonResponse({'success': False, 'error': err_msg}, status=400)
        messages.error(request, err_msg)
        return redirect('brachy_calendar')

    filename = uploaded_file.name
    ext = os.path.splitext(filename)[1].lower()
    if ext not in ('.xlsx', '.xls', '.csv'):
        err_msg = f"Unsupported file format '{ext}'. Please upload an Excel (.xlsx) or CSV (.csv) file."
        if is_ajax:
            return JsonResponse({'success': False, 'error': err_msg}, status=400)
        messages.error(request, err_msg)
        return redirect('brachy_calendar')

    try:
        stats, errors = process_brachytherapy_import(uploaded_file, filename, request.user)

        AuditLog.objects.create(
            user=request.user,
            action="BRACHYTHERAPY_DATA_IMPORT",
            mr_no="BULK_IMPORT",
            details=(
                f"Imported Brachytherapy file '{filename}': "
                f"{stats['patients_created']} pts created, {stats['patients_updated']} pts updated, "
                f"{stats['schedules_created']} courses created, {stats['appointments_created']} applications created, "
                f"{stats['appointments_updated']} applications updated, {len(errors)} errors."
            ),
            ip_address=request.META.get('REMOTE_ADDR'),
        )

        msg = (
            f"Brachytherapy import completed! Processed {stats['total_rows']} rows: "
            f"{stats['patients_created']} new patients, {stats['schedules_created']} courses created, "
            f"{stats['appointments_created']} applications created, {stats['appointments_updated']} updated."
        )
        if errors:
            msg += f" Encountered {len(errors)} row warning(s)."

        if is_ajax:
            return JsonResponse({'success': True, 'message': msg, 'stats': stats, 'errors': errors})
        messages.success(request, msg)
    except Exception as exc:
        err_msg = f"Brachytherapy import failed: {str(exc)}"
        if is_ajax:
            return JsonResponse({'success': False, 'error': err_msg}, status=500)
        messages.error(request, err_msg)

    return redirect('brachy_calendar')


def generate_brachytherapy_export_excel(export_rows, d_start=None, d_end=None):
    """Generates a 2-sheet Excel (.xlsx) workbook: 'Brachytherapy Data' + 'Data Dictionary'."""
    applicators_list = ", ".join(BrachyApplicator.objects.filter(is_active=True).values_list('name', flat=True)) or "ICA, ISBT, Cylindrical, Surface Mould"
    anesthesias_list = ", ".join(BrachyAnesthesia.objects.filter(is_active=True).values_list('name', flat=True)) or "GA, Spinal, LA, Sedation, Not Required"
    machines_list = ", ".join(Machine.objects.filter(treatment_mode='Brachytherapy', is_active=True).values_list('name', flat=True)) or "Brachy Unit"
    intents_list = ", ".join(TreatmentIntent.objects.filter(is_active=True).values_list('name', flat=True)) or "Radical, Palliative, Adjuvant"

    dict_rows = [
        ["MR_No", "Integer (BigInt)", "Required", "Unique Patient Hospital / Medical Record Number used for de-duplication.", "20250016982", "Positive integer"],
        ["Pt_name", "String (255)", "Required", "Patient's Full Legal Name.", "JAYAMMA", "Text"],
        ["Age", "Integer", "Optional", "Patient Age in completed years.", "54", "0 - 120"],
        ["Sex", "Char (10)", "Required", "Biological Sex code.", "F", "M (Male), F (Female), O (Others)"],
        ["Diagnosis", "String (255)", "Optional", "Primary Oncological Diagnosis.", "CA CERVIX IIIB", "Free text"],
        ["Site_of_treatment", "String (100)", "Optional", "Anatomical Brachytherapy treatment site.", "Pelvis", "Pelvis, Head and neck, Breast, Thorax, etc."],
        ["Phone_no", "String (50)", "Optional", "Patient contact phone number.", "9876543210", "10-digit mobile / phone"],
        ["Unit", "String (50)", "Optional", "Clinical Oncology Unit.", "III", "I, II, III"],
        ["Primary Consultant", "String (150)", "Optional", "Treating Radiation Oncologist.", "Dr. Tanvir", "Consultant Lookup"],
        ["RT_No", "String (100)", "Optional", "Radiotherapy Registration Number.", "4428", "Text / Alphanumeric"],
        ["Intent", "String (100)", "Optional", "Clinical treatment intent.", "Radical", intents_list],
        ["Machine", "String (100)", "Optional", "Brachytherapy treatment unit/machine.", "Gammamed SCI", machines_list],
        ["Course_Tag", "String (100)", "Optional", "Course label to distinguish multiple Brachytherapy courses for the same MR No.", "Course 1", "Optional text tag (e.g., Course 1, Boost, Re-RT)"],
        ["Applicator_Type", "String (100)", "Optional", "Brachytherapy applicator used for the session.", "ICA", applicators_list],
        ["Anesthesia_Type", "String (100)", "Optional", "Anaesthesia requirement for the application.", "Spinal", anesthesias_list],
        ["Application_No", "Integer", "Optional", "Session / Application fraction number within the course (auto-numbered if blank).", "1", "1, 2, 3..."],
        ["Appointment_Date", "Date (YYYY-MM-DD)", "Optional", "Scheduled or delivered Brachytherapy procedure date.", "2026-11-06", "YYYY-MM-DD or DD-MM-YYYY"],
        ["Dose_planned", "Decimal (6,2)", "Optional", "Total planned Brachytherapy dose in Gy.", "21.00", "Positive decimal"],
        ["No_of_fractions", "Integer", "Optional", "Total planned Brachytherapy applications for the course.", "3", "Positive integer"],
        ["Fractions_Treated", "Integer", "Optional", "Number of fractions delivered during this session.", "1", "Positive integer (default 1)"],
        ["Status", "String (20)", "Optional", "Appointment status.", "Scheduled", "Scheduled, Completed, Cancelled"],
        ["Completion_Status", "String (100)", "Optional", "Session / treatment completion status.", "Ongoing", "Ongoing, Completed, Discontinued, Defaulted"],
        ["Jr_Resident", "String (150)", "Optional", "Assigned Junior Resident.", "Dr. Resident", "Free text"],
        ["Remarks", "String (Text)", "Optional", "Procedure notes or clinical remarks.", "Fletcher Suit applicator", "Free text"],
    ]

    if d_start and d_end:
        range_label = f"{d_start.strftime('%d-%b-%Y')} to {d_end.strftime('%d-%b-%Y')}"
    elif d_start:
        range_label = f"From {d_start.strftime('%d-%b-%Y')}"
    elif d_end:
        range_label = f"Up to {d_end.strftime('%d-%b-%Y')}"
    else:
        range_label = "All Brachytherapy Records"

    dict_subtitle = (
        f"Filter: Appointment Date ({range_label})  |  "
        f"Exported: {timezone.localtime().strftime('%d-%b-%Y %H:%M IST')}  |  "
        f"Total Records: {len(export_rows)}"
    )

    col_widths = [14, 24, 6, 6, 28, 18, 14, 8, 22, 12, 14, 18, 14, 20, 18, 13, 15, 13, 14, 15, 13, 18, 18, 28]
    center_cols = {1, 3, 4, 7, 8, 10, 11, 16, 17, 19, 20, 21}
    right_cols = {18}

    return build_two_sheet_excel(
        data_sheet_title="Brachytherapy Data",
        headers=BRACHY_EXPORT_HEADERS,
        rows=export_rows,
        col_widths=col_widths,
        center_cols=center_cols,
        right_cols=right_cols,
        dict_title="BRACHYTHERAPY SCHEDULER DATABASE — DATA DICTIONARY",
        dict_subtitle=dict_subtitle,
        dict_rows=dict_rows,
    )


def _serialize_brachy_rows(d_start=None, d_end=None, machine_id=None):
    """Collects Brachytherapy appointment rows (and unscheduled Brachy courses when unfiltered)."""
    appts_qs = BrachytherapyAppointment.objects.select_related(
        'patient', 'patient__primary_consultant', 'schedule', 'schedule__machine',
        'schedule__intent', 'applicator_type', 'anesthesia_type', 'completion_status'
    ).order_by('appointment_date', 'patient__mr_no', 'fraction_number')

    if d_start:
        appts_qs = appts_qs.filter(appointment_date__gte=d_start)
    if d_end:
        appts_qs = appts_qs.filter(appointment_date__lte=d_end)
    if machine_id:
        appts_qs = appts_qs.filter(schedule__machine_id=machine_id)

    rows = []
    seen_schedule_ids = set()
    for ap in appts_qs:
        p = ap.patient
        s = ap.schedule
        if s:
            seen_schedule_ids.add(s.id)
        app_obj = ap.applicator_type or (s.applicator_type if s else None)
        anes_obj = ap.anesthesia_type or (s.anesthesia_type if s else None)
        rows.append([
            p.mr_no,
            p.pt_name or '',
            p.age if p.age is not None else '',
            p.sex or '',
            p.diagnosis or '',
            ap.site_of_treatment or (s.site_of_treatment if s else '') or p.site_of_treatment or '',
            p.phone_no or '',
            p.unit or '',
            p.primary_consultant.name if p.primary_consultant else '',
            p.rt_no or '',
            s.intent.name if (s and s.intent) else '',
            s.machine.name if (s and s.machine) else '',
            s.course_tag or '' if s else '',
            app_obj.name if app_obj else '',
            anes_obj.name if anes_obj else '',
            ap.fraction_number,
            ap.appointment_date.strftime('%Y-%m-%d') if ap.appointment_date else '',
            float(s.dose_planned) if (s and s.dose_planned is not None) else '',
            s.no_of_fractions if (s and s.no_of_fractions is not None) else '',
            ap.fractions_treated if ap.fractions_treated is not None else 1,
            ap.status or 'Scheduled',
            ap.completion_status.name if ap.completion_status else '',
            s.jr_resident or '' if s else '',
            ap.remarks or '',
        ])

    # Include Brachytherapy courses with 0 scheduled appointments when no date filter is applied
    if not d_start and not d_end:
        courses_qs = TreatmentSchedule.objects.filter(
            treatment_type='Brachytherapy'
        ).exclude(id__in=seen_schedule_ids).select_related(
            'patient', 'patient__primary_consultant', 'machine', 'intent', 'applicator_type', 'anesthesia_type', 'actual_treatment_status'
        )
        if machine_id:
            courses_qs = courses_qs.filter(machine_id=machine_id)
        for s in courses_qs:
            p = s.patient
            rows.append([
                p.mr_no,
                p.pt_name or '',
                p.age if p.age is not None else '',
                p.sex or '',
                p.diagnosis or '',
                s.site_of_treatment or p.site_of_treatment or '',
                p.phone_no or '',
                p.unit or '',
                p.primary_consultant.name if p.primary_consultant else '',
                p.rt_no or '',
                s.intent.name if s.intent else '',
                s.machine.name if s.machine else '',
                s.course_tag or '',
                s.applicator_type.name if s.applicator_type else '',
                s.anesthesia_type.name if s.anesthesia_type else '',
                '',
                s.date_of_start.strftime('%Y-%m-%d') if s.date_of_start else '',
                float(s.dose_planned) if s.dose_planned is not None else '',
                s.no_of_fractions if s.no_of_fractions is not None else '',
                '',
                s.status or 'Draft',
                s.actual_treatment_status.name if s.actual_treatment_status else '',
                s.jr_resident or '',
                s.notes or '',
            ])

    return rows


@login_required
def brachytherapy_export_view(request):
    """Exports Brachytherapy data as Excel (.xlsx with Data Dictionary) or CSV (.csv) (Admin Only)."""
    if not is_admin_only(request.user):
        if request.GET.get('meta') == '1':
            return JsonResponse({'machines': []}, status=403)
        messages.error(request, "Access restricted. Only Administrators can export Brachytherapy data.")
        return redirect('dashboard')

    if request.GET.get('meta') == '1':
        machines_data = list(
            Machine.objects.filter(treatment_mode='Brachytherapy', is_active=True)
            .order_by('display_order', 'name')
            .values('id', 'name')
        )
        return JsonResponse({'machines': machines_data})

    export_fmt = request.GET.get('format', 'excel').lower()
    start_str = (request.GET.get('start_date') or request.GET.get('start_sim') or '').strip()
    end_str = (request.GET.get('end_date') or request.GET.get('end_sim') or '').strip()
    machine_id = request.GET.get('machine_id', '').strip() or None

    d_start = parse_date_cell(start_str) if start_str else None
    d_end = parse_date_cell(end_str) if end_str else None

    if start_str and d_start is None:
        messages.error(request, "Invalid Start Date format. Please select a valid date.")
        return redirect('brachy_calendar')
    if end_str and d_end is None:
        messages.error(request, "Invalid End Date format. Please select a valid date.")
        return redirect('brachy_calendar')
    if d_start and d_end and d_start > d_end:
        messages.error(request, "Start Date cannot be later than End Date.")
        return redirect('brachy_calendar')

    export_rows = _serialize_brachy_rows(d_start=d_start, d_end=d_end, machine_id=machine_id)
    date_stamp = datetime.now().strftime('%Y%m%d_%H%M')

    AuditLog.objects.create(
        user=request.user,
        action="BRACHYTHERAPY_DATA_EXPORT",
        mr_no="BULK_EXPORT",
        details=(
            f"Admin exported {len(export_rows)} Brachytherapy record(s) in {export_fmt.upper()} format "
            f"(Date filter: {d_start or 'Any'} to {d_end or 'Any'})."
        ),
        ip_address=request.META.get('REMOTE_ADDR'),
    )

    if export_fmt == 'excel':
        buf = generate_brachytherapy_export_excel(export_rows, d_start=d_start, d_end=d_end)
        filename = f"brachytherapy_data_export_{date_stamp}.xlsx"
        response = HttpResponse(
            buf.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response

    response = HttpResponse(content_type='text/csv; charset=utf-8-sig')
    response['Content-Disposition'] = f'attachment; filename="brachytherapy_export_{date_stamp}.csv"'
    writer = csv.writer(response)
    writer.writerow(BRACHY_EXPORT_HEADERS)
    for r in export_rows:
        writer.writerow(r)
    return response


@login_required
def brachytherapy_import_template_view(request):
    """Downloads a sample CSV template for Brachytherapy bulk import (Admin Only)."""
    if not is_admin_only(request.user):
        messages.error(request, "Access restricted. Only Administrators can download import templates.")
        return redirect('dashboard')

    response = HttpResponse(content_type='text/csv; charset=utf-8-sig')
    response['Content-Disposition'] = 'attachment; filename="Brachytherapy_Import_Template.csv"'
    writer = csv.writer(response)
    writer.writerow(BRACHY_EXPORT_HEADERS)
    writer.writerow([
        '20250016982', 'JAYAMMA', '58', 'F', 'CA CERVIX', 'Pelvis',
        '9876543210', 'III', 'Dr. Tanvir', '5510', 'Radical',
        'Gammamed SCI', 'Course 1', 'ISBT', 'Spinal',
        '1', '2026-11-06', '21.00', '3', '1',
        'Scheduled', 'Ongoing', 'Dr. Resident', '1st ISBT Session'
    ])
    writer.writerow([
        '20250016982', 'JAYAMMA', '58', 'F', 'CA CERVIX', 'Pelvis',
        '9876543210', 'III', 'Dr. Tanvir', '5510', 'Radical',
        'Gammamed SCI', 'Course 1', 'ISBT', 'Not Required',
        '2', '2026-11-07', '21.00', '3', '1',
        'Scheduled', 'Ongoing', 'Dr. Resident', '2nd ISBT Session'
    ])
    return response
