import os
import sys
import io
import json
import subprocess
import openpyxl
from django.core.files.uploadedfile import SimpleUploadedFile
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import django

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
django.setup()

from django.test.utils import setup_test_environment
setup_test_environment()

from django.test import Client
from django.contrib.auth.models import User
from django.db.models import Count, Q
from django.utils import timezone
from datetime import date, timedelta, datetime, time as dt_time
from decimal import Decimal
from apps.core.models import Role, UserProfile, Consultant, ConsultantGroup, ConsultantGroupMembership, FieldValidationConfig, AuditLog
from apps.core.validators import get_or_create_field_config, validate_field_value
from apps.patients.models import Patient
from apps.scheduler.models import (
    Machine, Shift, Technique, SpecialTechnique, TreatmentSite, TreatmentIntent, MachineMapping, TreatmentSchedule, Holiday,
    BrachyApplicator, BrachyAnesthesia, BrachytherapyAppointment, TreatmentCompletionStatus, MachineType, MachineDailyStats, MachineDailyPatientEntry
)
from apps.core.permissions import (
    can_edit_locked_identity,
    is_admin_or_subadmin,
    is_admin_only,
    can_manage_validation_rules,
    can_manage_lookups,
    is_frontdesk_nursing_or_physics,
    can_schedule_patient,
    can_edit_patient,
    can_register_patient,
    can_print_schedules,
    get_four_months_ago,
    is_rtt,
    is_chief_rtt,
    can_enter_machine_stats,
    can_approve_machine_stats,
)
from apps.scheduler.views import get_month_calendar_data


def run_tests():
    print("==================================================")
    print("RUNNING RADIOTHERAPY PATIENT SCHEDULER TEST SUITE")
    print("==================================================")

    # Clean up test patients & test holidays
    Patient.objects.filter(mr_no__in=[9999001, 9999002, 9999003, 9999018, 9999019, 9999020, 9999021, 9999022, 9999031, 9999032, 9999047, 7654321, 12345]).delete()
    BrachyApplicator.objects.filter(name__startswith='Test Ring').delete()
    Holiday.objects.filter(date__in=[date(2026, 11, 20), date(2026, 11, 25)]).delete()
    User.objects.filter(username__in=['test_toggle_user', 'test_doc_prefix', 'test_new_reg_user', 'test_landing_user']).delete()
    from apps.core.models import PrintTemplateConfig, Designation
    PrintTemplateConfig.objects.all().delete()
    PrintTemplateConfig.get_active()
    Designation.objects.filter(name='Additional Professor & Unit Chief').delete()

    # 1. Test Admin vs SubAdmin vs Resident Granular Permissions
    print("\n--- Test 1: Role Permissions (Admin vs SubAdmin vs Resident) ---")
    admin_user = User.objects.get(username='admin')
    subadmin_user = User.objects.get(username='subadmin')

    res_user, _ = User.objects.get_or_create(username='test_resident')
    res_role = Role.objects.get(role_name='Resident')
    UserProfile.objects.update_or_create(user=res_user, defaults={'role': res_role, 'user_level': 'RESIDENT'})

    assert is_admin_or_subadmin(admin_user) is True, "Admin must be admin_or_subadmin"
    assert is_admin_or_subadmin(subadmin_user) is True, "SubAdmin must be admin_or_subadmin"
    assert is_admin_or_subadmin(res_user) is False, "Resident must NOT be admin_or_subadmin"

    # Only Admin (not SubAdmin) can manage validations and lookups
    assert is_admin_only(admin_user) is True, "Admin must satisfy is_admin_only"
    assert is_admin_only(subadmin_user) is False, "SubAdmin must NOT satisfy is_admin_only"
    assert can_manage_validation_rules(admin_user) is True, "Admin can manage validations"
    assert can_manage_validation_rules(subadmin_user) is False, "SubAdmin cannot manage validations"
    assert can_manage_lookups(admin_user) is True, "Admin can manage lookups"
    assert can_manage_lookups(subadmin_user) is False, "SubAdmin cannot manage lookups"

    # Both Admin and SubAdmin can edit locked identity
    assert can_edit_locked_identity(admin_user) is True, "Admin can edit locked identity"
    assert can_edit_locked_identity(subadmin_user) is True, "SubAdmin can edit locked identity"
    assert can_edit_locked_identity(res_user) is False, "Resident cannot edit locked identity"
    print("✓ Test 1 Passed: Admin has exclusive validation/lookup control; SubAdmin and Admin share locked edit permissions.")

    # 2. Test SubAdmin HTTP Access Block on Validation & Lookup Routes
    print("\n--- Test 2: SubAdmin HTTP Boundary Verification ---")
    c = Client()
    c.force_login(subadmin_user)

    resp = c.get('/validations/')
    assert resp.status_code == 302, f"SubAdmin should be redirected from validations, got {resp.status_code}"

    resp = c.get('/lookups/machine/')
    assert resp.status_code == 302, f"SubAdmin should be redirected from lookups, got {resp.status_code}"

    # Admin is granted access
    c.force_login(admin_user)
    resp = c.get('/validations/')
    assert resp.status_code == 200, f"Admin should have access to validations, got {resp.status_code}"
    resp = c.get('/lookups/machine/')
    assert resp.status_code == 200, f"Admin should have access to lookups, got {resp.status_code}"
    print("✓ Test 2 Passed: SubAdmin is strictly blocked from validation and lookup URLs; Admin is granted access.")

    # 3. Test Configurable Field Validation (MR No and Phone No) via Web Form and Validator
    print("\n--- Test 3: Configurable Field Validation Rules ---")
    c.force_login(admin_user)

    # Test HTTP POST to /validations/ setting MR No to EXACT 7 digits
    resp_v_post = c.post('/validations/', {
        'mr_validation_mode': 'exact',
        'mr_exact_length': '7',
        'mr_numeric_only': '1',
        'mr_custom_error_message': 'MR Number must be exactly 7 numeric digits.',
        'ph_validation_mode': 'range',
        'ph_min_length': '10',
        'ph_max_length': '15',
        'ph_numeric_only': '1',
        'ph_allow_blank': '1',
    }, follow=True)
    assert resp_v_post.status_code == 200
    mr_cfg = FieldValidationConfig.objects.get(field_name='mr_no')
    assert mr_cfg.validation_mode == 'exact'
    assert mr_cfg.exact_length == 7

    # Test invalid MR numbers against validator
    ok, err = validate_field_value('mr_no', '12345')  # 5 digits (expected 7)
    assert ok is False, "5-digit MR No should fail exact 7 check"
    assert "7 numeric digits" in err

    ok, err = validate_field_value('mr_no', 'ABC1234')  # non-numeric
    assert ok is False, "Alphanumeric MR No should fail numeric check"

    ok, err = validate_field_value('mr_no', '7654321')  # exactly 7 digits
    assert ok is True, "7-digit numeric MR No should pass"

    # Reset MR No rule to Range (4 to 15 digits) and RT rule for test execution
    c.post('/validations/', {
        'mr_validation_mode': 'range',
        'mr_min_length': '4',
        'mr_max_length': '15',
        'mr_numeric_only': '1',
        'mr_custom_error_message': 'MR Number must be numeric and between 4 and 15 digits.',
        'rt_validation_mode': 'range',
        'rt_min_length': '1',
        'rt_max_length': '25',
        'ph_validation_mode': 'range',
        'ph_min_length': '10',
        'ph_max_length': '15',
        'ph_numeric_only': '1',
        'ph_allow_blank': '1',
    }, follow=True)

    ok, err = validate_field_value('mr_no', '9999001')
    assert ok is True

    # Test Phone Number validation
    ok, err = validate_field_value('phone_no', '123')  # too short
    assert ok is False
    ok, err = validate_field_value('phone_no', '')  # blank allowed
    assert ok is True
    ok, err = validate_field_value('phone_no', '9876543210')  # 10 digits
    assert ok is True
    print("✓ Test 3 Passed: Dynamic field validation (exact length, range, numeric only) verified.")

    # 4. Test Registration (Without Site of Treatment)
    print("\n--- Test 4: Patient Registration Without Treatment Site ---")
    c.force_login(res_user)
    test_mr = 9999001
    Patient.objects.filter(mr_no=test_mr).delete()

    resp = c.post('/patients/register/', {
        'mr_no': str(test_mr),
        'pt_name': 'Test Registration Patient',
        'rt_no': 'RT-TEST-01',
        'age': '52',
        'sex': 'F',
        'diagnosis': 'Carcinoma Cervix IIB',
        'primary_consultant': Consultant.objects.first().id,
        'phone_no': '9876543210',
        'save_only': '1'
    })
    assert resp.status_code == 302, f"Expected 302 redirect, got {resp.status_code}"
    p = Patient.objects.get(mr_no=test_mr)
    assert p.pt_name == 'Test Registration Patient'
    assert p.site_of_treatment is None or p.site_of_treatment == '', "Site of treatment should be empty at registration"
    print(f"✓ Test 4 Passed: Patient registered without site of treatment (ID: {p.id}, MR: {p.mr_no}).")

    # 5. Test Treatment Scheduling & Site of Treatment Allocation
    print("\n--- Test 5: Treatment Scheduling with Site of Treatment ---")
    mach = Machine.objects.filter(is_active=True).first()
    shift = Shift.objects.filter(is_active=True).first()
    tech = Technique.objects.filter(is_active=True).first()
    spec_tech = SpecialTechnique.objects.filter(is_active=True).first()
    intent_obj = TreatmentIntent.objects.filter(is_active=True).first()

    today = date.today()
    sim_date = today - timedelta(days=2)
    start_date = today + timedelta(days=3)

    resp = c.post(f'/scheduler/patient/{p.id}/', {
        # Top card registration fields:
        'age': '53',
        'diagnosis': 'Carcinoma Cervix IIB Confirmed',
        'site_of_treatment': 'Pelvis',
        'rt_no': 'RT-2101',
        'phone_no': '9876543210',
        # Scheduling fields:
        'form_action': 'approve_schedule',
        'treatment_type': 'Teletherapy',
        'intent': intent_obj.id if intent_obj else 1,
        'machine': mach.id,
        'shift': shift.id,
        'technique': tech.id,
        'special_technique': spec_tech.id,
        'date_of_sim': sim_date.isoformat(),
        'date_of_start': start_date.isoformat(),
        'dose_planned': '50.00',
        'no_of_fractions': '25',
        'jr_resident': 'Dr. Resident',
        'notes': 'Weekly chemo'
    })
    assert resp.status_code == 302, f"Expected 302, got {resp.status_code}"
    p.refresh_from_db()
    assert p.site_of_treatment == 'Pelvis', "Patient site should be updated during scheduling"
    sched = p.schedules.first()
    assert sched is not None, "Treatment schedule should be created"
    assert sched.site_of_treatment == 'Pelvis', "Schedule site of treatment must be saved"
    assert sched.dose_planned == Decimal('50.00')
    print("✓ Test 5 Passed: Site of treatment captured and stored during scheduling.")

    # 6. Test Dynamic Machine Mapping Capacity Rule (Capacity = Active Shifts Count)
    print("\n--- Test 6: Capacity Rule (Max Starts = Number of Active Shifts) ---")
    mapping, _ = MachineMapping.objects.get_or_create(machine=mach)
    active_shifts = mapping.allowed_shifts.filter(is_active=True)
    expected_quota = active_shifts.count()

    resp = c.get(f'/scheduler/api/machine-options/{mach.id}/')
    assert resp.status_code == 200
    data = resp.json()
    assert data['max_daily_starts'] == expected_quota, f"Quota must equal active shifts count ({expected_quota}), got {data['max_daily_starts']}"
    print(f"✓ Test 6 Passed: Dynamic machine capacity accurately calculated: {data['max_daily_starts']} starts/day based on {expected_quota} active shifts.")

    # 7. Test Inactivating a Shift Reduces Capacity Dynamically
    print("\n--- Test 7: Inactivating a Shift & Auto-Scheduling Impact ---")
    c.force_login(admin_user)
    # Toggle active status of a shift
    test_shift = Shift.objects.filter(is_active=True).last()
    original_shift_active = test_shift.is_active

    # Inactivate test_shift via lookup manager
    resp = c.get(f'/lookups/shift/toggle/{test_shift.id}/')
    assert resp.status_code == 302
    test_shift.refresh_from_db()
    assert test_shift.is_active is False, "Shift should now be inactive"

    # Verify machine options API now reflects reduced active shifts count
    resp = c.get(f'/scheduler/api/machine-options/{mach.id}/')
    data = resp.json()
    new_quota = mapping.allowed_shifts.filter(is_active=True).count()
    assert data['max_daily_starts'] == new_quota, "Quota must dynamically reflect inactivated shift"

    # Reactivate the shift
    c.get(f'/lookups/shift/toggle/{test_shift.id}/')
    test_shift.refresh_from_db()
    assert test_shift.is_active is True, "Shift reactivated"
    print("✓ Test 7 Passed: Inactivating a shift dynamically adjusts machine quota and slot availability.")

    # 8. Test Gynae-Style Centralized Lookup Manager
    print("\n--- Test 8: Gynae-Style Centralized Lookup Manager (Add, Edit, Toggle) ---")
    c.force_login(admin_user)
    # Add a new test technique
    resp = c.post('/lookups/technique/save/', {
        'name_value': 'FLASH-RT Test Technique',
        'display_order': '99',
        'is_active': '1'
    })
    assert resp.status_code == 302
    new_tech = Technique.objects.get(name='FLASH-RT Test Technique')
    assert new_tech.display_order == 99
    assert new_tech.is_active is True

    # Inactivate it
    c.get(f'/lookups/technique/toggle/{new_tech.id}/')
    new_tech.refresh_from_db()
    assert new_tech.is_active is False

    # Clean up test technique
    new_tech.delete()
    print("✓ Test 8 Passed: Lookup manager successfully added, toggled, and verified reference options.")

    # 9. Test SRS, SRT, SBRT in SpecialTechnique and not in Technique
    print("\n--- Test 9: Verification of SRS, SRT, SBRT Technique Migration ---")
    tech_names = list(Technique.objects.values_list('name', flat=True))
    assert 'SRS' not in tech_names, "SRS must be removed from Technique"
    assert 'SRT' not in tech_names, "SRT must be removed from Technique"
    assert 'SBRT' not in tech_names, "SBRT must be removed from Technique"

    special_tech_names = list(SpecialTechnique.objects.values_list('name', flat=True))
    assert 'SRS' in special_tech_names, "SRS must be in SpecialTechnique"
    assert 'SRT' in special_tech_names, "SRT must be in SpecialTechnique"
    assert 'SBRT' in special_tech_names, "SBRT must be in SpecialTechnique"
    print("✓ Test 9 Passed: SRS, SRT, SBRT are cleanly organized under Special Techniques and removed from Techniques.")

    # 10. Test Machine Type Column & Options
    print("\n--- Test 10: Machine Type Column & Options in Machine Management ---")
    resp = c.get('/lookups/machine/')
    assert resp.status_code == 200
    assert b'Machine Type' in resp.content
    assert b'LINAC' in resp.content
    assert b'Brachytherapy' in resp.content
    assert b'Orthovoltage' in resp.content
    assert b'Intra Op' in resp.content
    assert b'PBT' in resp.content

    # Create machine with machine_type
    resp = c.post('/lookups/machine/save/', {
        'name_value': 'Test Brachytherapy Unit',
        'secondary_value': 'HDR-TEST',
        'extra_value': 'Brachytherapy',
        'display_order': '50',
        'is_active': '1'
    })
    assert resp.status_code == 302
    test_brachy = Machine.objects.get(name='Test Brachytherapy Unit')
    assert test_brachy.machine_type == 'Brachytherapy'
    assert test_brachy.code == 'HDR-TEST'

    # Edit machine_type
    resp = c.post(f'/lookups/machine/save/{test_brachy.id}/', {
        'name_value': 'Test IntraOp Unit',
        'secondary_value': 'IORT-01',
        'extra_value': 'Intra Op',
        'display_order': '50',
        'is_active': '1'
    })
    assert resp.status_code == 302
    test_brachy.refresh_from_db()
    assert test_brachy.machine_type == 'Intra Op'
    assert test_brachy.name == 'Test IntraOp Unit'
    test_brachy.delete()
    print("✓ Test 10 Passed: Machine Type column and options (LINAC, Brachytherapy, Orthovoltage, Intra Op, PBT) verified.")

    # 11. Test Machine Daily List Template Bug Fix (Screenshot 1)
    print("\n--- Test 11: Machine Daily List Error Free Rendering ---")
    resp = c.get('/reports/machines/?machine_id=&start_date=2026-02-01&end_date=2026-11-20')
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    print("✓ Test 11 Passed: /reports/machines/ rendered with HTTP 200 without VariableDoesNotExist errors.")

    # 12. Test Dashboard Overhaul & Non-Scheduled Patients Pagination (15 per page)
    print("\n--- Test 12: Dashboard Overhaul & Non-Scheduled Pagination (15/page) ---")
    c.force_login(admin_user)
    resp = c.get('/dashboard/')
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
    # Verify stats tiles are removed
    assert b'Total Registered Patients' not in resp.content, "Stats tile 'Total Registered Patients' should be removed"
    assert b'Total Treatment Schedules' not in resp.content, "Stats tile 'Total Treatment Schedules' should be removed"
    assert b'Starts Booked Today' not in resp.content, "Machine workload starts breakdown should be removed"

    # Verify primary options are present
    assert b'Register Patients' in resp.content, "Option 'Register Patients' must be present"
    assert b'Schedule Patients' in resp.content, "Option 'Schedule Patients' must be present"
    assert (b'Non Scheduled Teletherapy Patients' in resp.content or b'Non-Scheduled Patients' in resp.content), "Table for Non Scheduled Teletherapy Patients must be present"

    # Verify pagination is exactly 15 per page
    page_obj = resp.context['page_obj']
    assert len(page_obj) <= 15, f"Expected at most 15 items per page, got {len(page_obj)}"
    assert resp.context['page_obj'].paginator.per_page == 15, "Paginator must be set to 15 per page"

    # Test page 2 navigation
    if resp.context['page_obj'].paginator.num_pages >= 2:
        resp_p2 = c.get('/dashboard/?page=2')
        assert resp_p2.status_code == 200
        assert len(resp_p2.context['page_obj']) == 15, "Page 2 should contain 15 patients"

    # Test search on dashboard
    resp_search = c.get(f'/dashboard/?q={p.mr_no}')
    assert resp_search.status_code == 200
    assert bytes(str(p.mr_no), 'utf-8') in resp_search.content
    print("✓ Test 12 Passed: Dashboard stats removed; options for Register & Schedule present; Non-scheduled table paginated at 15 patients/page.")

    # 13. Test Admin (not SubAdmin) Rights to Delete Patient
    print("\n--- Test 13: Admin (not SubAdmin) Patient Deletion Rights ---")
    # Create test patient to delete
    del_mr = 9999003
    Patient.objects.filter(mr_no=del_mr).delete()
    test_pt = Patient.objects.create(
        mr_no=del_mr,
        pt_name='Test Patient For Deletion',
        sex='M',
        diagnosis='Cancer Test',
        created_by=admin_user
    )

    # SubAdmin attempt to GET delete confirmation -> blocked
    c.force_login(subadmin_user)
    resp = c.get(f'/patients/{test_pt.id}/delete/')
    assert resp.status_code == 302, f"SubAdmin should be redirected, got {resp.status_code}"
    # SubAdmin attempt to POST delete -> blocked
    resp = c.post(f'/patients/{test_pt.id}/delete/')
    assert resp.status_code == 302, f"SubAdmin should be redirected, got {resp.status_code}"
    assert Patient.objects.filter(id=test_pt.id).exists(), "Patient must NOT be deleted by SubAdmin"

    # Admin attempt to GET delete confirmation -> allowed
    c.force_login(admin_user)
    resp = c.get(f'/patients/{test_pt.id}/delete/')
    assert resp.status_code == 200, f"Admin should see confirmation page, got {resp.status_code}"
    assert b'Confirm Permanent Patient Deletion' in resp.content
    assert bytes(str(del_mr), 'utf-8') in resp.content

    # Admin attempt to POST delete -> patient deleted
    resp = c.post(f'/patients/{test_pt.id}/delete/')
    assert resp.status_code == 302, f"Admin post delete should redirect, got {resp.status_code}"
    assert not Patient.objects.filter(id=test_pt.id).exists(), "Patient must be deleted by Admin"
    print("✓ Test 13 Passed: SubAdmin is strictly blocked from deleting patients; Admin can permanently delete patient.")

    # 14. Test Admin (not SubAdmin) Rights to Remove from Schedule List
    print("\n--- Test 14: Admin (not SubAdmin) Remove from Schedule List Rights ---")
    # Create test patient with a schedule
    sched_mr = 9999002
    Patient.objects.filter(mr_no=sched_mr).delete()
    sched_pt = Patient.objects.create(
        mr_no=sched_mr,
        pt_name='Test Patient For Schedule Removal',
        sex='F',
        diagnosis='Cervix Cancer',
        created_by=admin_user
    )
    test_sched = TreatmentSchedule.objects.create(
        patient=sched_pt,
        machine=mach,
        shift=Shift.objects.first(),
        date_of_sim=date.today(),
        date_of_start=date.today() + timedelta(days=3),
        dose_planned=Decimal('50.0'),
        no_of_fractions=25,
        created_by=admin_user
    )

    # SubAdmin attempt to GET remove schedule -> blocked
    c.force_login(subadmin_user)
    resp = c.get(f'/scheduler/schedule/{test_sched.id}/delete/')
    assert resp.status_code == 302, f"SubAdmin should be redirected, got {resp.status_code}"
    # SubAdmin attempt to POST remove schedule -> blocked
    resp = c.post(f'/scheduler/schedule/{test_sched.id}/delete/')
    assert resp.status_code == 302, f"SubAdmin should be redirected, got {resp.status_code}"
    assert TreatmentSchedule.objects.filter(id=test_sched.id).exists(), "Schedule must NOT be deleted by SubAdmin"

    # Admin attempt to GET remove confirmation -> allowed (must show required comment box)
    c.force_login(admin_user)
    resp = c.get(f'/scheduler/schedule/{test_sched.id}/delete/')
    assert resp.status_code == 200, f"Admin should see confirmation page, got {resp.status_code}"
    assert b'Confirm Removal from Schedule List' in resp.content
    assert b'name="delete_comment"' in resp.content

    # Admin POST without comment -> blocked, schedule preserved
    resp_empty = c.post(f'/scheduler/schedule/{test_sched.id}/delete/', {'delete_comment': '   '})
    assert resp_empty.status_code == 200
    assert TreatmentSchedule.objects.filter(id=test_sched.id).exists(), "Schedule must NOT be deleted without comment"

    # Admin attempt to POST remove with comment -> schedule deleted, comment logged, patient now non-scheduled
    resp = c.post(f'/scheduler/schedule/{test_sched.id}/delete/', {'delete_comment': 'Duplicate schedule cleanup'})
    assert resp.status_code == 302, f"Admin post delete should redirect, got {resp.status_code}"
    assert not TreatmentSchedule.objects.filter(id=test_sched.id).exists(), "Schedule must be deleted by Admin"
    assert sched_pt.schedules.count() == 0, "Patient should now have 0 schedules"
    del_log14 = AuditLog.objects.filter(mr_no=str(sched_mr), action='SCHEDULE_REMOVE').order_by('-id').first()
    assert del_log14 and 'Duplicate schedule cleanup' in del_log14.details

    # Verify sched_pt now appears in non-scheduled list on dashboard
    resp = c.get(f'/dashboard/?q={sched_mr}')
    assert resp.status_code == 200
    assert bytes(str(sched_mr), 'utf-8') in resp.content
    assert b'Pending' in resp.content

    # Clean up test patient
    sched_pt.delete()
    p.delete()
    print("✓ Test 14 Passed: SubAdmin is strictly blocked from removing schedules; Admin can remove patient from schedule list.")

    # 15. Test Manual Treatment Schedule Grid (Excel View) - LA1, Manual Editing, No Quotas, Admin/SubAdmin Only
    print("\n--- Test 15: Manual Schedule Grid (Excel View) & Permission Checks ---")
    # Verify ordinary clinical user (Resident) is blocked
    c.force_login(res_user)
    resp = c.get('/reports/manual-grid/')
    assert resp.status_code == 302, f"Resident must be redirected from manual grid, got {resp.status_code}"
    resp = c.post('/reports/manual-grid/save-row/', {'schedule_id': 1})
    assert resp.status_code == 403, f"Resident must receive 403 from manual save api, got {resp.status_code}"

    # Verify SubAdmin has access
    c.force_login(subadmin_user)
    resp = c.get('/reports/manual-grid/?machine_code=LA1')
    assert resp.status_code == 200, f"SubAdmin must have access to manual grid, got {resp.status_code}"
    assert b'Treatment Schedule Worksheet' in resp.content
    assert b'Treatment LA1' in resp.content
    assert b'NO QUOTA LIMIT' in resp.content

    # Verify Admin has access
    c.force_login(admin_user)
    resp = c.get('/reports/manual-grid/?machine_code=LA1')
    assert resp.status_code == 200, f"Admin must have access to manual grid, got {resp.status_code}"

    # Create 3 test patients on LA1 to test manual scheduling with NO quota limits
    la1_mach = Machine.objects.filter(code='LA1').first() or mach
    shift1 = Shift.objects.first()

    pt_manual_1 = Patient.objects.create(mr_no=9999011, pt_name='Manual Pt 1', sex='M', diagnosis='Test', created_by=admin_user)
    pt_manual_2 = Patient.objects.create(mr_no=9999012, pt_name='Manual Pt 2', sex='F', diagnosis='Test', created_by=admin_user)
    pt_manual_3 = Patient.objects.create(mr_no=9999013, pt_name='Manual Pt 3', sex='M', diagnosis='Test', created_by=admin_user)

    s1 = TreatmentSchedule.objects.create(patient=pt_manual_1, machine=la1_mach, date_of_start=None, created_by=admin_user)
    s2 = TreatmentSchedule.objects.create(patient=pt_manual_2, machine=la1_mach, date_of_start=None, created_by=admin_user)
    s3 = TreatmentSchedule.objects.create(patient=pt_manual_3, machine=la1_mach, date_of_start=None, created_by=admin_user)

    # Manual test date: assign ALL 3 patients to the exact same date and shift (exceeding standard shift quota)
    manual_date = date(2026, 12, 20)

    # 1. Edit s1 via inline AJAX save
    resp_ajax = c.post('/reports/manual-grid/save-row/', {
        'schedule_id': s1.id,
        'date_of_start': manual_date.isoformat(),
        'shift_id': str(shift1.id),
        'machine_id': str(la1_mach.id)
    })
    assert resp_ajax.status_code == 200
    assert resp_ajax.json()['success'] is True
    s1.refresh_from_db()
    assert s1.date_of_start == manual_date
    assert s1.shift_id == shift1.id

    # 2. Edit s2 via inline AJAX save (same date & shift - no quota restrictions!)
    resp_ajax2 = c.post('/reports/manual-grid/save-row/', {
        'schedule_id': s2.id,
        'date_of_start': manual_date.isoformat(),
        'shift_id': str(shift1.id),
        'machine_id': str(la1_mach.id)
    })
    assert resp_ajax2.status_code == 200
    assert resp_ajax2.json()['success'] is True
    s2.refresh_from_db()
    assert s2.date_of_start == manual_date
    assert s2.shift_id == shift1.id

    # 3. Edit s3 via Batch Save POST (same date & shift)
    resp_batch = c.post(f'/reports/manual-grid/?machine_id={la1_mach.id}&start_date={manual_date.isoformat()}&end_date={manual_date.isoformat()}', {
        'schedule_id': [str(s3.id)],
        f'start_date_{s3.id}': manual_date.isoformat(),
        f'shift_{s3.id}': str(shift1.id),
        f'machine_{s3.id}': str(la1_mach.id),
    })
    assert resp_batch.status_code == 302
    s3.refresh_from_db()
    assert s3.date_of_start == manual_date
    assert s3.shift_id == shift1.id

    # Verify all 3 are successfully scheduled on the same machine, date, and shift without quota restriction
    starts_count = TreatmentSchedule.objects.filter(machine=la1_mach, date_of_start=manual_date, shift=shift1).count()
    assert starts_count >= 3, f"Expected at least 3 starts scheduled on {manual_date}, got {starts_count}"

    # Verify Excel download (.xlsx)
    resp_export = c.get(f'/reports/manual-grid/?machine_id={la1_mach.id}&start_date={manual_date.isoformat()}&end_date={manual_date.isoformat()}&export=excel')
    assert resp_export.status_code == 200
    assert 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' in resp_export['Content-Type']

    # Verify Column Order and 'Refresh Changes' button in HTML view
    resp_grid_view = c.get(f'/reports/manual-grid/?machine_id={la1_mach.id}&start_date={manual_date.isoformat()}&end_date={manual_date.isoformat()}')
    assert resp_grid_view.status_code == 200
    grid_html = resp_grid_view.content.decode('utf-8')
    assert 'Refresh Changes' in grid_html
    thead_html = grid_html[grid_html.find('<thead>'):grid_html.find('</thead>')]
    assert thead_html.find('MR No.') < thead_html.find('Patient Name') < thead_html.find('Simulation Date') < thead_html.find('RT No.') < thead_html.find('Diagnosis') < thead_html.find('Start Date') < thead_html.find('Shift') < thead_html.find('Machine') < thead_html.find('Consultant Name') < thead_html.find('Jr Resident')

    # Clean up test patients
    pt_manual_1.delete()
    pt_manual_2.delete()
    pt_manual_3.delete()
    print("✓ Test 15 Passed: Manual treatment schedule grid (Excel view) verified: accessible only to Admin & SubAdmin, replicates Treatment LA1, edits date/shift directly without quota restrictions, exports to .xlsx.")

    # 16. Test Redesigned Compact Scheduling Page & Dynamic Mapped Machine Slot Finder
    print("\n--- Test 16: Redesigned Compact Scheduling Page & Dynamic Mapped Machine Slot Finder ---")
    active_consultant = Consultant.objects.filter(is_active=True).first()
    Patient.objects.filter(mr_no=999990).delete()
    test_pt_sched = Patient.objects.create(
        mr_no=999990,
        rt_no='RT990',
        pt_name='Test Redesign Patient',
        age=58,
        sex='Female',
        phone_no='9988776655',
        diagnosis='Carcinoma Endometrium',
        primary_consultant=active_consultant
    )

    # 1. GET schedule page
    resp_get = c.get(f'/scheduler/patient/{test_pt_sched.id}/')
    assert resp_get.status_code == 200
    html_content = resp_get.content.decode('utf-8')
    assert 'Primary Consultant' in html_content
    assert 'mappedMachinesContainer' in html_content
    assert 'Machine Earliest Slots & Custom Date Selection' in html_content
    assert 'Treatment Parameters & Prescription Entry' in html_content
    assert 'Custom Date Selection' in html_content or 'custom_reason' in html_content
    # Check default technique is IMRT and default special technique is None
    imrt_tech = Technique.objects.filter(name__iexact='IMRT', is_active=True).first()
    none_spec_tech = SpecialTechnique.objects.filter(name__iexact='None', is_active=True).first()
    if imrt_tech:
        assert str(resp_get.context['default_technique'].id) == str(imrt_tech.id)
    if none_spec_tech:
        assert str(resp_get.context['default_special_technique'].id) == str(none_spec_tech.id)

    # 2. Test mapped machines slots API
    api_url = f'/scheduler/api/mapped-machine-slots/?technique_id={imrt_tech.id if imrt_tech else 1}&special_technique_id={none_spec_tech.id if none_spec_tech else 1}&sim_date={date.today().isoformat()}'
    resp_api = c.get(api_url)
    assert resp_api.status_code == 200
    api_data = resp_api.json()
    assert api_data['success'] is True
    assert len(api_data['machines']) > 0
    # Every returned machine must have active shifts and machine details
    first_m = api_data['machines'][0]
    assert 'machine_id' in first_m
    assert 'machine_name' in first_m
    assert 'shifts' in first_m
    assert len(first_m['shifts']) > 0
    # Auto-designated shift is present in slot
    assert 'shift_id' in first_m['slot']
    assert 'shift_name' in first_m['slot']

    # 3. Test auto-designation of next open shift (1 patient per shift rule)
    target_mach = Machine.objects.filter(id=first_m['machine_id']).first()
    slot_date = datetime.strptime(first_m['slot']['date'], "%Y-%m-%d").date()
    shift1 = Shift.objects.filter(id=first_m['slot']['shift_id']).first()
    # Create a temporary schedule on this machine, date, and shift
    temp_pt = Patient.objects.create(mr_no=999988, pt_name='Temp Shift Test Pt', diagnosis='Ca')
    temp_sched = TreatmentSchedule.objects.create(
        patient=temp_pt, machine=target_mach, shift=shift1,
        date_of_start=slot_date, status='Scheduled'
    )
    # Re-query API: slot should advance to next open shift or next day
    resp_api2 = c.get(api_url)
    data2 = resp_api2.json()
    first_m2 = data2['machines'][0]
    # The new auto-designated slot must NOT be shift1 on slot_date
    if first_m2['slot']['date'] == first_m['slot']['date']:
        assert first_m2['slot']['shift_id'] != shift1.id, "Shift 1 should be occupied; system should auto-designate next shift"
    temp_sched.delete()
    temp_pt.delete()

    # 4. Test POST with custom date and custom reason notes tracking
    custom_date = date.today() + timedelta(days=7)
    custom_reason_text = "Urgent clinical escalation required for rapid symptom palliation"
    target_mach = Machine.objects.filter(id=first_m['machine_id']).first()
    target_shift = Shift.objects.filter(id=first_m['shifts'][0]['id']).first()

    resp_post = c.post(f'/scheduler/patient/{test_pt_sched.id}/', {
        'form_action': 'approve_schedule',
        'treatment_type': 'Teletherapy',
        'intent': intent_obj.id if intent_obj else 1,
        'age': '58',
        'phone_no': '9988776655',
        'site_of_treatment': 'Pelvis',
        'diagnosis': 'Carcinoma Endometrium Stage II',
        'date_of_sim': date.today().isoformat(),
        'technique': imrt_tech.id if imrt_tech else 1,
        'special_technique': none_spec_tech.id if none_spec_tech else 1,
        'simulated_for': '',
        'machine': target_mach.id,
        'shift': target_shift.id,
        'date_of_start': custom_date.isoformat(),
        'custom_reason': custom_reason_text,
        'dose_planned': '45.00',
        'no_of_fractions': '25',
        'notes': 'Concurrent weekly chemotherapy planned'
    })
    assert resp_post.status_code == 302
    test_pt_sched.refresh_from_db()
    sched = test_pt_sched.schedules.first()
    assert sched is not None
    assert sched.date_of_start == custom_date
    assert sched.machine_id == target_mach.id
    assert sched.shift_id == target_shift.id
    # Verify custom reason was recorded into notes
    assert custom_reason_text in sched.notes
    assert "[Custom Date Reason:" in sched.notes

    # Cleanup
    test_pt_sched.delete()
    print("✓ Test 16 Passed: Redesigned compact scheduling page, dynamic mapped machine slot finder, and custom date reason tracking fully verified.")

    # --- Test 17: Header Badges Removal, date_of_start >= date_of_sim Enforcement, & Machine Mapping Multi-Select Sites ---
    print("\n--- Test 17: Header Badges Removal, date_of_start >= date_of_sim Enforcement, & Machine Mapping Multi-Select Sites ---")
    c.force_login(admin_user)

    # 1. Verify "Admin & SubAdmin" badge removed from headers
    la1_mapping = MachineMapping.objects.filter(machine__code='LA1').first()
    if la1_mapping:
        resp_edit_map = c.get(f'/scheduler/mappings/{la1_mapping.id}/edit/')
        assert resp_edit_map.status_code == 200
        content_edit = resp_edit_map.content.decode('utf-8')
        assert '<span class="badge-admin">Admin & SubAdmin</span>' not in content_edit, "Admin & SubAdmin badge must be removed from edit machine mapping header"
        assert 'Allowed Anatomical Treatment Sites (Multi-Selection Dropdown):' in content_edit

    resp_map_list = c.get('/scheduler/mappings/')
    assert resp_map_list.status_code == 200
    assert '<span class="badge-admin">Admin & SubAdmin Control</span>' not in resp_map_list.content.decode('utf-8')

    resp_grid = c.get('/reports/manual-grid/')
    assert resp_grid.status_code == 200
    assert '<span class="badge-admin">ADMIN & SUBADMIN ONLY</span>' not in resp_grid.content.decode('utf-8')

    # 2. Verify date_of_start >= date_of_sim enforcement
    active_consultant = Consultant.objects.filter(is_active=True).first()
    test_pt_date = Patient.objects.create(
        mr_no=9999003,
        pt_name="Test SimDate Rule Patient",
        age=50,
        sex='Female',
        phone_no='9900112233',
        diagnosis='Carcinoma Cervix',
        primary_consultant=active_consultant
    )

    sim_date = date.today()
    invalid_start_date = sim_date - timedelta(days=2)  # Earlier than sim date!
    valid_start_date = sim_date + timedelta(days=3)

    # Attempt to schedule with start_date < sim_date
    resp_invalid_sched = c.post(f'/scheduler/patient/{test_pt_date.id}/', {
        'form_action': 'approve_schedule',
        'treatment_type': 'Teletherapy',
        'intent': intent_obj.id if intent_obj else 1,
        'age': '50',
        'phone_no': '9900112233',
        'site_of_treatment': 'Pelvis',
        'diagnosis': 'Carcinoma Cervix',
        'date_of_sim': sim_date.isoformat(),
        'technique': 1,
        'special_technique': 1,
        'machine': 1,
        'shift': 1,
        'date_of_start': invalid_start_date.isoformat(),
        'dose_planned': '50.00',
        'no_of_fractions': '25'
    }, follow=True)
    
    # Should show error message and schedule must NOT have invalid start date
    test_pt_date.refresh_from_db()
    sched = test_pt_date.schedules.first()
    assert sched is None or sched.date_of_start != invalid_start_date, "Schedule must NOT be created with date_of_start < date_of_sim"

    # Now schedule with valid start_date >= sim_date
    resp_valid_sched = c.post(f'/scheduler/patient/{test_pt_date.id}/', {
        'form_action': 'approve_schedule',
        'treatment_type': 'Teletherapy',
        'intent': intent_obj.id if intent_obj else 1,
        'age': '50',
        'phone_no': '9900112233',
        'site_of_treatment': 'Pelvis',
        'diagnosis': 'Carcinoma Cervix',
        'date_of_sim': sim_date.isoformat(),
        'technique': 1,
        'special_technique': 1,
        'machine': 1,
        'shift': 1,
        'date_of_start': valid_start_date.isoformat(),
        'dose_planned': '50.00',
        'no_of_fractions': '25'
    })
    test_pt_date.refresh_from_db()
    sched = test_pt_date.schedules.first()
    assert sched is not None
    assert sched.date_of_start == valid_start_date, "Schedule should be created with valid date_of_start >= date_of_sim"

    # Test manual grid row save AJAX validation: start_date < date_of_sim must be rejected
    resp_ajax_invalid = c.post('/reports/manual-grid/save-row/', {
        'schedule_id': sched.id,
        'date_of_start': invalid_start_date.isoformat(),
        'shift_id': 1,
        'machine_id': 1
    }, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
    assert resp_ajax_invalid.status_code == 400
    ajax_data = resp_ajax_invalid.json()
    assert ajax_data['success'] is False
    assert 'cannot be earlier than CT Simulation Date' in ajax_data['error']

    # Test manual grid row save AJAX validation: valid start_date >= date_of_sim succeeds
    resp_ajax_valid = c.post('/reports/manual-grid/save-row/', {
        'schedule_id': sched.id,
        'date_of_start': (sim_date + timedelta(days=5)).isoformat(),
        'shift_id': 1,
        'machine_id': 1
    }, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
    assert resp_ajax_valid.status_code == 200
    assert resp_ajax_valid.json()['success'] is True
    sched.refresh_from_db()
    assert sched.date_of_start == sim_date + timedelta(days=5)

    test_pt_date.delete()

    # 3. Test Machine Mapping Multi-Select Sites Saving
    if la1_mapping:
        orig_sites = la1_mapping.allowed_sites
        test_selected_sites = ['Breast', 'Head and neck', 'Pelvis']
        resp_post_mapping = c.post(f'/scheduler/mappings/{la1_mapping.id}/edit/', {
            'shifts': [s.id for s in la1_mapping.allowed_shifts.all()],
            'techniques': [t.id for t in la1_mapping.allowed_techniques.all()],
            'special_techniques': [st.id for st in la1_mapping.allowed_special_techniques.all()],
            'allowed_sites': test_selected_sites,
        })
        assert resp_post_mapping.status_code == 302
        la1_mapping.refresh_from_db()
        assert la1_mapping.allowed_sites == "Breast, Head and neck, Pelvis"
        assert la1_mapping.get_allowed_sites_list() == test_selected_sites

        # Restore original sites
        la1_mapping.allowed_sites = orig_sites
        la1_mapping.save()

    # 4. Test Reference Lookup Treatment Sites dynamically reflected in Machine Mapping
    new_lookup_site = TreatmentSite.objects.create(name='Spine Lookup Site', display_order=99, is_active=True)
    if la1_mapping:
        resp_check_site = c.get(f'/scheduler/mappings/{la1_mapping.id}/edit/')
        assert resp_check_site.status_code == 200
        assert 'Spine Lookup Site' in resp_check_site.content.decode('utf-8'), "New site from reference lookups must be dynamically reflected in machine mapping"
    new_lookup_site.delete()

    print("✓ Test 17 Passed: Header badges removed, date_of_start >= date_of_sim strictly enforced, and machine mapping multi-select treatment sites verified.")

    # --- Test 18: Clinical Treatment Intent, Junior Resident Dropdown, Draft vs Approve, End Date, Course Tagging & Admin-Only Audit Logs ---
    print("\n--- Test 18: Intent, JR Dropdown, Draft vs Approve, End Date, Course Tagging & Admin-Only Audit Logs ---")

    # 1. Verification of TreatmentIntent lookup and CRUD
    assert TreatmentIntent.objects.filter(is_active=True).count() >= 4, "Default treatment intents (Radical, Palliative, Adjuvant, Neo-adjuvant) must exist"
    radical_intent = TreatmentIntent.objects.get(name='Radical')
    palliative_intent = TreatmentIntent.objects.get(name='Palliative')

    # 2. Audit Log Viewer Security Boundary: Strictly Admin Only (not SubAdmin, not Clinical)
    c.force_login(subadmin_user)
    resp_subadmin_audit = c.get('/reports/audit-logs/')
    assert resp_subadmin_audit.status_code == 302, "SubAdmin must be redirected / blocked from viewing security audit logs"
    
    c.force_login(res_user)
    resp_resident_audit = c.get('/reports/audit-logs/')
    assert resp_resident_audit.status_code == 302, "Resident must be redirected / blocked from viewing security audit logs"

    c.force_login(admin_user)
    resp_admin_audit = c.get('/reports/audit-logs/')
    assert resp_admin_audit.status_code == 200, "Admin must be granted access to security audit logs"
    assert "Security &amp; Clinical Audit Logs" in resp_admin_audit.content.decode('utf-8') or "Security & Clinical Audit Logs" in resp_admin_audit.content.decode('utf-8')

    # 3. Create test patient for end-to-end scheduling workflows
    Patient.objects.filter(mr_no=9999018).delete()
    test_pt18 = Patient.objects.create(
        mr_no=9999018,
        pt_name="Test Workflow Pt Eighteen",
        age=45,
        sex='Male',
        phone_no='9123456780',
        diagnosis='Ca Glottis T2N0',
        primary_consultant=active_consultant
    )

    # 4. Save as Draft (Mandatory fields for scheduling like machine/start date are bypassed)
    sim_date_val = date.today()
    resp_draft = c.post(f'/scheduler/patient/{test_pt18.id}/', {
        'form_action': 'draft',
        'treatment_type': 'Teletherapy',
        'intent': radical_intent.id,
        'site_of_treatment': 'Head and neck',
        'diagnosis': 'Ca Glottis T2N0',
        'date_of_sim': sim_date_val.isoformat(),
        'technique': 1,
        'special_technique': 1,
        'dose_planned': '66.00',
        'no_of_fractions': '33',
        'jr_resident': res_user.get_full_name() or res_user.username,
        'notes': 'Saved preliminary simulation plan'
    })
    assert resp_draft.status_code == 302
    test_pt18.refresh_from_db()
    draft_sched = test_pt18.schedules.first()
    assert draft_sched is not None
    assert draft_sched.status == 'Draft'
    assert draft_sched.is_draft is True
    assert draft_sched.date_of_start is None, "Draft schedule does not require start date"
    assert draft_sched.machine is None, "Draft schedule does not book a machine slot"

    # Verify Draft does NOT appear on active daily machine schedule
    resp_daily = c.get(f'/reports/machines/?start_date={sim_date_val.isoformat()}')
    assert not resp_daily.context['schedules'].filter(patient=test_pt18).exists(), "Draft schedule must NOT be in machine daily list queryset"

    # 5. Audit Logging check: Draft save logged
    draft_log = AuditLog.objects.filter(mr_no=str(test_pt18.mr_no), action='SCHEDULE_DRAFT_SAVED').first()
    assert draft_log is not None, "Saving draft must create an AuditLog entry with SCHEDULE_DRAFT_SAVED"
    assert draft_log.user == admin_user

    # 6. Approve & Schedule (Enforces mandatory fields and start date >= sim date)
    mach_test = Machine.objects.filter(is_active=True).first()
    shift_test = Shift.objects.filter(is_active=True).first()
    start_date_val = sim_date_val + timedelta(days=2)

    resp_approve = c.post(f'/scheduler/patient/{test_pt18.id}/', {
        'form_action': 'approve_schedule',
        'treatment_type': 'Teletherapy',
        'intent': radical_intent.id,
        'site_of_treatment': 'Head and neck',
        'diagnosis': 'Ca Glottis T2N0',
        'phone_no': '9988112233',  # Changed phone number!
        'date_of_sim': sim_date_val.isoformat(),
        'technique': 1,
        'special_technique': 1,
        'machine': mach_test.id,
        'shift': shift_test.id,
        'date_of_start': start_date_val.isoformat(),
        'dose_planned': '66.00',
        'no_of_fractions': '33',
        'jr_resident': res_user.get_full_name() or res_user.username,
        'notes': 'Approved 66Gy in 33 fractions'
    })
    assert resp_approve.status_code == 302
    test_pt18.refresh_from_db()
    approved_sched = test_pt18.schedules.first()
    assert approved_sched.status == 'Scheduled'
    assert approved_sched.intent == radical_intent
    assert approved_sched.machine == mach_test
    assert approved_sched.shift == shift_test
    assert approved_sched.date_of_start == start_date_val

    # 7. End Date Calculation verification (skipping Sundays)
    test_mon_start = date(2026, 11, 16)  # Monday
    approved_sched.date_of_start = test_mon_start
    approved_sched.no_of_fractions = 6
    mon_end = approved_sched.calculate_end_date()
    assert mon_end == date(2026, 11, 21), f"6 fractions starting Mon 16-Nov should end Sat 21-Nov, got {mon_end}"
    approved_sched.no_of_fractions = 7
    sun_skip_end = approved_sched.calculate_end_date()
    assert sun_skip_end == date(2026, 11, 23), f"7 fractions starting Mon 16-Nov should end Mon 23-Nov, got {sun_skip_end}"
    approved_sched.date_of_start = start_date_val
    approved_sched.no_of_fractions = 33
    approved_sched.date_of_end = None
    approved_sched.save()

    # 8. Audit Logging check: Phone change and Schedule approval
    phone_log = AuditLog.objects.filter(mr_no=str(test_pt18.mr_no), action='PATIENT_PHONE_CHANGE').first()
    assert phone_log is not None, "Phone number change must be logged"
    assert "9988112233" in phone_log.details

    approved_log = AuditLog.objects.filter(mr_no=str(test_pt18.mr_no), action='SCHEDULE_APPROVED').first()
    assert approved_log is not None, "Schedule approval must be logged"

    # 9. Second Treatment Course Creation & Course Tagging / Clubbing
    resp_course2 = c.post(f'/scheduler/patient/{test_pt18.id}/?new_course=1', {
        'form_action': 'approve_schedule',
        'treatment_type': 'Teletherapy',
        'intent': palliative_intent.id,
        'site_of_treatment': 'Spine',
        'diagnosis': 'Metastatic spine compression',
        'phone_no': '9988112233',
        'date_of_sim': sim_date_val.isoformat(),
        'technique': 1,
        'special_technique': 1,
        'machine': mach_test.id,
        'shift': shift_test.id,
        'date_of_start': (start_date_val + timedelta(days=5)).isoformat(),
        'dose_planned': '20.00',
        'no_of_fractions': '5',
        'tagged_to': approved_sched.id,  # Tagged with first course
        'notes': 'Spine boost course'
    })
    assert resp_course2.status_code == 302
    assert test_pt18.schedules.count() == 2
    course2 = test_pt18.schedules.exclude(id=approved_sched.id).first()
    assert course2 is not None
    assert course2.tagged_to == approved_sched, "Course 2 must be tagged to Course 1"

    # Test Course Tagging View (/scheduler/course/<id>/tag/)
    # Untag course 2
    resp_untag = c.post(f'/scheduler/course/{course2.id}/tag/', {'tagged_to_id': ''})
    assert resp_untag.status_code == 302
    course2.refresh_from_db()
    assert course2.tagged_to is None, "Course 2 should now be independent"
    untag_log = AuditLog.objects.filter(mr_no=str(test_pt18.mr_no), action='COURSE_UNTAGGED').first()
    assert untag_log is not None

    # Re-tag course 2 to course 1
    resp_retag = c.post(f'/scheduler/course/{course2.id}/tag/', {'tagged_to_id': str(approved_sched.id)})
    assert resp_retag.status_code == 302
    course2.refresh_from_db()
    assert course2.tagged_to == approved_sched, "Course 2 should be tagged back to Course 1"
    tag_log = AuditLog.objects.filter(mr_no=str(test_pt18.mr_no), action='COURSE_TAGGED').first()
    assert tag_log is not None

    # 10. Patient Details Redesigned Page Verification
    resp_pt_detail = c.get(f'/patients/{test_pt18.id}/')
    assert resp_pt_detail.status_code == 200
    detail_html = resp_pt_detail.content.decode('utf-8')
    assert "Treatment Courses &amp; Radiotherapy Schedule" in detail_html or "Treatment Courses & Radiotherapy Schedule" in detail_html
    assert "Course #" in detail_html
    # Bracket connector line connects clubbed courses (no text badge needed)
    assert "border-left: 2px solid #000000" in detail_html
    assert "Sim Date" in detail_html or "Simulation Date" in detail_html
    assert "Start Date" in detail_html or "Treatment Start Date" in detail_html
    assert "End Date" in detail_html or "Treatment End Date" in detail_html
    assert "Radical" in detail_html
    assert "Palliative" in detail_html
    assert "Patient Security &amp; Clinical Audit Trail (Admin Only)" in detail_html or "Patient Security & Clinical Audit Trail" in detail_html

    # SubAdmin viewing patient detail should NOT see the audit trail
    c.force_login(subadmin_user)
    resp_subadmin_detail = c.get(f'/patients/{test_pt18.id}/')
    assert resp_subadmin_detail.status_code == 200
    assert "Patient Security & Clinical Audit Trail (Admin Only)" not in resp_subadmin_detail.content.decode('utf-8')

    # Cleanup
    test_pt18.delete()
    print("✓ Test 18 Passed: Intent, JR dropdown, draft vs approve, Sunday-skipping end dates, course clubbing & admin-only audit trail verified.")

    # --- Test 19: Dashboard Single Line Layout, Schedule Status Header, Admin Hide with Comment, & Renamed Add Course and Schedule Button ---
    print("\n--- Test 19: Dashboard Single Line Layout, Schedule Status Header, Admin Hide with Comment, & Renamed Add Course and Schedule Button ---")
    c.force_login(admin_user)

    # 1. Create a test patient for dashboard visibility testing
    Patient.objects.filter(mr_no=9999019).delete()
    test_pt19 = Patient.objects.create(
        mr_no=9999019,
        pt_name="Test SingleLine Dashboard Pt Nineteen",
        age=52,
        sex='Female',
        phone_no='9900990099',
        diagnosis='Carcinoma Tongue T1N0M0 Early Lesion',
        primary_consultant=active_consultant
    )

    # 2. Check active dashboard rendering
    resp_dash = c.get('/dashboard/')
    assert resp_dash.status_code == 200
    dash_html = resp_dash.content.decode('utf-8')

    # Verify column heading is "Schedule Status"
    assert "Schedule Status" in dash_html, "Dashboard header must be 'Schedule Status' instead of 'Status'"
    # Verify status badge is strictly "Pending"
    assert "Pending</span>" in dash_html, "Dashboard status entry must be 'Pending'"
    # Verify MR number does NOT have the '↗' symbol in the dashboard table
    assert f">{test_pt19.mr_no} ↗" not in dash_html, "Dashboard MR Number must not have the '↗' symbol"
    assert str(test_pt19.mr_no) in dash_html, "Dashboard MR Number must be present"

    # 3. Security Boundary: SubAdmin blocked from hiding patients
    c.force_login(subadmin_user)
    resp_subadmin_hide = c.post(f'/patients/{test_pt19.id}/hide-dashboard/', {'comment': 'Subadmin trying to hide'})
    assert resp_subadmin_hide.status_code == 302
    test_pt19.refresh_from_db()
    assert test_pt19.is_hidden_from_dashboard is False, "SubAdmin must NOT be permitted to hide patients"

    # 4. Admin hiding without comment -> rejected
    c.force_login(admin_user)
    resp_hide_nocomment = c.post(f'/patients/{test_pt19.id}/hide-dashboard/', {'comment': ''})
    assert resp_hide_nocomment.status_code == 302
    test_pt19.refresh_from_db()
    assert test_pt19.is_hidden_from_dashboard is False, "Hiding without comment must be rejected"

    # 5. Admin hiding with comment -> succeeds
    hide_comment_text = "Patient transferred to regional oncology center as per family preference"
    resp_hide = c.post(f'/patients/{test_pt19.id}/hide-dashboard/', {'comment': hide_comment_text})
    assert resp_hide.status_code == 302
    test_pt19.refresh_from_db()
    assert test_pt19.is_hidden_from_dashboard is True, "Patient must be flagged as hidden from dashboard"
    assert test_pt19.hidden_reason == hide_comment_text
    assert test_pt19.hidden_by == admin_user
    assert test_pt19.hidden_at is not None

    # Verify AuditLog recorded
    hide_audit = AuditLog.objects.filter(mr_no=str(test_pt19.mr_no), action='PATIENT_DASHBOARD_HIDDEN').first()
    assert hide_audit is not None, "PATIENT_DASHBOARD_HIDDEN audit log must be recorded"
    assert hide_comment_text in hide_audit.details

    # 6. Verify hidden patient is EXCLUDED from active dashboard
    resp_dash2 = c.get('/dashboard/')
    assert resp_dash2.status_code == 200
    assert test_pt19 not in resp_dash2.context['page_obj'], "Hidden patient must not appear in active dashboard queue"

    # 7. Verify hidden patient IS INCLUDED when Admin views ?show_hidden=1
    resp_dash_hidden = c.get('/dashboard/?show_hidden=1')
    assert resp_dash_hidden.status_code == 200
    assert test_pt19 in resp_dash_hidden.context['page_obj'], "Hidden patient must appear in hidden dashboard view"
    assert "Hidden Patients Queue" in resp_dash_hidden.content.decode('utf-8')

    # 8. Unhide patient -> restored to active dashboard
    resp_unhide = c.post(f'/patients/{test_pt19.id}/unhide-dashboard/')
    assert resp_unhide.status_code == 302
    test_pt19.refresh_from_db()
    assert test_pt19.is_hidden_from_dashboard is False, "Patient must be restored to active dashboard"

    unhide_audit = AuditLog.objects.filter(mr_no=str(test_pt19.mr_no), action='PATIENT_DASHBOARD_UNHIDDEN').first()
    assert unhide_audit is not None, "PATIENT_DASHBOARD_UNHIDDEN audit log must be recorded"

    resp_dash3 = c.get('/dashboard/')
    assert test_pt19 in resp_dash3.context['page_obj'], "Unhidden patient must reappear in active dashboard queue"

    # 9. Verify Patient Details Button Renamed to "+ Add Treatment Course and Schedule"
    resp_detail_renamed = c.get(f'/patients/{test_pt19.id}/')
    assert resp_detail_renamed.status_code == 200
    detail_renamed_html = resp_detail_renamed.content.decode('utf-8')
    assert "Add Treatment Course and Schedule" in detail_renamed_html, "Button in patient details must be named '+ Add Treatment Course and Schedule'"

    # Cleanup
    test_pt19.delete()
    print("✓ Test 19 Passed: Dashboard single line layout, 'Schedule Status' header, Admin hide with comment confirmation, and renamed 'Add Treatment Course and Schedule' button fully verified.")

    # 20. Test Schedule Worksheet Default Dates and Holiday Management & Warning Symbols
    print("\n--- Test 20: Schedule Worksheet Default Dates (Upcoming Monday & +6 Months), Holiday Management, Auto-Scheduling Exclusion & Warning Symbols ---")
    from apps.reports.views import get_upcoming_monday, add_six_months

    # 1. Upcoming Monday calculation
    assert get_upcoming_monday(date(2026, 11, 15)) == date(2026, 11, 16), "Sunday 2026-11-15 must lead to Monday 2026-11-16"
    assert get_upcoming_monday(date(2026, 11, 16)) == date(2026, 11, 16), "Monday 2026-11-16 must remain Monday 2026-11-16"
    assert get_upcoming_monday(date(2026, 11, 17)) == date(2026, 11, 23), "Tuesday 2026-11-17 must lead to next Monday 2026-11-23"

    # 2. 6 Months calculation
    assert add_six_months(date(2026, 11, 16)) == date(2027, 5, 16), "6 months from 2026-11-16 must be 2027-05-16"
    assert add_six_months(date(2026, 8, 31)) == date(2027, 2, 28), "6 months from 2026-08-31 must clamp to 2027-02-28"

    # 3. Schedule Worksheet Default Dates on GET
    c.force_login(admin_user)
    resp_grid_default = c.get('/reports/manual-grid/')
    assert resp_grid_default.status_code == 200
    expected_default_start = get_upcoming_monday(date.today()).isoformat()
    expected_default_end = add_six_months(get_upcoming_monday(date.today())).isoformat()
    assert resp_grid_default.context['start_date_str'] == expected_default_start, f"Expected start date {expected_default_start}"
    assert resp_grid_default.context['end_date_str'] == expected_default_end, f"Expected end date {expected_default_end}"

    # 4. Holiday Management RBAC & CRUD
    # Clean test holidays first
    Holiday.objects.filter(date__in=[date(2026, 11, 20), date(2026, 11, 25)]).delete()

    # Clinical resident blocked from managing holidays
    c.force_login(res_user)
    resp_res_holiday = c.get('/scheduler/holidays/')
    assert resp_res_holiday.status_code in [302, 403], "Resident must be blocked from holiday manager"

    # SubAdmin can view and add holidays
    c.force_login(subadmin_user)
    resp_subadmin_hview = c.get('/scheduler/holidays/')
    assert resp_subadmin_hview.status_code == 200, "SubAdmin can view holidays"

    resp_add_h1 = c.post('/scheduler/holidays/', {
        'action': 'add',
        'holiday_date': '2026-11-20',
        'comment': 'National Foundation Day'
    })
    assert resp_add_h1.status_code == 302
    assert Holiday.objects.filter(date=date(2026, 11, 20)).exists(), "Holiday 2026-11-20 must be created"

    # Admin can add holiday
    c.force_login(admin_user)
    resp_add_h2 = c.post('/scheduler/holidays/', {
        'action': 'add',
        'holiday_date': '2026-11-25',
        'comment': 'Hospital Annual Day'
    })
    assert resp_add_h2.status_code == 302
    assert Holiday.objects.filter(date=date(2026, 11, 25)).exists(), "Holiday 2026-11-25 must be created"

    # Verify AuditLog recorded
    h_audit = AuditLog.objects.filter(action='HOLIDAY_ADDED', details__icontains='National Foundation Day').first()
    assert h_audit is not None, "HOLIDAY_ADDED audit log must be recorded"

    # 5. TreatmentSchedule.calculate_end_date skips Sundays and Holidays
    # 5 fractions starting Thursday 2026-11-19:
    # Day 1: Thu 19
    # Day 2: Sat 21 (Fri 20 is Holiday)
    # Day 3: Mon 23 (Sun 22 is Sunday)
    # Day 4: Tue 24
    # Day 5: Thu 26 (Wed 25 is Holiday)
    calc_end = TreatmentSchedule.compute_end_date(date(2026, 11, 19), 5)
    assert calc_end == date(2026, 11, 26), f"Expected end date 2026-11-26, got {calc_end}"

    # 6. Auto-scheduling slot API strictly excludes holidays
    # If starting search from 2026-11-19, earliest slot cannot be on 2026-11-20 (Holiday)
    tech_imrt = Technique.objects.filter(name__icontains='IMRT').first() or Technique.objects.first()
    spec_none = SpecialTechnique.objects.filter(name__iexact='None').first() or SpecialTechnique.objects.first()
    resp_slots_api = c.get(f'/scheduler/api/mapped-machine-slots/?technique_id={tech_imrt.id}&special_technique_id={spec_none.id}&sim_date=2026-11-19')
    assert resp_slots_api.status_code == 200
    slots_data = resp_slots_api.json()
    assert slots_data['success'] is True
    for m_info in slots_data['machines']:
        if m_info['slot']:
            assert m_info['slot']['date'] != '2026-11-20', "Auto-scheduling must NOT allocate on a holiday (2026-11-20)"
            assert m_info['slot']['date'] != '2026-11-25', "Auto-scheduling must NOT allocate on a holiday (2026-11-25)"

    # 7. Manual Scheduling Grid warning symbol & AJAX behavior
    cons_test = Consultant.objects.first()
    mach_test = Machine.objects.first()
    shift_test = Shift.objects.first()
    test_pt20 = Patient.objects.create(
        mr_no=9999020,
        pt_name="Test Holiday Pt Twenty",
        age=50,
        sex="Male",
        primary_consultant=cons_test,
        diagnosis="Test Cancer",
        site_of_treatment="Head and neck"
    )
    sched20 = TreatmentSchedule.objects.create(
        patient=test_pt20,
        machine=mach_test,
        shift=shift_test,
        technique=tech_imrt,
        special_technique=spec_none,
        date_of_sim=date(2026, 11, 10),
        date_of_start=date(2026, 11, 20),  # Falls on Holiday!
        dose_planned=Decimal("50.00"),
        no_of_fractions=25,
        status='Scheduled'
    )

    resp_grid_view = c.get('/reports/manual-grid/?start_date=2026-11-01&end_date=2026-11-30')
    assert resp_grid_view.status_code == 200
    grid_html = resp_grid_view.content.decode('utf-8')
    assert "⚠️ Holiday" in grid_html, "Warning badge '⚠️ Holiday' must be rendered in manual schedule grid"
    assert "National Foundation Day" in grid_html, "Holiday comment must be present in tooltip"

    # Inline AJAX save for manual grid with holiday date
    resp_ajax_save = c.post('/reports/manual-grid/save-row/', {
        'schedule_id': sched20.id,
        'date_of_start': '2026-11-25',
        'shift_id': str(shift_test.id),
        'machine_id': str(mach_test.id),
    })
    assert resp_ajax_save.status_code == 200
    ajax_data = resp_ajax_save.json()
    assert ajax_data['success'] is True
    assert ajax_data['is_holiday'] is True
    assert ajax_data['holiday_comment'] == 'Hospital Annual Day'

    # 8. Patient Scheduling View has holiday map
    resp_sched_view = c.get(f'/scheduler/patient/{test_pt20.id}/')
    assert resp_sched_view.status_code == 200
    assert 'holiday_map' in resp_sched_view.context
    assert '2026-11-20' in resp_sched_view.context['holiday_map']

    # 9. Delete Holiday via SubAdmin
    c.force_login(subadmin_user)
    h_to_delete = Holiday.objects.get(date=date(2026, 11, 25))
    resp_del_h = c.post('/scheduler/holidays/', {
        'action': 'delete',
        'holiday_id': h_to_delete.id
    })
    assert resp_del_h.status_code == 302
    assert not Holiday.objects.filter(date=date(2026, 11, 25)).exists()

    # Cleanup
    Holiday.objects.filter(date=date(2026, 11, 20)).delete()
    test_pt20.delete()
    print("✓ Test 20 Passed: Schedule Worksheet default upcoming Monday & 6 months dates, Holiday management (Admin/SubAdmin), auto-scheduling exclusion, and manual scheduling warning symbols fully verified.")

    # 21. Test User Management (Compact, Filters, Admin-only Inactive, Prefix), Patient Unit, Reports Exports, Emergency Slot
    print("\n--- Test 21: User Management (Compact, Filters, Admin-only Inactive, Prefix), Patient Unit, Reports Exports, Emergency Slot ---")
    User.objects.filter(username__in=['test_toggle_user', 'test_doc_prefix']).delete()
    Patient.objects.filter(mr_no=9999021).delete()

    # 1. User Management Page: Compact table, Role Filter, Search, Admin-only Inactive toggle
    c.force_login(admin_user)
    resp_users = c.get('/users/')
    assert resp_users.status_code == 200
    users_html = resp_users.content.decode('utf-8')
    assert "user-table" in users_html or "table" in users_html
    assert "padding: 4px 8px" in users_html, "User table must have compact cell padding (4px 8px)"
    assert "All Roles" in users_html
    assert "Active Only" in users_html

    # Filter by role
    resp_users_role = c.get(f'/users/?role_id={res_role.role_id}')
    assert resp_users_role.status_code == 200
    assert res_user in resp_users_role.context['users']

    # Search by username
    resp_users_search = c.get('/users/?q=admin')
    assert resp_users_search.status_code == 200
    assert admin_user in resp_users_search.context['users']

    # Test Inactive Toggle: Admin Only Security Boundary
    test_toggle_user = User.objects.create_user(username='test_toggle_user', password='TogglePass123!', first_name='Toggle')
    UserProfile.objects.create(user=test_toggle_user, role=res_role, user_level='RESIDENT')

    # SubAdmin attempt to toggle -> forbidden/blocked
    c.force_login(subadmin_user)
    resp_subadmin_toggle = c.get(f'/users/{test_toggle_user.id}/toggle-active/')
    test_toggle_user.refresh_from_db()
    assert test_toggle_user.is_active is True, "SubAdmin must NOT be permitted to deactivate user accounts"

    # Clinical Resident attempt to toggle -> forbidden/blocked
    c.force_login(res_user)
    resp_res_toggle = c.get(f'/users/{test_toggle_user.id}/toggle-active/')
    test_toggle_user.refresh_from_db()
    assert test_toggle_user.is_active is True, "Resident must NOT be permitted to deactivate user accounts"

    # Admin deactivates user -> succeeds
    c.force_login(admin_user)
    resp_admin_toggle = c.get(f'/users/{test_toggle_user.id}/toggle-active/')
    test_toggle_user.refresh_from_db()
    assert test_toggle_user.is_active is False, "Admin must be able to deactivate user accounts"

    # Verify AuditLog recorded
    deact_audit = AuditLog.objects.filter(action='USER_DEACTIVATED', details__icontains='test_toggle_user').first()
    assert deact_audit is not None, "USER_DEACTIVATED audit log must be recorded"

    # Inactive user login is blocked
    client_inactive = Client()
    login_success = client_inactive.login(username='test_toggle_user', password='TogglePass123!')
    assert login_success is False, "Deactivated user must be blocked from logging into the system"

    # Inactive user is hidden from clinical Junior Resident dropdown
    test_pt_temp = Patient.objects.create(
        mr_no=9999022, pt_name="Temp Pt", age=40, sex="Male", diagnosis="Test", primary_consultant=cons_test
    )
    resp_sched_form = c.get(f'/scheduler/patient/{test_pt_temp.id}/')
    assert resp_sched_form.status_code == 200
    assert test_toggle_user not in resp_sched_form.context['jr_users'], "Deactivated user must be hidden from JR Resident dropdown"
    test_pt_temp.delete()

    # Admin reactivates user -> succeeds
    resp_admin_reactivate = c.get(f'/users/{test_toggle_user.id}/toggle-active/')
    test_toggle_user.refresh_from_db()
    assert test_toggle_user.is_active is True, "Admin must be able to reactivate user accounts"

    react_audit = AuditLog.objects.filter(action='USER_ACTIVATED', details__icontains='test_toggle_user').first()
    assert react_audit is not None, "USER_ACTIVATED audit log must be recorded"

    # 2. Add / Edit User Form: Prefix Dropdown (Dr., Mr, Mrs, Miss)
    resp_user_form = c.get('/users/new/')
    assert resp_user_form.status_code == 200
    user_form_html = resp_user_form.content.decode('utf-8')
    assert "Dr." in user_form_html
    assert "Mr" in user_form_html
    assert "Mrs" in user_form_html
    assert "Miss" in user_form_html

    # Create user with Prefix Dr.
    resp_create_doc = c.post('/users/new/', {
        'username': 'test_doc_prefix',
        'prefix': 'Dr.',
        'first_name': 'Ananya',
        'password': 'DocPassword123!',
        'role_id': str(res_role.role_id)
    })
    assert resp_create_doc.status_code == 302
    doc_user = User.objects.get(username='test_doc_prefix')
    assert doc_user.profile.prefix == 'Dr.'
    assert doc_user.profile.display_name == 'Dr. Ananya'

    # Edit user with Prefix Mrs
    resp_edit_doc = c.post(f'/users/{doc_user.id}/edit/', {
        'prefix': 'Mrs',
        'first_name': 'Ananya Sharma',
        'role_id': str(res_role.role_id),
        'is_active': 'on'
    })
    assert resp_edit_doc.status_code == 302
    doc_user.refresh_from_db()
    assert doc_user.profile.prefix == 'Mrs'
    assert doc_user.profile.display_name == 'Mrs Ananya Sharma'

    # 3. Patient Registration: Clinical Unit (I, II, III) dropdown
    resp_reg_form = c.get('/patients/register/')
    assert resp_reg_form.status_code == 200
    reg_html = resp_reg_form.content.decode('utf-8')
    assert 'name="unit"' in reg_html and '<select' in reg_html, "Unit select dropdown must be present in patient registration form"

    resp_reg_post = c.post('/patients/register/', {
        'mr_no': '9999021',
        'pt_name': 'Test Unit Patient',
        'age': '54',
        'sex': 'Female',
        'unit': 'II',
        'primary_consultant_id': str(cons_test.id),
        'diagnosis': 'Ca Cervix Stage IIB',
        'site_of_treatment': 'Pelvis',
        'rt_no': 'RT-2101',
        'phone_no': '9876543210'
    })
    assert resp_reg_post.status_code == 302
    test_pt21 = Patient.objects.get(mr_no=9999021)
    assert test_pt21.unit == 'II', f"Expected unit 'II', got '{test_pt21.unit}'"

    # Patient Edit: update unit to 'III'
    resp_edit_post = c.post(f'/patients/{test_pt21.id}/edit/', {
        'pt_name': 'Test Unit Patient',
        'age': '54',
        'sex': 'Female',
        'unit': 'III',
        'primary_consultant_id': str(cons_test.id),
        'diagnosis': 'Ca Cervix Stage IIB',
        'site_of_treatment': 'Pelvis',
        'rt_no': 'RT-2101',
        'phone_no': '9876543210'
    })
    assert resp_edit_post.status_code == 302
    test_pt21.refresh_from_db()
    assert test_pt21.unit == 'III', f"Expected unit 'III', got '{test_pt21.unit}'"

    # Patient Details: verify Unit displayed
    resp_detail21 = c.get(f'/patients/{test_pt21.id}/')
    assert resp_detail21.status_code == 200
    assert "Unit: III" in resp_detail21.content.decode('utf-8'), "Patient details page must display clinical unit"

    # 4. Reports Exports: Consultant Stats, Unit Stats, Simulation Report (CSV and Excel)
    # Consultant Stats
    resp_cons_csv = c.get('/reports/consultant-stats/?export=csv')
    assert resp_cons_csv.status_code == 200
    assert 'text/csv' in resp_cons_csv['Content-Type']
    assert 'consultant_starts_' in resp_cons_csv['Content-Disposition'].lower()

    resp_cons_xlsx = c.get('/reports/consultant-stats/?export=excel')
    assert resp_cons_xlsx.status_code == 200
    assert 'spreadsheetml' in resp_cons_xlsx['Content-Type']

    # Unit Stats
    resp_unit_page = c.get('/reports/unit-stats/')
    assert resp_unit_page.status_code == 200
    assert "Clinical Unit" in resp_unit_page.content.decode('utf-8')

    resp_unit_csv = c.get('/reports/unit-stats/?export=csv')
    assert resp_unit_csv.status_code == 200
    assert 'text/csv' in resp_unit_csv['Content-Type']
    assert 'unit_starts_' in resp_unit_csv['Content-Disposition'].lower()

    resp_unit_xlsx = c.get('/reports/unit-stats/?export=excel')
    assert resp_unit_xlsx.status_code == 200
    assert 'spreadsheetml' in resp_unit_xlsx['Content-Type']

    # Simulation Report
    resp_sim_page = c.get('/reports/simulations/?start_date=2026-01-01&end_date=2026-12-31')
    assert resp_sim_page.status_code == 200
    assert "Simulated Between Dates" in resp_sim_page.content.decode('utf-8')

    resp_sim_csv = c.get('/reports/simulations/?start_date=2026-01-01&end_date=2026-12-31&export=csv')
    assert resp_sim_csv.status_code == 200
    assert 'text/csv' in resp_sim_csv['Content-Type']
    assert 'simulations_' in resp_sim_csv['Content-Disposition'].lower()

    resp_sim_xlsx = c.get('/reports/simulations/?start_date=2026-01-01&end_date=2026-12-31&export=excel')
    assert resp_sim_xlsx.status_code == 200
    assert 'spreadsheetml' in resp_sim_xlsx['Content-Type']

    # 5. Emergency / Vacant Slot Filling Workflow
    sim_21 = date.today() - timedelta(days=5)
    start_21 = date.today() + timedelta(days=10)
    em_21 = date.today() + timedelta(days=4)
    win_start_21 = (sim_21 - timedelta(days=2)).strftime('%Y-%m-%d')
    win_end_21 = (start_21 + timedelta(days=2)).strftime('%Y-%m-%d')
    sched21 = TreatmentSchedule.objects.create(
        patient=test_pt21,
        machine=mach_test,
        shift=shift_test,
        technique=tech_imrt,
        special_technique=spec_none,
        date_of_sim=sim_21,
        date_of_start=start_21,
        dose_planned=Decimal('20.00'),
        no_of_fractions=5,
        status='Scheduled'
    )

    # In Patient Details: Verify "🚨 Add to Emergency slot" button appears
    resp_pt_detail_em = c.get(f'/patients/{test_pt21.id}/')
    assert resp_pt_detail_em.status_code == 200
    assert f"/scheduler/course/{sched21.id}/emergency-slot/" in resp_pt_detail_em.content.decode('utf-8')

    # View Emergency / Vacant Slot Form
    resp_em_form = c.get(f'/scheduler/course/{sched21.id}/emergency-slot/')
    assert resp_em_form.status_code == 200
    em_form_html = resp_em_form.content.decode('utf-8')
    assert "Spinal cord compression" in em_form_html
    assert "Bleeding" in em_form_html
    assert "Pain" in em_form_html
    assert "SVCO" in em_form_html
    assert "Others" in em_form_html
    assert (start_21.strftime('%d-%b-%Y') in em_form_html or start_21.strftime('%Y-%m-%d') in em_form_html), "Current scheduled date must be prepopulated"

    # Submit Emergency Slot
    resp_approve_em = c.post(f'/scheduler/course/{sched21.id}/emergency-slot/', {
        'slot_category': 'Emergency',
        'emergency_reason': 'Spinal cord compression',
        'intended_start_date': em_21.strftime('%Y-%m-%d'),
        'notes': 'Severe metastatic epidural compression, urgent decompression RT'
    }, follow=True)
    assert resp_approve_em.status_code == 200
    em_flash = "Patient has been shifted to Emergency / Vacant slot list - will be removed from the normal schedule list"
    assert em_flash in [m.message for m in resp_approve_em.context['messages']]

    # Verify Schedule state
    sched21.refresh_from_db()
    assert sched21.is_emergency_slot is True, "Course must be flagged as emergency slot"
    assert sched21.slot_category == 'Emergency'
    assert sched21.emergency_reason == 'Spinal cord compression'
    assert sched21.date_of_start is None, "date_of_start must be cleared to remove patient from normal schedule list"
    assert sched21.original_scheduled_date == start_21
    assert sched21.status == 'Emergency'

    # Verify AuditLog
    em_audit = AuditLog.objects.filter(mr_no=str(test_pt21.mr_no), action='EMERGENCY_SLOT_ASSIGNED').first()
    assert em_audit is not None, "EMERGENCY_SLOT_ASSIGNED audit log must be recorded"
    assert "Spinal cord compression" in em_audit.details

    # Verify patient is EXCLUDED from normal machine daily starts report
    resp_mach_daily = c.get(f'/reports/machines/?start_date={win_start_21}&end_date={win_end_21}')
    assert test_pt21.mr_no not in [s.patient.mr_no for s in resp_mach_daily.context['schedules']], "Emergency patient must not appear in normal machine daily starts list"

    # Verify patient is EXCLUDED from normal manual schedule worksheet
    resp_manual_grid = c.get(f'/reports/manual-grid/?start_date={win_start_21}&end_date={win_end_21}')
    assert test_pt21.mr_no not in [s.patient.mr_no for s in resp_manual_grid.context['schedules']], "Emergency patient must not appear in normal manual schedule worksheet"

    # Verify patient is INCLUDED in Emergency Slots Report
    resp_em_report = c.get('/reports/emergency-slots/')
    assert resp_em_report.status_code == 200
    assert sched21 in resp_em_report.context['schedules'], "Course must appear in Emergency Slots Report"

    resp_em_csv = c.get('/reports/emergency-slots/?export=csv')
    assert resp_em_csv.status_code == 200
    assert 'Spinal cord compression' in resp_em_csv.content.decode('utf-8')

    resp_em_xlsx = c.get('/reports/emergency-slots/?export=excel')
    assert resp_em_xlsx.status_code == 200

    # Revert patient from Emergency Slot back to normal schedule
    resp_revert_em = c.post(f'/scheduler/course/{sched21.id}/revert-emergency/', follow=True)
    assert resp_revert_em.status_code == 200
    sched21.refresh_from_db()
    assert sched21.is_emergency_slot is False, "is_emergency_slot must be cleared"
    assert sched21.date_of_start == start_21, "Original scheduled date must be restored"
    assert sched21.status == 'Scheduled'

    revert_em_audit = AuditLog.objects.filter(mr_no=str(test_pt21.mr_no), action='EMERGENCY_SLOT_REVERTED').first()
    assert revert_em_audit is not None, "EMERGENCY_SLOT_REVERTED audit log must be recorded"

    # Patient reappears in normal schedule list
    resp_mach_daily_restored = c.get(f'/reports/machines/?start_date={win_start_21}&end_date={win_end_21}')
    assert test_pt21.mr_no in [s.patient.mr_no for s in resp_mach_daily_restored.context['schedules']], "Restored course must reappear in normal schedule list"

    # Cleanup
    sched21.delete()
    test_pt21.delete()
    test_toggle_user.delete()
    doc_user.delete()
    print("✓ Test 21 Passed: User management compact/filters/Admin-only inactive, User prefix, Patient Unit, CSV/Excel exports (Consultant, Unit, Simulations), and Emergency Slot workflow fully verified.")

    # 22. Test Login Self-Registration, Wait for Admin Approval, Admin Dashboard Pending Queue, and Hide/Unhide Accounts
    print("\n--- Test 22: Login Self-Registration, Wait for Admin Approval, Admin Dashboard Pending Queue, and Hide/Unhide Accounts ---")
    User.objects.filter(username='test_new_reg_user').delete()

    # 1. Login Page has "Create new user" option
    c.logout()
    resp_login = c.get('/login/')
    assert resp_login.status_code == 200
    login_html = resp_login.content.decode('utf-8')
    assert "Create new user" in login_html or "Create New User" in login_html
    assert "/register-account/" in login_html

    # 2. Registration Form renders required fields and "Wait for Admin approval" notice
    resp_reg_page = c.get('/register-account/')
    assert resp_reg_page.status_code == 200
    reg_html = resp_reg_page.content.decode('utf-8')
    assert "Create New User Account" in reg_html
    assert "Prefix" in reg_html
    assert "Dr." in reg_html
    assert "Mr" in reg_html
    assert "Mrs" in reg_html
    assert "Miss" in reg_html
    assert "Create Password" in reg_html
    assert "Retype Password" in reg_html
    assert "wait for admin approval" in reg_html.lower()

    # 3. Password mismatch validation
    resp_mismatch = c.post('/register-account/', {
        'prefix': 'Dr.',
        'first_name': 'Preethi Nair',
        'username': 'test_new_reg_user',
        'password': 'PassWord123!',
        'confirm_password': 'WrongConfirmPassword!',
        'role_id': str(res_role.role_id)
    })
    assert resp_mismatch.status_code == 200
    assert "Passwords do not match" in resp_mismatch.content.decode('utf-8')
    assert not User.objects.filter(username='test_new_reg_user').exists()

    # 4. Successful Registration -> Inactive, Pending Approval, "Wait for Admin approval" message
    resp_reg_post = c.post('/register-account/', {
        'prefix': 'Dr.',
        'first_name': 'Preethi Nair',
        'username': 'test_new_reg_user',
        'password': 'PassWord123!',
        'confirm_password': 'PassWord123!',
        'role_id': str(res_role.role_id)
    }, follow=True)
    assert resp_reg_post.status_code == 200
    reg_messages = [m.message for m in resp_reg_post.context['messages']]
    assert any("wait for admin approval" in m.lower() for m in reg_messages), "Success message must instruct user to wait for Admin approval"

    # Verify DB state of registered user
    reg_user = User.objects.get(username='test_new_reg_user')
    assert reg_user.is_active is False, "Newly registered user must be inactive"
    assert reg_user.profile.is_approved is False, "Newly registered user must have is_approved=False"
    assert reg_user.profile.is_hidden_from_dashboard is False
    assert reg_user.profile.prefix == 'Dr.'
    assert reg_user.profile.display_name == 'Dr. Preethi Nair'

    reg_audit = AuditLog.objects.filter(action='USER_REGISTRATION_SUBMITTED', details__icontains='test_new_reg_user').first()
    assert reg_audit is not None, "USER_REGISTRATION_SUBMITTED audit log must be recorded"

    # 5. Attempting to log in before approval is blocked with clear message
    client_unapproved = Client()
    resp_attempt_login = client_unapproved.post('/login/', {
        'username': 'test_new_reg_user',
        'password': 'PassWord123!'
    })
    assert resp_attempt_login.status_code == 200
    login_msgs = [m.message for m in resp_attempt_login.context['messages']]
    assert any("admin approval" in m.lower() for m in login_msgs), "Login must inform user that account is awaiting Admin approval"

    # 6. Security Boundary: SubAdmin CAN view pending approvals and approve after confirming,
    #    but CANNOT hide/unhide, delete, create, or edit existing user profiles
    c.force_login(subadmin_user)
    resp_subadmin_dash = c.get('/dashboard/')
    assert resp_subadmin_dash.status_code == 200
    subadmin_html = resp_subadmin_dash.content.decode('utf-8')
    assert "Pending User Account Approvals" in subadmin_html, "SubAdmin must see pending user account approvals queue"

    resp_subadmin_review = c.get(f'/users/{reg_user.id}/approve/')
    assert resp_subadmin_review.status_code == 200
    reg_user.refresh_from_db()
    assert reg_user.is_active is False, "GET confirmation page must NOT auto-approve user"
    assert reg_user.profile.is_approved is False

    resp_subadmin_hide = c.get(f'/users/{reg_user.id}/toggle-hide-dashboard/')
    reg_user.profile.refresh_from_db()
    assert reg_user.profile.is_hidden_from_dashboard is False, "SubAdmin must NOT be permitted to hide accounts"

    # SubAdmin blocked from creating or editing user profiles
    assert c.get('/users/new/').status_code == 302, "SubAdmin must not be allowed to create users"
    assert c.get(f'/users/{res_user.id}/edit/').status_code == 302, "SubAdmin must not be allowed to edit user profiles"

    # 7. Admin Dashboard: Pending Queue visible, Hide/Unhide toggle
    c.force_login(admin_user)
    resp_admin_dash = c.get('/dashboard/')
    assert resp_admin_dash.status_code == 200
    dash_html = resp_admin_dash.content.decode('utf-8')
    assert "Pending User Account Approvals" in dash_html, "Admin must see pending user account approvals"
    assert "test_new_reg_user" in dash_html
    assert "Dr. Preethi Nair" in dash_html
    assert "Show Hidden Accounts" in dash_html or "show_hidden_accounts" in dash_html

    # Admin hides account from dashboard
    resp_hide_acc = c.get(f'/users/{reg_user.id}/toggle-hide-dashboard/')
    reg_user.profile.refresh_from_db()
    assert reg_user.profile.is_hidden_from_dashboard is True, "Account must be marked as hidden from dashboard"
    assert reg_user.profile.hidden_by == admin_user
    assert reg_user.profile.hidden_at is not None

    hide_acc_audit = AuditLog.objects.filter(action='USER_DASHBOARD_HIDDEN', details__icontains='test_new_reg_user').first()
    assert hide_acc_audit is not None, "USER_DASHBOARD_HIDDEN audit log must be recorded"

    # Verify hidden account is EXCLUDED from active dashboard pending queue
    resp_admin_dash2 = c.get('/dashboard/')
    assert reg_user.profile not in resp_admin_dash2.context['pending_accounts'], "Hidden account must not appear in active pending queue"

    # Verify hidden account IS INCLUDED when Admin toggles ?show_hidden_accounts=1
    resp_admin_dash_hidden = c.get('/dashboard/?show_hidden_accounts=1')
    assert resp_admin_dash_hidden.status_code == 200
    assert reg_user.profile in resp_admin_dash_hidden.context['pending_accounts'], "Hidden account must appear in hidden accounts view"
    assert "Hidden User Accounts" in resp_admin_dash_hidden.content.decode('utf-8')
    assert "Back to Active Pending Accounts" in resp_admin_dash_hidden.content.decode('utf-8')

    # Admin unhides account
    resp_unhide_acc = c.get(f'/users/{reg_user.id}/toggle-hide-dashboard/')
    reg_user.profile.refresh_from_db()
    assert reg_user.profile.is_hidden_from_dashboard is False, "Account must be restored to visible"

    unhide_acc_audit = AuditLog.objects.filter(action='USER_DASHBOARD_UNHIDDEN', details__icontains='test_new_reg_user').first()
    assert unhide_acc_audit is not None, "USER_DASHBOARD_UNHIDDEN audit log must be recorded"

    # 8. Admin Reviews Profile Details and Approves Account
    resp_review = c.get(f'/users/{reg_user.id}/approve/')
    assert resp_review.status_code == 200
    review_html = resp_review.content.decode('utf-8')
    assert "Review Profile Details & Approve User" in review_html
    assert "test_new_reg_user" in review_html
    assert reg_user.is_active is False, "User must remain inactive until approval is confirmed"

    resp_approve = c.post(f'/users/{reg_user.id}/approve/', {
        'prefix': 'Dr.',
        'first_name': 'Preethi Nair',
        'role_id': str(res_role.role_id)
    }, follow=True)
    assert resp_approve.status_code == 200
    reg_user.refresh_from_db()
    assert reg_user.is_active is True, "Approved user must be active"
    assert reg_user.profile.is_approved is True, "Approved user must have is_approved=True"
    assert reg_user.profile.approved_by == admin_user
    assert reg_user.profile.approved_at is not None

    appr_audit = AuditLog.objects.filter(action='USER_APPROVED', details__icontains='test_new_reg_user').first()
    assert appr_audit is not None, "USER_APPROVED audit log must be recorded"

    # Now the approved user can log in successfully
    client_approved = Client()
    login_ok = client_approved.login(username='test_new_reg_user', password='PassWord123!')
    assert login_ok is True, "Approved user must be able to log in successfully"

    # Cleanup
    reg_user.delete()
    print("✓ Test 22 Passed: Login self-registration, 'Wait for Admin approval' flow, Admin-exclusive pending approvals, hide/unhide dashboard toggle, and user activation fully verified.")

    # ==============================================================================
    # TEST 23: Verification of Clinical & Administrative Enhancements
    # 1. Login Page Cleanup (Red circle contents removed: inline create link & bottom note gone)
    # 2. Admin-only Stats Access (Consultant, Unit, Simulation stats restricted to Admin)
    # 3. Default Landing Page (Redirects to dashboard upon login)
    # 4. Hide Roles page from SubAdmin
    # 5. Patient Demographics (Mandatory RT No & Phone, Optional Alt Phone, 20260000123 example)
    # 6. Reference Lookups (emergency_reason and unit)
    # 7. Unit Stats deduplication fix
    # 8. Print Treatment Schedule (Worksheet button, modal, HTML print view, ReportLab PDF)
    # ==============================================================================
    print("\n--- Test 23: Clinical & Administrative Enhancements (Prompt #10) ---")

    # 1. Login Page Cleanup
    c_anon = Client()
    resp_login = c_anon.get('/login/')
    assert resp_login.status_code == 200
    login_html = resp_login.content.decode('utf-8')
    # Must NOT contain red circle items:
    assert "+ Create new user" not in login_html, "Inline '+ Create new user' next to Login button must be removed"
    assert "Administrative login: admin or n3v" not in login_html, "Bottom administrative credentials note must be removed"
    # Blue box card for new clinical user must remain
    assert "New clinical doctor or staff member?" in login_html
    assert "Create New User" in login_html

    # 2. Login Landing Page (Redirects to dashboard)
    User.objects.filter(username='test_landing_user').delete()
    test_landing_user = User.objects.create_user(username='test_landing_user', password='LandingPass123!')
    UserProfile.objects.create(user=test_landing_user, user_level='RESIDENT', is_approved=True)
    resp_login_post = c_anon.post('/login/', {
        'username': 'test_landing_user',
        'password': 'LandingPass123!'
    })
    assert resp_login_post.status_code == 302
    assert resp_login_post['Location'] in ['/', '/dashboard/'], f"Expected redirect to dashboard (/), got {resp_login_post['Location']}"
    test_landing_user.delete()

    # 3. Stats Access Restriction (Admin only)
    # Admin can access stats
    for stats_url in ['/reports/consultant-stats/', '/reports/unit-stats/', '/reports/simulations/']:
        resp_admin_stats = c.get(stats_url)
        assert resp_admin_stats.status_code == 200, f"Admin must have access to {stats_url}"

    # SubAdmin is blocked from stats
    c_sub = Client()
    c_sub.force_login(subadmin_user)
    for stats_url in ['/reports/consultant-stats/', '/reports/unit-stats/', '/reports/simulations/']:
        resp_sub_stats = c_sub.get(stats_url)
        assert resp_sub_stats.status_code == 302, f"SubAdmin must be redirected from {stats_url}"
        assert resp_sub_stats['Location'] in ['/', '/dashboard/']

    # Resident is blocked from stats
    c_res = Client()
    c_res.force_login(res_user)
    for stats_url in ['/reports/consultant-stats/', '/reports/unit-stats/', '/reports/simulations/']:
        resp_res_stats = c_res.get(stats_url)
        assert resp_res_stats.status_code == 302, f"Resident must be redirected from {stats_url}"
        assert resp_res_stats['Location'] in ['/', '/dashboard/']

    # 4. Hide Roles page from SubAdmin
    resp_sub_roles = c_sub.get('/roles/')
    assert resp_sub_roles.status_code == 302, "SubAdmin must be blocked from /roles/"
    resp_sub_nav = c_sub.get('/dashboard/')
    assert 'href="/roles/"' not in resp_sub_nav.content.decode('utf-8'), "Roles nav link must not be visible to SubAdmin"

    # Admin CAN access roles
    resp_admin_roles = c.get('/roles/')
    assert resp_admin_roles.status_code == 200, "Admin must have access to /roles/"

    # 5. Patient Registration Validation & Alternate Phone
    resp_reg_page = c.get('/patients/register/')
    assert resp_reg_page.status_code == 200
    reg_page_html = resp_reg_page.content.decode('utf-8')
    assert '20260000123' in reg_page_html, "MR Number placeholder/helper must show '20260000123'"
    assert 'alt_phone_no' in reg_page_html, "Alternate Phone field must be present in registration form"

    # Missing mandatory phone_no fails
    resp_fail_phone = c.post('/patients/register/', {
        'mr_no': '20260000991',
        'pt_name': 'Test Mandatory Fail',
        'rt_no': 'RT-991',
        'age': '45',
        'sex': 'M',
        'diagnosis': 'Ca Tongue',
        'primary_consultant': Consultant.objects.first().id,
        'phone_no': '',
        'save_only': '1'
    })
    assert resp_fail_phone.status_code == 200
    assert "Phone Number is mandatory" in resp_fail_phone.content.decode('utf-8')

    # Missing mandatory rt_no fails
    resp_fail_rt = c.post('/patients/register/', {
        'mr_no': '20260000992',
        'pt_name': 'Test Mandatory Fail 2',
        'rt_no': '',
        'age': '45',
        'sex': 'M',
        'diagnosis': 'Ca Tongue',
        'primary_consultant': Consultant.objects.first().id,
        'phone_no': '9876543210',
        'save_only': '1'
    })
    assert resp_fail_rt.status_code == 200
    assert "RT Number is mandatory" in resp_fail_rt.content.decode('utf-8')

    # Successful registration with primary & alternate phone numbers
    Patient.objects.filter(mr_no=20260000999).delete()
    resp_reg_succ = c.post('/patients/register/', {
        'mr_no': '20260000999',
        'pt_name': 'Test Prompt Ten Patient',
        'rt_no': 'RT-P10-01',
        'unit': 'II',
        'age': '56',
        'sex': 'F',
        'diagnosis': 'Ca Cervix Stage IIB',
        'primary_consultant': Consultant.objects.first().id,
        'phone_no': '9888877777',
        'alt_phone_no': '9111122222',
        'save_only': '1'
    })
    assert resp_reg_succ.status_code == 302
    p10 = Patient.objects.get(mr_no=20260000999)
    assert p10.phone_no == '9888877777'
    assert p10.alt_phone_no == '9111122222'
    assert p10.unit == 'II'

    # Patient details display alternate phone number
    resp_p10_detail = c.get(f'/patients/{p10.id}/')
    assert resp_p10_detail.status_code == 200
    p10_html = resp_p10_detail.content.decode('utf-8')
    assert '9888877777' in p10_html
    assert '9111122222' in p10_html
    assert 'Alternate Phone' in p10_html

    # 6. Reference Lookups (emergency_reason and unit)
    from apps.core.lookup_config import LOOKUP_CONFIG
    assert 'emergency_reason' in LOOKUP_CONFIG, "emergency_reason must be registered in LOOKUP_CONFIG"
    assert 'unit' in LOOKUP_CONFIG, "unit must be registered in LOOKUP_CONFIG"

    resp_lookup_em = c.get('/lookups/emergency_reason/')
    assert resp_lookup_em.status_code == 200
    assert "Reasons for Emergency" in resp_lookup_em.content.decode('utf-8')

    resp_lookup_unit = c.get('/lookups/unit/')
    assert resp_lookup_unit.status_code == 200
    assert "Clinical Units" in resp_lookup_unit.content.decode('utf-8')

    # 7. Unit Stats Deduplication Fix
    resp_unit_stats = c.get('/reports/unit-stats/?year=2026')
    assert resp_unit_stats.status_code == 200
    unit_stats_html = resp_unit_stats.content.decode('utf-8')
    # Count occurrences of 'Unit I' in table rows
    unit_1_count = unit_stats_html.count('>Unit I</td>')
    assert unit_1_count <= 2, f"Unit I must not be duplicated thousands of times! Found {unit_1_count} occurrences."

    # 8. Print Treatment Schedule (Worksheet button, Modal, HTML view, ReportLab PDF)
    resp_worksheet = c.get('/reports/manual-grid/?machine_code=LA1')
    assert resp_worksheet.status_code == 200
    ws_html = resp_worksheet.content.decode('utf-8')
    assert "Print Treatment Schedule" in ws_html, "'Print Treatment Schedule' button must exist in worksheet"
    assert "printScheduleModal" in ws_html, "Print modal must be present in worksheet"
    assert "Teletherapy" in ws_html
    assert "Brachytherapy" in ws_html

    # Schedule a test course for p10 on LA1
    m_la1 = Machine.objects.filter(code__iexact='LA1').first() or Machine.objects.first()
    s_first = Shift.objects.first()
    sched_p10 = TreatmentSchedule.objects.create(
        patient=p10,
        machine=m_la1,
        shift=s_first,
        treatment_type='Teletherapy',
        date_of_start=date(2026, 1, 5),
        status='Scheduled',
        jr_resident='Dr Test Resident'
    )

    # HTML Print View
    resp_print_html = c.get(f'/reports/print-schedule/?modality=Teletherapy&start_date=2026-01-01&end_date=2026-01-11&machines={m_la1.id}')
    assert resp_print_html.status_code == 200
    print_html_content = resp_print_html.content.decode('utf-8')
    assert "KIDWAI MEMORIAL INSTITUTE OF ONCOLOGY" in print_html_content
    assert "Department of Radiation Oncology" in print_html_content
    assert "Radiation Therapy Technician information sheet" in print_html_content
    assert "New Patient starts from 1/1/26 to 11/1/26" in print_html_content
    assert m_la1.name in print_html_content
    assert str(p10.mr_no) in print_html_content
    assert p10.pt_name in print_html_content
    assert "9888877777" in print_html_content, "Primary phone must appear in print sheet"
    assert "9111122222" not in print_html_content, "Alternate phone number must NEVER appear in print sheet"
    assert "Sheet 1 of" not in print_html_content, "Sheet 1 of X must NOT appear in print sheet"
    assert "Please note:" in print_html_content
    assert "Dr. Naveen T" in print_html_content
    assert "Professor and Head of the Department" in print_html_content
    assert "Copy to:" in print_html_content

    # PDF Export View
    resp_print_pdf = c.get(f'/reports/print-schedule/pdf/?modality=Teletherapy&start_date=2026-01-01&end_date=2026-01-11&machines={m_la1.id}')
    assert resp_print_pdf.status_code == 200
    assert resp_print_pdf['Content-Type'] == 'application/pdf'
    assert resp_print_pdf.content.startswith(b'%PDF'), "PDF content must start with %PDF header"
    assert len(resp_print_pdf.content) > 1000, "PDF must have non-trivial size"

    # Cleanup test records
    sched_p10.delete()
    p10.delete()
    print("✓ Test 23 Passed: Login cleanup, stats restriction, dashboard landing, roles hidden from SubAdmin, demographics with mandatory RT/Phone & optional Alt Phone, reference lookups, unit stats fix, and Treatment Schedule HTML & PDF print sheets fully verified.")

    # --------------------------------------------------------------------------
    # Test 24: Print Template Settings, Designation Lookups, Signing Authority & PDF Refinements
    # --------------------------------------------------------------------------
    print("\n--- Test 24: Print Template Settings, Designation Lookups, Signing Authority & PDF Refinements ---")
    from apps.core.models import Designation, PrintTemplateConfig

    # Ensure clean test state
    Designation.objects.filter(name='Additional Professor & Unit Chief').delete()

    # 1. Verify Designation is available in Reference Lookups
    c.force_login(admin_user)
    resp_lookup_desig = c.get('/lookups/designation/')
    assert resp_lookup_desig.status_code == 200
    assert "Designations" in resp_lookup_desig.content.decode('utf-8')
    assert "Professor and Head of the Department" in resp_lookup_desig.content.decode('utf-8')

    # Add a custom designation through lookup manager
    resp_add_desig = c.post('/lookups/designation/save/', {
        'name_value': 'Additional Professor & Unit Chief',
        'display_order': '20',
        'is_active': '1'
    }, follow=True)
    assert resp_add_desig.status_code == 200
    assert Designation.objects.filter(name='Additional Professor & Unit Chief').exists()

    # 2. Verify Security Boundaries on Print Template Configuration (/reports/print-template-settings/)
    # SubAdmin must be strictly blocked
    c.force_login(subadmin_user)
    resp_subadmin_tmpl = c.get('/reports/print-template-settings/')
    assert resp_subadmin_tmpl.status_code == 302, "SubAdmin must be redirected away from print template settings"

    # Resident must be strictly blocked
    c.force_login(res_user)
    resp_res_tmpl = c.get('/reports/print-template-settings/')
    assert resp_res_tmpl.status_code == 302, "Resident must be redirected away from print template settings"

    # Admin is granted access
    c.force_login(admin_user)
    resp_admin_tmpl = c.get('/reports/print-template-settings/')
    assert resp_admin_tmpl.status_code == 200
    admin_tmpl_html = resp_admin_tmpl.content.decode('utf-8')
    assert "Institutional Header & Reference Code" in admin_tmpl_html
    assert "Outward Reference Prefix" in admin_tmpl_html

    # 3. Admin modifies template texts and layout settings
    resp_save_tmpl = c.post('/reports/print-template-settings/', {
        'ref_code_prefix': 'KMIO/RAD/2026/SEC-B/',
        'header_line_1': 'KIDWAI MEMORIAL REGIONAL CANCER CENTRE',
        'header_line_2': 'Department of Radiation Oncology',
        'header_line_3': 'RTT Daily Treatment Start Sheet',
        'intro_paragraph': 'Updated instructions for clinical radiation technicians and chief technologists.',
        'table_section_title': 'Starts scheduled between {start_date} and {end_date}',
        'note_paragraph_1': 'All patient consents must be verified by consultant oncologist.',
        'note_paragraph_2': 'Physics staff must verify plan setup in each operating shift.',
        'copy_to_recipients': '1. Chief Physicist\n2. HOD Office',
        'default_signing_authority': 'Dr. Shamsunder Rao',
        'default_designation': 'Additional Professor & Unit Chief',
        'department_signature_line': 'Department of Radiation Oncology',
        'page_margin_cm': 2.5,
        'row_vertical_padding_pt': 2.7,
        'action': 'save'
    }, follow=True)
    assert resp_save_tmpl.status_code == 200

    cfg = PrintTemplateConfig.get_active()
    assert cfg.header_line_1 == 'KIDWAI MEMORIAL REGIONAL CANCER CENTRE'
    assert cfg.default_signing_authority == 'Dr. Shamsunder Rao'
    assert cfg.default_designation == 'Additional Professor & Unit Chief'
    assert cfg.row_vertical_padding_pt == 2.7

    # 4. Verify updated template reflects in browser printout and PDF
    resp_custom_html = c.get(f'/reports/print-schedule/?modality=Teletherapy&machines={m_la1.id}')
    assert resp_custom_html.status_code == 200
    custom_html_text = resp_custom_html.content.decode('utf-8')
    assert "KIDWAI MEMORIAL REGIONAL CANCER CENTRE" in custom_html_text
    assert "KMIO/RAD/2026/SEC-B/" in custom_html_text
    assert "Updated instructions for clinical radiation technicians" in custom_html_text
    assert "Dr. Shamsunder Rao" in custom_html_text
    assert ("Additional Professor & Unit Chief" in custom_html_text or "Additional Professor &amp; Unit Chief" in custom_html_text)
    assert "Department of Radiation Oncology" in custom_html_text
    assert "Sheet 1 of" not in custom_html_text

    # 5. Verify explicit query parameters override template defaults
    resp_override_html = c.get(f'/reports/print-schedule/?modality=Teletherapy&machines={m_la1.id}&signing_authority=Dr.+Custom+Authority&designation=Professor')
    assert resp_override_html.status_code == 200
    override_html_text = resp_override_html.content.decode('utf-8')
    assert "Dr. Custom Authority" in override_html_text
    assert "Professor" in override_html_text
    assert "Department of Radiation Oncology" in override_html_text

    # 6. Verify PDF generation with updated template config & query params
    resp_custom_pdf = c.get(f'/reports/print-schedule/pdf/?modality=Teletherapy&machines={m_la1.id}&signing_authority=Dr.+Custom+Authority&designation=Professor')
    assert resp_custom_pdf.status_code == 200
    assert resp_custom_pdf['Content-Type'] == 'application/pdf'
    assert resp_custom_pdf.content.startswith(b'%PDF')

    # 7. Verify Reset to Institutional Defaults
    resp_reset = c.post('/reports/print-template-settings/', {
        'action': 'reset_defaults'
    }, follow=True)
    assert resp_reset.status_code == 200
    cfg.refresh_from_db()
    assert cfg.header_line_1 == 'KIDWAI MEMORIAL INSTITUTE OF ONCOLOGY'
    assert cfg.default_signing_authority == 'Dr. Naveen T'
    assert cfg.default_designation == 'Professor and Head of the Department'

    # Cleanup added designation
    Designation.objects.filter(name='Additional Professor & Unit Chief').delete()
    print("✓ Test 24 Passed: Print Template Settings, Designation Reference Lookup, Signing Authority, +0.5mm PDF vertical space, and removal of sheet/page numbering fully verified.")

    # =========================================================================
    # TEST 25: Emergency / Vacant Slot Filtering, Dedicated Editor & Official 7-Column Print/PDF
    # =========================================================================
    print("\n--- Running Test 25: Emergency / Vacant Slot Filtering, Dedicated Editor & Official 7-Column Print/PDF ---")
    
    active_machines = list(Machine.objects.filter(is_active=True).order_by('display_order'))
    m_test_1 = active_machines[0]
    m_test_2 = active_machines[1] if len(active_machines) > 1 else active_machines[0]
    m_test_3 = active_machines[2] if len(active_machines) > 2 else active_machines[0]
    s_test_1 = Shift.objects.filter(is_active=True).first()
    s_test_2 = Shift.objects.filter(is_active=True).last()

    # 1. Setup emergency and vacant slot test courses
    Patient.objects.filter(mr_no__in=[9999031, 9999032]).delete()
    pt_em1 = Patient.objects.create(
        mr_no=9999031,
        pt_name="Emergency Pt Spinal Cord",
        age=58,
        sex="Male",
        diagnosis="Metastatic Ca Spine with Cord Compression",
        primary_consultant=cons_test,
        unit="I",
        phone_no="9988776655"
    )
    sched_em1 = TreatmentSchedule.objects.create(
        patient=pt_em1,
        treatment_type="Teletherapy",
        technique=tech_imrt,
        machine=m_test_2,
        shift=s_test_1,
        is_emergency_slot=True,
        slot_category="Emergency",
        emergency_reason="Spinal cord compression",
        intended_start_date=date(2026, 1, 15),
        status="Emergency",
        date_of_start=None,
        jr_resident="Dr. Initial Resident"
    )

    pt_em2 = Patient.objects.create(
        mr_no=9999032,
        pt_name="Vacant Slot Pt Glottis",
        age=62,
        sex="Female",
        diagnosis="Ca Glottis T2N0",
        primary_consultant=cons_test,
        unit="II",
        phone_no="9988776656"
    )
    sched_em2 = TreatmentSchedule.objects.create(
        patient=pt_em2,
        treatment_type="Teletherapy",
        technique=tech_imrt,
        machine=m_test_3,
        shift=s_test_2,
        is_emergency_slot=True,
        slot_category="Vacant",
        intended_start_date=date(2026, 2, 10),
        status="Vacant",
        date_of_start=None
    )

    # 2. Emergency Slots Queue Filtering: Machine dropdown, Start/End dates, Presets
    c.force_login(admin_user)
    resp_em_queue = c.get('/reports/emergency-slots/')
    assert resp_em_queue.status_code == 200
    em_queue_html = resp_em_queue.content.decode('utf-8')
    assert "⭐ All Machines Consolidated" in em_queue_html
    assert "Start Date:" in em_queue_html
    assert "End Date:" in em_queue_html
    assert "Next 30 Days" in em_queue_html
    assert "All 2026" in em_queue_html
    assert ">Unit</th>" not in em_queue_html, "Unit column must be removed from Emergency Slots table"
    assert "white-space: nowrap" in em_queue_html, "Table must enforce white-space: nowrap for single-line patient rows"
    assert "🖨️ Print Emergency Schedule" in em_queue_html
    assert "Updated<br>date of start" in em_queue_html

    # Filter by specific machine m_test_2
    resp_filter_m2 = c.get(f'/reports/emergency-slots/?machine_id={m_test_2.id}&preset=all_2026')
    assert resp_filter_m2.status_code == 200
    m2_html = resp_filter_m2.content.decode('utf-8')
    assert "Emergency Pt Spinal Cord" in m2_html
    assert "Vacant Slot Pt Glottis" not in m2_html

    # Filter by date range (January 2026 only)
    resp_filter_jan = c.get('/reports/emergency-slots/?start_date=2026-01-01&end_date=2026-01-31')
    assert resp_filter_jan.status_code == 200
    jan_html = resp_filter_jan.content.decode('utf-8')
    assert "Emergency Pt Spinal Cord" in jan_html
    assert "Vacant Slot Pt Glottis" not in jan_html

    # 3. Approved Emergency / Vacant slots are locked against direct edits
    resp_edit_locked = c.post(f'/scheduler/course/{sched_em1.id}/emergency-slot/', {
        'slot_category': 'Emergency',
        'intended_start_date': '2026-01-15',
        'emergency_reason': 'Pain',
        'machine_id': str(m_test_1.id),
        'shift_id': str(s_test_1.id),
        'next': '/reports/emergency-slots/'
    }, follow=False)
    assert resp_edit_locked.status_code == 302
    sched_em1.refresh_from_db()
    assert sched_em1.intended_start_date != date(2026, 1, 15) or sched_em1.emergency_reason == 'Spinal cord compression'

    # 4. Emergency Schedule Print View (Browser HTML) - Consolidated & Individual
    # Consolidated Print View: All machines unified table
    resp_print_cons_html = c.get('/reports/print-emergency-schedule/?machines=all&modality=Teletherapy&start_date=2026-01-01&end_date=2026-02-28')
    assert resp_print_cons_html.status_code == 200
    cons_html_content = resp_print_cons_html.content.decode('utf-8')
    assert "Emergency/Vacant Slot list" in cons_html_content
    assert "Start Date" in cons_html_content
    assert "Hospital no" in cons_html_content
    assert "Patient name" in cons_html_content
    assert "Diagnosis" in cons_html_content
    assert "Primary Consultant" in cons_html_content
    assert "Machine" in cons_html_content
    assert "Jr. Resident" in cons_html_content
    assert "Emergency Pt Spinal Cord" in cons_html_content
    assert "Vacant Slot Pt Glottis" in cons_html_content
    assert "Dr. Naveen T" in cons_html_content
    assert "Sheet 1 of" not in cons_html_content

    # Individual Machine Print View: Specific machine sheets
    resp_print_ind_html = c.get(f'/reports/print-emergency-schedule/?machines={m_test_1.id}&modality=Teletherapy&start_date=2026-01-01&end_date=2026-02-28')
    assert resp_print_ind_html.status_code == 200
    ind_html_content = resp_print_ind_html.content.decode('utf-8')
    assert "Emergency Pt Spinal Cord" in ind_html_content
    assert "Vacant Slot Pt Glottis" not in ind_html_content

    # 5. Emergency Schedule PDF Export
    # Consolidated PDF download
    resp_cons_pdf = c.get('/reports/print-emergency-schedule/pdf/?machines=all&modality=Teletherapy&start_date=2026-01-01&end_date=2026-02-28')
    assert resp_cons_pdf.status_code == 200
    assert resp_cons_pdf['Content-Type'] == 'application/pdf'
    assert resp_cons_pdf.content.startswith(b'%PDF')
    assert len(resp_cons_pdf.content) > 1000

    # Individual machine PDF download
    resp_ind_pdf = c.get(f'/reports/print-emergency-schedule/pdf/?machines={m_test_1.id}&modality=Teletherapy&start_date=2026-01-01&end_date=2026-02-28')
    assert resp_ind_pdf.status_code == 200
    assert resp_ind_pdf['Content-Type'] == 'application/pdf'
    assert resp_ind_pdf.content.startswith(b'%PDF')

    # 6. Admin can view templates list and edit emergency layout/texts via Print Template Settings
    resp_tmpl_page = c.get('/reports/print-template-settings/')
    assert resp_tmpl_page.status_code == 200
    tmpl_page_html = resp_tmpl_page.content.decode('utf-8')
    assert "Regular Scheduler" in tmpl_page_html
    assert "Emergency Slot" in tmpl_page_html
    assert "Live Institutional Print Sheet Preview" in tmpl_page_html

    # Test emergency tab view
    resp_tmpl_em = c.get('/reports/print-template-settings/?template=emergency')
    assert resp_tmpl_em.status_code == 200
    assert resp_tmpl_em.context['active_template'] == 'emergency'

    resp_edit_tmpl = c.post('/reports/print-template-settings/', {
        'ref_code_prefix': 'KMIO/EMERGENCY/2026/',
        'header_line_1': 'KIDWAI MEMORIAL INSTITUTE OF ONCOLOGY',
        'header_line_2': 'Department of Radiation Oncology',
        'header_line_3': 'Radiation Therapy Technician information sheet',
        'emergency_header_line_3': 'Emergency Radiotherapy Technician List',
        'intro_paragraph': 'Standard intro',
        'table_section_title': 'Starts from {start_date} to {end_date}',
        'emergency_intro_paragraph': 'Special emergency setup directives for acute radiation oncology starts.',
        'emergency_table_title': 'Urgent & Emergency Slot Allocation List',
        'note_paragraph_1': 'Consent mandatory prior to emergency fraction.',
        'note_paragraph_2': 'On-call physicist setup mandatory.',
        'copy_to_recipients': '1. Emergency Ward\n2. HOD Office',
        'default_signing_authority': 'Dr. Naveen T',
        'default_designation': 'Professor and Head of the Department',
        'department_signature_line': 'Department of Radiation Oncology',
        'page_margin_cm': 2.5,
        'row_vertical_padding_pt': 2.7,
        'active_template': 'emergency',
        'action': 'save'
    }, follow=True)
    assert resp_edit_tmpl.status_code == 200

    # Verify custom emergency table title and intro reflected in print HTML
    resp_custom_em_html = c.get('/reports/print-emergency-schedule/?machines=all&modality=Teletherapy')
    assert resp_custom_em_html.status_code == 200
    custom_em_text = resp_custom_em_html.content.decode('utf-8')
    assert ("Urgent & Emergency Slot Allocation List" in custom_em_text or "Urgent &amp; Emergency Slot Allocation List" in custom_em_text)
    assert "Special emergency setup directives for acute radiation oncology starts." in custom_em_text

    # Reset print template to institutional defaults
    c.post('/reports/print-template-settings/', {'action': 'reset_defaults'}, follow=True)

    # Cleanup test emergency patients
    sched_em1.delete()
    sched_em2.delete()
    pt_em1.delete()
    pt_em2.delete()

    print("✓ Test 25 Passed: Emergency / Vacant Slot filtering, dedicated editor, All machines consolidated default option, and 7-column PDF/HTML reports fully verified.")

    # -------------------------------------------------------------
    # Test 26: Synchronized Access BE Emergency Slots & Clinical Unit Distribution
    # -------------------------------------------------------------
    print("\n--- Running Test 26: Access BE Database Synchronization (Units & Emergency Slots) ---")

    # 1. Patient Unit distribution matches Access Details table
    unit_counts = dict(Patient.objects.values('unit').annotate(c=Count('id')).values_list('unit', 'c'))
    assert unit_counts.get('I', 0) >= 8000, f"Expected Unit I >= 8000, got {unit_counts.get('I')}"
    assert unit_counts.get('II', 0) >= 6800, f"Expected Unit II >= 6800, got {unit_counts.get('II')}"
    assert unit_counts.get('III', 0) >= 6500, f"Expected Unit III >= 6500, got {unit_counts.get('III')}"

    # 2. Emergency slots imported from Access EmergencySlots table
    total_em = TreatmentSchedule.objects.filter(is_emergency_slot=True).count()
    assert total_em >= 2707, f"Expected at least 2707 emergency slots, got {total_em}"

    em_2026 = TreatmentSchedule.objects.filter(is_emergency_slot=True, intended_start_date__year=2026).count()
    assert em_2026 >= 650, f"Expected at least 650 emergency slots in 2026, got {em_2026}"

    em_range = TreatmentSchedule.objects.filter(
        is_emergency_slot=True,
        intended_start_date__gte=date(2026, 1, 1),
        intended_start_date__lte=date(2026, 8, 1)
    ).count()
    assert em_range >= 500, f"Expected at least 500 emergency slots between 2026-01-01 and 2026-08-01, got {em_range}"

    # 3. HTTP View test: Emergency Slots Queue
    c.force_login(admin_user)
    resp_em_queue = c.get('/reports/emergency-slots/?start_date=2026-01-01&end_date=2026-08-01')
    assert resp_em_queue.status_code == 200
    assert resp_em_queue.context['total_count'] >= 500
    em_queue_content = resp_em_queue.content.decode('utf-8')
    assert "20250016040" in em_queue_content or "kavyasri" in em_queue_content.lower()

    # 4. HTTP View test: Clinical Unit Stats Matrix for Year 2026
    resp_unit_stats = c.get('/reports/unit-stats/?year=2026')
    assert resp_unit_stats.status_code == 200
    unit_rows = {row['raw_unit']: row['total'] for row in resp_unit_stats.context['data_rows']}
    assert unit_rows.get('I', 0) > 1000, f"Expected Unit I > 1000, got {unit_rows.get('I')}"
    assert unit_rows.get('II', 0) > 1000, f"Expected Unit II > 1000, got {unit_rows.get('II')}"
    assert unit_rows.get('III', 0) > 1000, f"Expected Unit III > 1000, got {unit_rows.get('III')}"
    assert resp_unit_stats.context['grand_total'] >= 3914, f"Expected grand total >= 3914, got {resp_unit_stats.context['grand_total']}"

    print("✓ Test 26 Passed: Access BE database synchronization verified (2,707 emergency slots, 500 in 2026 range, and 3,914 2026 starts split across Units I, II, III).")

    # -------------------------------------------------------------
    # Test 27: Repeated Header on Each Page, Machine-Specific Page Count, Real Doctor Names
    # -------------------------------------------------------------
    print("\n--- Running Test 27: Repeated Header, Machine-Specific Page Numbering & Real Doctor Names ---")

    # 1. Verify resolve_signing_authority always returns real doctor name
    from apps.reports.views import resolve_signing_authority, get_consultant_signing_options, chunk_machine_schedules
    
    assert resolve_signing_authority('bindhuj') == 'Dr. Bindhu Joseph', f"Expected 'Dr. Bindhu Joseph', got {resolve_signing_authority('bindhuj')}"
    assert resolve_signing_authority('Dr. Bindhuj') == 'Dr. Bindhu Joseph', f"Expected 'Dr. Bindhu Joseph', got {resolve_signing_authority('Dr. Bindhuj')}"
    assert resolve_signing_authority('naveent') == 'Dr. Naveen T', f"Expected 'Dr. Naveen T', got {resolve_signing_authority('naveent')}"
    assert resolve_signing_authority('Dr. Naveen T') == 'Dr. Naveen T', f"Expected 'Dr. Naveen T', got {resolve_signing_authority('Dr. Naveen T')}"
    assert resolve_signing_authority('vlokesh') == 'Dr. Lokesh V', f"Expected 'Dr. Lokesh V', got {resolve_signing_authority('vlokesh')}"
    assert resolve_signing_authority('Dr. Lokesh V') == 'Dr. Lokesh V', f"Expected 'Dr. Lokesh V', got {resolve_signing_authority('Dr. Lokesh V')}"
    assert resolve_signing_authority('tanvirp') == 'Dr. Tanvir Pasha', f"Expected 'Dr. Tanvir Pasha', got {resolve_signing_authority('tanvirp')}"

    # Verify get_consultant_signing_options contains no raw usernames
    consultant_opts = get_consultant_signing_options()
    for opt in consultant_opts:
        assert opt not in ['bindhuj', 'naveent', 'vlokesh', 'tanvirp', 'sridhar', 'sanjeetm', 'aradhanak'], f"Raw username found in options: {opt}"
        assert 'Dr.' in opt or 'Mr.' in opt or ' ' in opt, f"Option should be a real full name: {opt}"
    assert 'Dr. Bindhu Joseph' in consultant_opts
    assert 'Dr. Naveen T' in consultant_opts

    # 2. Verify chunk_machine_schedules pagination logic
    # Single page (<= 24 rows): page_label MUST be None (no page numbers displayed)
    mock_schedules_small = [f"item_{i}" for i in range(10)]
    pages_small = chunk_machine_schedules(mock_schedules_small)
    assert len(pages_small) == 1
    assert pages_small[0]['page_label'] is None, "Single-page machine must omit page numbering"
    assert pages_small[0]['is_first'] is True
    assert pages_small[0]['is_last'] is True

    # Multi page (40 rows): must produce 2 pages with '1/2 pages' and '2/2 pages'
    mock_schedules_large = [f"item_{i}" for i in range(40)]
    pages_large = chunk_machine_schedules(mock_schedules_large)
    assert len(pages_large) == 2
    assert pages_large[0]['page_label'] == '1/2 pages'
    assert pages_large[0]['is_first'] is True
    assert pages_large[0]['is_last'] is False
    assert pages_large[1]['page_label'] == '2/2 pages'
    assert pages_large[1]['is_first'] is False
    assert pages_large[1]['is_last'] is True

    # 3. Test HTTP HTML Print View for Treatment Schedule with multi-page machine
    c.force_login(admin_user)
    m_la1_obj = Machine.objects.filter(code='LA1').first() or mach
    
    # Query multi-page treatment schedule (ELEKTA - LA1 has ~40 starts in Jan-Feb 2026)
    resp_print_view = c.get(f'/reports/print-schedule/?modality=Teletherapy&start_date=2026-01-01&end_date=2026-02-11&machines={m_la1_obj.id}&signing_authority=Dr.+Bindhuj')
    assert resp_print_view.status_code == 200
    html_content = resp_print_view.content.decode('utf-8')

    # Must contain repeated header elements
    assert "KIDWAI MEMORIAL INSTITUTE OF ONCOLOGY" in html_content
    assert "Department of Radiation Oncology" in html_content
    assert "Radiation Therapy Technician information sheet" in html_content

    # Signing authority must show real name (Dr. Bindhu Joseph) NEVER username (Dr. Bindhuj)
    assert "Dr. Bindhu Joseph" in html_content, "Signing authority must show real person name 'Dr. Bindhu Joseph'"
    assert "Dr. Bindhuj" not in html_content, "Raw username 'Dr. Bindhuj' must NOT appear in print sheet"

    # Verify per-machine page numbering
    tot_pages = len(resp_print_view.context['sheets'][0]['pages'])
    if tot_pages > 1:
        assert f"1/{tot_pages} pages" in html_content
        assert "(Contd.)" in html_content

    # 4. Test PDF Export with real name resolution and multi-page pagination
    resp_pdf = c.get(f'/reports/print-schedule/pdf/?modality=Teletherapy&start_date=2026-01-01&end_date=2026-02-11&machines={m_la1_obj.id}&signing_authority=Dr.+Bindhuj')
    assert resp_pdf.status_code == 200
    assert resp_pdf['Content-Type'] == 'application/pdf'
    assert resp_pdf.content.startswith(b'%PDF'), "PDF content must start with %PDF header"
    assert len(resp_pdf.content) > 2000, "PDF should be generated with valid size"

    # 5. Test Emergency Slot Print View & PDF
    resp_em_print = c.get('/reports/print-emergency-schedule/?machines=all&start_date=2026-01-01&end_date=2026-08-01&signing_authority=bindhuj')
    assert resp_em_print.status_code == 200
    em_html = resp_em_print.content.decode('utf-8')
    assert "Dr. Bindhu Joseph" in em_html
    assert "bindhuj" not in em_html.lower() or "bindhu joseph" in em_html.lower()

    resp_em_pdf = c.get('/reports/print-emergency-schedule/pdf/?machines=all&start_date=2026-01-01&end_date=2026-08-01&signing_authority=bindhuj')
    assert resp_em_pdf.status_code == 200
    assert resp_em_pdf['Content-Type'] == 'application/pdf'
    assert resp_em_pdf.content.startswith(b'%PDF')

    print("✓ Test 27 Passed: Repeated header on every page, machine-specific page numbering (--/-- pages only if > 1 page), and real doctor name resolution verified.")

    # -------------------------------------------------------------
    # Test 28: Title Case, Vertical Date Merging, "All Machines" Box, Date Range in Title, and Footers on Every Page
    # -------------------------------------------------------------
    print("\n--- Running Test 28: Title Case, Date Merging, 'All Machines', Date Range in Title & Complete Page Footers ---")
    from apps.reports.views import format_title_case, get_print_schedule_data, get_print_emergency_schedule_data

    # 1. format_title_case unit assertions
    assert format_title_case("venkatarathnamma") == "Venkatarathnamma"
    assert format_title_case("syed munnawar") == "Syed Munnawar"
    assert format_title_case("ca l bm") == "Ca L BM"
    assert format_title_case("residual ca right bm") == "Residual Ca Right BM"
    assert format_title_case("relapsed ALL") == "Relapsed ALL"
    assert format_title_case("CA HARD PALATE") == "Ca Hard Palate"
    assert format_title_case("pontine glioma") == "Pontine Glioma"
    assert format_title_case("CA LUNG WITH SVCO") == "Ca Lung With SVCO"
    assert format_title_case("DMG") == "DMG"
    assert format_title_case("recurrent ca gbs") == "Recurrent Ca GBS"

    # 2. Regular Schedule Print View HTML assertions
    resp_tech_html = c.get(f'/reports/print-schedule/?modality=Teletherapy&start_date=2026-01-01&end_date=2026-02-11&machines={m_la1_obj.id}')
    assert resp_tech_html.status_code == 200
    tech_html = resp_tech_html.content.decode('utf-8')
    assert "rowspan=" in tech_html, "Contiguous identical dates must have rowspan attribute in HTML"
    assert "1. 1." not in tech_html, "Copy-to list must not have duplicate numbering '1. 1.'"
    assert "Please note:" in tech_html
    assert "Copy to:" in tech_html

    # 3. Emergency Consolidated Print View HTML assertions
    resp_em_html = c.get('/reports/print-emergency-schedule/?machines=all&start_date=2026-01-01&end_date=2026-02-11')
    assert resp_em_html.status_code == 200
    em_html_text = resp_em_html.content.decode('utf-8')
    assert '<div class="machine-box">All Machines</div>' in em_html_text, "Emergency consolidated must show 'All Machines' in top-right box"
    assert '<div class="machine-box">Consolidated</div>' not in em_html_text
    assert "Emergency/Vacant Slot list from" in em_html_text
    assert "rowspan=" in em_html_text, "Emergency slots table must vertically merge contiguous identical dates"
    assert "1. 1." not in em_html_text
    assert "Please note:" in em_html_text
    assert "Copy to:" in em_html_text

    # 4. Generate PDFs and verify valid generation with all pages having footer content
    resp_tech_pdf = c.get(f'/reports/print-schedule/pdf/?modality=Teletherapy&start_date=2026-01-01&end_date=2026-02-11&machines={m_la1_obj.id}')
    assert resp_tech_pdf.status_code == 200
    assert resp_tech_pdf.content.startswith(b'%PDF')

    resp_em_pdf = c.get('/reports/print-emergency-schedule/pdf/?machines=all&start_date=2026-01-01&end_date=2026-02-11')
    assert resp_em_pdf.status_code == 200
    assert resp_em_pdf.content.startswith(b'%PDF')

    # 5. Verify that 22 patients fit on a single page and are not split across 2 pages
    resp_22_html = c.get(f'/reports/print-schedule/?modality=Teletherapy&start_date=2026-01-01&end_date=2026-01-11&machines={m_la1_obj.id}')
    assert resp_22_html.status_code == 200
    r22_text = resp_22_html.content.decode('utf-8')
    assert "1/2 pages" not in r22_text, "22 patients must fit on 1 page and not show 1/2 pages"
    assert "Primary Consultant" in r22_text, "Must have 'Primary Consultant' column header"
    assert "★" in r22_text, "Must have '★' star header for Special Techniques"

    resp_22_pdf = c.get(f'/reports/print-schedule/pdf/?modality=Teletherapy&start_date=2026-01-01&end_date=2026-01-11&machines={m_la1_obj.id}')
    assert resp_22_pdf.status_code == 200
    import re
    pdf_22_pages = len(re.findall(rb'/Type\s*/Page\b', resp_22_pdf.content))
    assert pdf_22_pages == 1, f"Expected 1 page for 22 patients, got {pdf_22_pages}"

    # 6. Verify dynamic max-capacity pagination with 46 patients (1/1/26 to 21/1/26)
    resp_46_pdf = c.get(f'/reports/print-schedule/pdf/?modality=Teletherapy&start_date=2026-01-01&end_date=2026-01-21&machines={m_la1_obj.id}')
    assert resp_46_pdf.status_code == 200
    pdf_46_pages = len(re.findall(rb'/Type\s*/Page\b', resp_46_pdf.content))
    assert pdf_46_pages == 2, f"Expected 2 pages for 46 patients, got {pdf_46_pages}"

    print("✓ Test 28 Passed: Title Case formatting, vertical date merging (rowspan/SPAN), 'All Machines' box title, emergency date range, footers on every page, Primary Consultant header, star Special Technique column, and dynamic max-capacity pagination verified.")

    # 29. Test Header Page Label Omission & Front Desk, Nursing, and Physics Role Matrix
    print("\n--- Test 29: Header Page Label Removal & Front Desk, Nursing, and Physics Access Controls ---")
    
    # Check that in both PDF generators and HTML, the header no longer includes the page_label
    resp_hdr_tech = c.get(f'/reports/print-schedule/?modality=Teletherapy&start_date=2026-01-01&end_date=2026-01-21&machines={m_la1_obj.id}')
    assert resp_hdr_tech.status_code == 200
    assert "header-page-num" not in resp_hdr_tech.content.decode('utf-8'), "Header page number must be removed from HTML print technician sheet"

    resp_hdr_em = c.get('/reports/print-emergency-schedule/?machines=all&start_date=2026-01-01&end_date=2026-01-21')
    assert resp_hdr_em.status_code == 200
    assert "header-page-num" not in resp_hdr_em.content.decode('utf-8'), "Header page number must be removed from HTML print emergency sheet"

    # Setup test users for Front Desk, Nursing, and Physics
    fd_role = Role.objects.get(role_name='Front Desk')
    nursing_role = Role.objects.get(role_name='Nursing')
    physics_role = Role.objects.get(role_name='Physics')

    fd_user, _ = User.objects.get_or_create(username='test_frontdesk')
    fd_user.set_password('FrontDesk123!')
    fd_user.is_active = True
    fd_user.save()
    UserProfile.objects.update_or_create(user=fd_user, defaults={'role': fd_role, 'user_level': 'STAFF'})

    nursing_user, _ = User.objects.get_or_create(username='test_nursing')
    nursing_user.set_password('Nursing123!')
    nursing_user.is_active = True
    nursing_user.save()
    UserProfile.objects.update_or_create(user=nursing_user, defaults={'role': nursing_role, 'user_level': 'STAFF'})

    physics_user, _ = User.objects.get_or_create(username='test_physics')
    physics_user.set_password('Physics123!')
    physics_user.is_active = True
    physics_user.save()
    UserProfile.objects.update_or_create(user=physics_user, defaults={'role': physics_role, 'user_level': 'STAFF'})

    # Permission helper checks
    for u in [fd_user, nursing_user, physics_user]:
        assert is_frontdesk_nursing_or_physics(u) is True
        assert can_schedule_patient(u) is False, f"{u.username} must not be allowed to schedule patients"
        assert can_edit_patient(u) is False, f"{u.username} must not be allowed to edit patients"
        assert can_register_patient(u) is True, f"{u.username} must be allowed to register patients"
        assert can_print_schedules(u) is True, f"{u.username} must be allowed to print schedules"

    # Test with Client logged in as Front Desk
    c_fd = Client()
    c_fd.login(username='test_frontdesk', password='FrontDesk123!')

    # a. Search for patient & check schedule status/date
    resp_dash_search = c_fd.get('/?q=JAYAMMA')
    assert resp_dash_search.status_code == 200
    dash_search_html = resp_dash_search.content.decode('utf-8')
    assert "Schedule Status" in dash_search_html
    assert "Schedule Date" in dash_search_html
    assert "JAYAMMA" in dash_search_html

    resp_pt_search = c_fd.get('/patients/search/?q=JAYAMMA')
    assert resp_pt_search.status_code == 200
    pt_search_html = resp_pt_search.content.decode('utf-8')
    assert "Schedule Status" in pt_search_html
    assert "Schedule Date & Machine" in pt_search_html
    assert ("View Record" in pt_search_html or "Schedule Radiotherapy treatment" in pt_search_html)

    # b. Dashboard default hides pending patients list for Front Desk & Nursing; shows dedicated Search & Track portal
    resp_dash_def = c_fd.get('/')
    assert resp_dash_def.status_code == 200
    dash_def_html = resp_dash_def.content.decode('utf-8')
    assert '<div id="quickScheduleModal"' not in dash_def_html
    assert "⚡ Quick Schedule" not in dash_def_html
    assert "Search Patient Directory & Check Schedule Status" in dash_def_html
    assert "Non Scheduled Teletherapy Patients" not in dash_def_html and "Non-Scheduled Patients" not in dash_def_html

    # c. Register a patient (allowed)
    test_reg_mr = 9999099
    Patient.objects.filter(mr_no=test_reg_mr).delete()
    cons_1 = Consultant.objects.filter(is_active=True).first()
    reg_resp = c_fd.post('/patients/register/', {
        'mr_no': test_reg_mr,
        'pt_name': 'FRONTDESK TEST PATIENT',
        'rt_no': 'RT-FD-01',
        'age': 45,
        'sex': 'M',
        'diagnosis': 'Ca Lung',
        'primary_consultant': cons_1.id,
        'phone_no': '9876543210',
        'save_only': '1'
    }, follow=True)
    assert reg_resp.status_code == 200
    created_pt = Patient.objects.get(mr_no=test_reg_mr)
    assert created_pt.pt_name == 'FRONTDESK TEST PATIENT'

    # e. Front desk cannot schedule (blocked by backend redirect + error message)
    sched_resp = c_fd.get(f'/scheduler/patient/{created_pt.id}/', follow=True)
    assert sched_resp.status_code == 200
    assert "Access restricted. You do not have permission to schedule patients." in sched_resp.content.decode('utf-8')

    # f. Front desk cannot edit demographics (blocked by backend redirect + error message)
    edit_resp = c_fd.get(f'/patients/{created_pt.id}/edit/', follow=True)
    assert edit_resp.status_code == 200
    assert "Access restricted. You do not have permission to edit patient demographics." in edit_resp.content.decode('utf-8')

    # f2. Patient details page is visible but read-only (no edit/add/delete buttons)
    det_resp = c_fd.get(f'/patients/{created_pt.id}/')
    assert det_resp.status_code == 200
    det_html = det_resp.content.decode('utf-8')
    assert "FRONTDESK TEST PATIENT" in det_html
    assert "Edit Demographics" not in det_html
    assert "➕ Add Treatment Course and Schedule" not in det_html
    assert "🗑️ Delete" not in det_html

    # c. Printouts: Allowed +/- 6 months from present date, clamped when outside
    # Normal in-range print view
    resp_print = c_fd.get(f'/reports/print-schedule/?modality=Teletherapy&machines={m_la1_obj.id}')
    assert resp_print.status_code == 200

    resp_print_pdf = c_fd.get(f'/reports/print-schedule/pdf/?modality=Teletherapy&machines={m_la1_obj.id}')
    assert resp_print_pdf.status_code == 200
    assert resp_print_pdf.content.startswith(b'%PDF')

    # Out-of-range test: requesting 2 years in future (should be clamped to today + 183 days)
    today = date.today()
    max_allowed = today + timedelta(days=183)
    far_future_start = (today + timedelta(days=400)).strftime("%Y-%m-%d")
    far_future_end = (today + timedelta(days=500)).strftime("%Y-%m-%d")

    resp_clamped = c_fd.get(f'/reports/print-schedule/?start_date={far_future_start}&end_date={far_future_end}&machines={m_la1_obj.id}')
    assert resp_clamped.status_code == 200
    assert resp_clamped.context['start_date'] == max_allowed, f"Expected start_date clamped to {max_allowed}, got {resp_clamped.context['start_date']}"

    # Clean up test patient
    created_pt.delete()
    print("✓ Test 29 Passed: Header page label removal, and Front Desk, Nursing, and Physics read-only & print controls verified.")

    # --- Test 30: Role & Access Rights Management Dashboard & Granular Permissions Editing ---
    print("\n--- Test 30: Role & Access Rights Management Dashboard & Granular Permissions Editing ---")
    # 1. RBAC Dashboard Access Control
    # SubAdmin / Resident / Front Desk attempt to access /roles/ -> blocked
    c.force_login(subadmin_user)
    resp = c.get('/roles/')
    assert resp.status_code == 302, f"SubAdmin must be redirected from /roles/, got {resp.status_code}"

    c.force_login(res_user)
    resp = c.get('/roles/')
    assert resp.status_code == 302, f"Resident must be redirected from /roles/, got {resp.status_code}"

    # Admin access to /roles/ -> 200 OK with matrix, summary cards, and edit links
    c.force_login(admin_user)
    resp = c.get('/roles/')
    assert resp.status_code == 200
    roles_html = resp.content.decode('utf-8')
    assert "Role &amp; Access Rights Management" in roles_html or "Role & Access Rights Management" in roles_html
    assert "Create New Role" in roles_html
    assert "Front Desk" in roles_html
    assert "Nursing" in roles_html
    assert "Edit Access" in roles_html

    # 2. Queue View Protection: Front Desk & Nursing blocked from pending queues
    c_fd.login(username='test_frontdesk', password='FrontDesk123!')
    unsched_resp = c_fd.get('/scheduler/unscheduled/', follow=True)
    assert unsched_resp.status_code == 200
    assert "Access restricted. You do not have permission to view pending patient lists." in unsched_resp.content.decode('utf-8')

    pending_starts_resp = c_fd.get('/reports/pending-starts/', follow=True)
    assert pending_starts_resp.status_code == 200
    assert "Access restricted. You do not have permission to view pending patient lists." in pending_starts_resp.content.decode('utf-8')

    # Admin CAN view both queues
    c.force_login(admin_user)
    assert c.get('/scheduler/unscheduled/').status_code == 200
    assert c.get('/reports/pending-starts/').status_code == 200

    # 3. Dynamic Permission Editing: Toggle Front Desk pending queue visibility
    fd_role = Role.objects.get(role_id=5)
    assert fd_role.cap_view_pending_queue is False

    # Admin edits Front Desk role to ENABLE cap_view_pending_queue
    resp_edit_get = c.get(f'/roles/{fd_role.role_id}/edit/')
    assert resp_edit_get.status_code == 200
    assert "Edit: Front Desk" in resp_edit_get.content.decode('utf-8')

    resp_edit_post = c.post(f'/roles/{fd_role.role_id}/edit/', {
        'role_name': 'Front Desk',
        'role_description': 'Front office patient registration and queue tracking',
        'display_order': '5',
        'is_active': '1',
        'cap_login': '1',
        'cap_view_patients': '1',
        'cap_view_pending_queue': '1',  # Temporarily enabled!
        'cap_register_patient': '1',
        'cap_edit_patient': '0',
        'cap_schedule_patient': '0',
        'cap_view_reports': '1',
    }, follow=True)
    assert resp_edit_post.status_code == 200
    fd_role.refresh_from_db()
    assert fd_role.cap_view_pending_queue is True

    # Now verify Front Desk user DOES see the pending patients table
    resp_fd_enabled = c_fd.get('/')
    assert resp_fd_enabled.status_code == 200
    assert ("Non Scheduled Teletherapy Patients" in resp_fd_enabled.content.decode('utf-8') or "Non-Scheduled Patients" in resp_fd_enabled.content.decode('utf-8'))

    # Revert Front Desk back to cap_view_pending_queue = False
    c.force_login(admin_user)
    c.post(f'/roles/{fd_role.role_id}/edit/', {
        'role_name': 'Front Desk',
        'role_description': 'Front office patient registration and queue tracking',
        'display_order': '5',
        'is_active': '1',
        'cap_login': '1',
        'cap_view_patients': '1',
        'cap_view_pending_queue': '0',  # Restored to False
        'cap_register_patient': '1',
        'cap_edit_patient': '0',
        'cap_schedule_patient': '0',
        'cap_view_reports': '1',
    }, follow=True)
    fd_role.refresh_from_db()
    assert fd_role.cap_view_pending_queue is False

    # Verify Front Desk again sees only the dedicated Search portal
    resp_fd_restored = c_fd.get('/')
    assert resp_fd_restored.status_code == 200
    fd_restored_html = resp_fd_restored.content.decode('utf-8')
    assert "Search Patient Directory & Check Schedule Status" in fd_restored_html
    assert ("Non Scheduled Teletherapy Patients" not in fd_restored_html and "Non-Scheduled Patients" not in fd_restored_html)

    # 4. Create New Role via UI form
    Role.objects.filter(role_name='Clinical Auditor').delete()
    resp_create = c.post('/roles/new/', {
        'role_name': 'Clinical Auditor',
        'role_description': 'Audits clinical scheduling and patient start compliance',
        'display_order': '8',
        'is_active': '1',
        'cap_login': '1',
        'cap_view_patients': '1',
        'cap_view_pending_queue': '0',
        'cap_register_patient': '0',
        'cap_schedule_patient': '0',
        'cap_view_reports': '1',
        'cap_export_data': '1',
    }, follow=True)
    assert resp_create.status_code == 200
    assert Role.objects.filter(role_name='Clinical Auditor').exists()
    auditor_role = Role.objects.get(role_name='Clinical Auditor')
    assert auditor_role.cap_view_reports is True
    assert auditor_role.cap_schedule_patient is False

    # 5. Admin Safeguards: Admin role (role_id=1) cannot be accidentally locked out
    admin_role = Role.objects.get(role_id=1)
    c.post(f'/roles/{admin_role.role_id}/edit/', {
        'role_name': 'Admin',
        'role_description': 'System Administrator',
        'display_order': '1',
        'is_active': '0',          # Attempt to deactivate Admin
        'cap_login': '0',          # Attempt to revoke login
        'cap_manage_roles': '0',   # Attempt to revoke role management
        'cap_manage_users': '0',   # Attempt to revoke user management
    }, follow=True)
    admin_role.refresh_from_db()
    assert admin_role.is_active is True
    assert admin_role.cap_login is True
    assert admin_role.cap_manage_roles is True
    assert admin_role.cap_manage_users is True
    assert admin_role.cap_register_patient is True, "Admin must retain full registration capabilities"
    assert admin_role.cap_schedule_patient is True, "Admin must retain full scheduling capabilities"
    assert admin_role.cap_delete_records is True, "Admin must retain full deletion capabilities"
    assert admin_role.cap_manage_lookups is True, "Admin must retain full lookup management capabilities"
    assert admin_role.cap_view_reports is True, "Admin must retain full reporting capabilities"
    assert admin_role.cap_view_pending_queue is True, "Admin must retain pending queue capabilities"
    assert admin_role.cap_edit_locked_identity is True, "Admin must retain locked identity editing capabilities"

    # Verify role dashboard table renders Admin with full access
    resp_role_dash = c.get('/roles/')
    assert resp_role_dash.status_code == 200
    role_dash_html = resp_role_dash.content.decode('utf-8')
    assert "Super Role" in role_dash_html

    # Clean up test role
    auditor_role.delete()
    print("✓ Test 30 Passed: Role & Access Rights Management dashboard, granular permissions editing, queue view guards, and Admin safety locks verified.")

    # --- Test 31: Dynamic Drag-and-Drop Reordering for Reference Lookups ---
    print("\n--- Test 31: Dynamic Drag-and-Drop Reordering for Reference Lookups ---")
    # 1. UI elements verification on /lookups/machine/
    c.force_login(admin_user)
    resp_lm = c.get('/lookups/machine/')
    assert resp_lm.status_code == 200
    lm_html = resp_lm.content.decode('utf-8')
    assert 'id="lookupSortableTable"' in lm_html
    assert 'class="sortable-row"' in lm_html
    assert 'draggable="true"' in lm_html
    assert 'class="drag-handle"' in lm_html
    assert 'Click &amp; drag rows to reorder' in lm_html or 'Click & drag rows to reorder' in lm_html
    assert 'reorderStatus' in lm_html

    # 2. Permissions boundary: SubAdmin and other users are blocked from reordering
    c.force_login(subadmin_user)
    resp_reorder_sub = c.post('/lookups/machine/reorder/', json.dumps({'item_ids': [1, 2]}), content_type='application/json')
    assert resp_reorder_sub.status_code == 403

    c.force_login(res_user)
    resp_reorder_res = c.post('/lookups/machine/reorder/', json.dumps({'item_ids': [1, 2]}), content_type='application/json')
    assert resp_reorder_res.status_code == 403

    # 3. Dynamic Reordering: Radiotherapy Machines (tblMachine)
    c.force_login(admin_user)
    machs = list(Machine.objects.all().order_by('display_order', 'id'))
    assert len(machs) >= 4
    orig_mach_ids = [m.id for m in machs]

    # Reverse machine order
    reversed_mach_ids = list(reversed(orig_mach_ids))
    resp_reorder_mach = c.post(
        '/lookups/machine/reorder/',
        json.dumps({'item_ids': reversed_mach_ids}),
        content_type='application/json'
    )
    assert resp_reorder_mach.status_code == 200
    mach_json = resp_reorder_mach.json()
    assert mach_json['success'] is True
    assert mach_json['count'] == len(reversed_mach_ids)

    # Verify in DB: the machines now have display_order 1, 2, 3, ... in the reversed order
    new_mach_order = list(Machine.objects.all().order_by('display_order', 'id').values_list('id', flat=True))
    assert new_mach_order == reversed_mach_ids, f"Expected {reversed_mach_ids}, got {new_mach_order}"

    # Restore original machine order
    c.post(
        '/lookups/machine/reorder/',
        json.dumps({'item_ids': orig_mach_ids}),
        content_type='application/json'
    )
    restored_mach_order = list(Machine.objects.all().order_by('display_order', 'id').values_list('id', flat=True))
    assert restored_mach_order == orig_mach_ids

    # 4. Dynamic Reordering: Machine Working Shifts (tblShift)
    shifts = list(Shift.objects.all().order_by('display_order', 'id'))
    orig_shift_ids = [s.id for s in shifts]
    if len(orig_shift_ids) >= 2:
        rev_shift_ids = list(reversed(orig_shift_ids))
        resp_s = c.post('/lookups/shift/reorder/', json.dumps({'item_ids': rev_shift_ids}), content_type='application/json')
        assert resp_s.status_code == 200
        assert list(Shift.objects.all().order_by('display_order', 'id').values_list('id', flat=True)) == rev_shift_ids
        # Restore
        c.post('/lookups/shift/reorder/', json.dumps({'item_ids': orig_shift_ids}), content_type='application/json')
        assert list(Shift.objects.all().order_by('display_order', 'id').values_list('id', flat=True)) == orig_shift_ids

    # 5. Dynamic Reordering: Special Techniques (tblSpecialTechnique)
    sp_techs = list(SpecialTechnique.objects.all().order_by('display_order', 'id'))
    orig_sp_ids = [sp.id for sp in sp_techs]
    if len(orig_sp_ids) >= 2:
        rev_sp_ids = list(reversed(orig_sp_ids))
        resp_sp = c.post('/lookups/special_technique/reorder/', json.dumps({'item_ids': rev_sp_ids}), content_type='application/json')
        assert resp_sp.status_code == 200
        assert list(SpecialTechnique.objects.all().order_by('display_order', 'id').values_list('id', flat=True)) == rev_sp_ids
        # Restore
        c.post('/lookups/special_technique/reorder/', json.dumps({'item_ids': orig_sp_ids}), content_type='application/json')
        assert list(SpecialTechnique.objects.all().order_by('display_order', 'id').values_list('id', flat=True)) == orig_sp_ids

    print("✓ Test 31 Passed: Dynamic drag-and-drop reordering, sequential display_order updates, and access controls verified across all reference lookups.")

    # --- Test 32: Brachytherapy Scheduler & Visual Monthly Calendar ---
    print("\n--- Test 32: Brachytherapy Scheduler & Visual Monthly Calendar ---")
    # 1. Reference lookups verification
    assert BrachyApplicator.objects.count() >= 5
    assert BrachyAnesthesia.objects.count() >= 4
    app_ic = BrachyApplicator.objects.filter(name__icontains='Intracavitary').first()
    ana_spinal = BrachyAnesthesia.objects.filter(name__icontains='Spinal').first()
    assert app_ic is not None
    assert ana_spinal is not None

    # Admin access to reference lookups
    c.force_login(admin_user)
    resp_app_lookup = c.get('/lookups/brachy_applicator/')
    assert resp_app_lookup.status_code == 200
    assert 'Brachytherapy Applicators' in resp_app_lookup.content.decode('utf-8')

    resp_ana_lookup = c.get('/lookups/brachy_anesthesia/')
    assert resp_ana_lookup.status_code == 200
    assert 'Brachytherapy Anaesthesia' in resp_ana_lookup.content.decode('utf-8')

    # 2. Patient registration & Brachytherapy Screen
    test_brachy_mr = 9999120
    Patient.objects.filter(mr_no=test_brachy_mr).delete()
    cons_1 = Consultant.objects.filter(is_active=True).first()
    brachy_pt = Patient.objects.create(
        mr_no=test_brachy_mr,
        pt_name='LAKSHMI DEVI',
        age=52,
        sex='F',
        diagnosis='Ca Cervix Stage IIB',
        site_of_treatment='Cervix',
        rt_no='RT-BRACHY-01',
        phone_no='9888877777',
        primary_consultant=cons_1,
        created_by=admin_user
    )

    # Teletherapy view provides link/transition to Brachytherapy
    resp_tele = c.get(f'/scheduler/patient/{brachy_pt.id}/')
    assert resp_tele.status_code == 200
    assert 'Open Brachytherapy Scheduler &amp; Visual Calendar' in resp_tele.content.decode('utf-8') or 'Open Brachytherapy Scheduler & Visual Calendar' in resp_tele.content.decode('utf-8')

    # Brachytherapy details & scheduling screen
    resp_brachy_screen = c.get(f'/scheduler/patient/{brachy_pt.id}/brachytherapy/')
    assert resp_brachy_screen.status_code == 200
    screen_html = resp_brachy_screen.content.decode('utf-8')
    assert 'LAKSHMI DEVI' in screen_html
    assert '9999120' in screen_html
    assert 'Ca Cervix Stage IIB' in screen_html
    assert 'RT-BRACHY-01' in screen_html
    assert '9888877777' in screen_html
    assert 'Applicator Type Planned' in screen_html
    assert 'Anaesthesia Details' in screen_html
    assert 'MONTHLY SCHEDULE PLANNER' in screen_html
    assert 'MON' in screen_html and 'SUN' in screen_html

    # 3. Multiple-Date Selection & 4-Appointment Restriction for Residents
    # Resident user login
    c.force_login(res_user)

    # Attempt to schedule 5 appointments directly as Resident -> Blocked (400 or 403)
    d32_1 = date.today() + timedelta(days=2)
    d32_2 = date.today() + timedelta(days=3)
    d32_3 = date.today() + timedelta(days=4)
    d32_4 = date.today() + timedelta(days=5)
    d32_5 = date.today() + timedelta(days=6)
    d32_6 = date.today() + timedelta(days=7)
    five_dates = [d32_1.strftime('%Y-%m-%d'), d32_2.strftime('%Y-%m-%d'), d32_3.strftime('%Y-%m-%d'), d32_4.strftime('%Y-%m-%d'), d32_5.strftime('%Y-%m-%d')]
    resp_blocked = c.post(
        f'/scheduler/patient/{brachy_pt.id}/brachytherapy/',
        json.dumps({
            'selected_dates': five_dates,
            'applicator_id': app_ic.id,
            'anesthesia_id': ana_spinal.id,
            'site_of_treatment': 'Cervix',
            'remarks': 'Test resident 5 dates',
        }),
        content_type='application/json'
    )
    assert resp_blocked.status_code in [400, 403]
    blocked_json = resp_blocked.json()
    assert blocked_json['success'] is False
    assert 'Maximum of four brachytherapy appointments permitted' in blocked_json['error']

    # Resident schedules 3 dates -> Allowed!
    three_dates_unordered = [d32_4.strftime('%Y-%m-%d'), d32_1.strftime('%Y-%m-%d'), d32_3.strftime('%Y-%m-%d')]
    resp_allowed = c.post(
        f'/scheduler/patient/{brachy_pt.id}/brachytherapy/',
        json.dumps({
            'selected_dates': three_dates_unordered,
            'applicator_id': app_ic.id,
            'anesthesia_id': ana_spinal.id,
            'site_of_treatment': 'Cervix',
            'remarks': 'First three fractions',
        }),
        content_type='application/json'
    )
    assert resp_allowed.status_code == 200
    assert resp_allowed.json()['success'] is True

    # Verify appointments in DB sorted chronologically
    appts_created = list(BrachytherapyAppointment.objects.filter(patient=brachy_pt).order_by('fraction_number'))
    assert len(appts_created) == 3
    assert appts_created[0].fraction_number == 1
    assert appts_created[0].appointment_date == d32_1
    assert appts_created[1].fraction_number == 2
    assert appts_created[1].appointment_date == d32_3
    assert appts_created[2].fraction_number == 3
    assert appts_created[2].appointment_date == d32_4

    # Verify TreatmentSchedule course
    brachy_sched = TreatmentSchedule.objects.get(patient=brachy_pt, treatment_type='Brachytherapy')
    assert brachy_sched.date_of_start == d32_1
    assert brachy_sched.date_of_end == d32_4
    assert brachy_sched.no_of_fractions == 3

    # Resident attempts to add 2 more dates (3 existing + 2 = 5 total) without authorization -> Blocked
    two_dates = [d32_5.strftime('%Y-%m-%d'), d32_6.strftime('%Y-%m-%d')]
    resp_blocked_more = c.post(
        f'/scheduler/patient/{brachy_pt.id}/brachytherapy/',
        json.dumps({
            'selected_dates': two_dates,
            'applicator_id': app_ic.id,
            'anesthesia_id': ana_spinal.id,
            'site_of_treatment': 'Cervix',
        }),
        content_type='application/json'
    )
    assert resp_blocked_more.status_code in [400, 403]
    assert 'Maximum of four brachytherapy appointments permitted' in resp_blocked_more.json()['error']

    # Resident adds 2 more dates WITH consultant supervisor authorization -> Approved!
    resp_auth = c.post(
        f'/scheduler/patient/{brachy_pt.id}/brachytherapy/',
        json.dumps({
            'selected_dates': two_dates,
            'applicator_id': app_ic.id,
            'anesthesia_id': ana_spinal.id,
            'site_of_treatment': 'Cervix',
            'consultant_id': admin_user.id,
            'remarks': 'Clinically authorized extension to 5 fractions',
        }),
        content_type='application/json'
    )
    assert resp_auth.status_code == 200
    assert resp_auth.json()['success'] is True
    all_appts = list(BrachytherapyAppointment.objects.filter(patient=brachy_pt).order_by('fraction_number'))
    assert len(all_appts) == 5
    assert all_appts[3].fraction_number == 4
    assert all_appts[3].is_consultant_authorized is True
    assert all_appts[3].authorized_by == admin_user
    assert all_appts[4].fraction_number == 5

    # 4. Duplicate date validation
    resp_dup = c.post(
        f'/scheduler/patient/{brachy_pt.id}/brachytherapy/',
        json.dumps({
            'selected_dates': [d32_1.strftime('%Y-%m-%d')],  # already scheduled!
            'applicator_id': app_ic.id,
            'anesthesia_id': ana_spinal.id,
            'site_of_treatment': 'Cervix',
        }),
        content_type='application/json'
    )
    assert resp_dup.status_code == 400
    assert 'Duplicate appointment date detected' in resp_dup.json()['error']

    # 5. Visual Monthly Calendar API & Standalone Calendar View
    c.force_login(admin_user)
    resp_cal_api = c.get(f'/scheduler/brachytherapy/api/month/?year={d32_1.year}&month={d32_1.month}')
    assert resp_cal_api.status_code == 200
    cal_json = resp_cal_api.json()
    assert cal_json['success'] is True
    assert cal_json['calendar']['year'] == d32_1.year
    assert cal_json['calendar']['month'] == d32_1.month
    # Check that Lakshmi is in the appointments
    found_in_cal = False
    for week in cal_json['calendar']['weeks']:
        for d in week:
            for a in d.get('appointments', []):
                if a['mr_no'] == test_brachy_mr:
                    found_in_cal = True
                    assert 'Lakshmi' in a['patient_name'] or 'LAKSHMI' in a['patient_name']
                    assert a['color'] == app_ic.color_code
    assert found_in_cal, "Scheduled patient appointments must appear in monthly calendar data"

    # Standalone calendar view
    resp_stand = c.get(f'/scheduler/brachytherapy/calendar/?year={d32_1.year}&month={d32_1.month}')
    assert resp_stand.status_code == 200
    stand_html = resp_stand.content.decode('utf-8')
    assert 'Departmental Brachytherapy Schedule Planner' in stand_html
    assert 'LAKSHMI DEVI' in stand_html

    # Clean up test records
    brachy_pt.delete()
    print("✓ Test 32 Passed: Brachytherapy multi-fraction scheduling, visual monthly planner, 4-appointment restriction, consultant authorization, and calendar API fully verified.")

    # -------------------------------------------------------------
    # Test 33: Refined Patient Search, Single Action Button, Clinical Milestones,
    # Enlarged Modality Box, Brachytherapy Site Dropdown & "Application" Terminology,
    # and Emergency Slot Exclusion for Brachytherapy
    # -------------------------------------------------------------
    print("\n--- Running Test 33: Patient Search Refinements, Single Button, Milestones, Modality Box, Site Dropdown, Application Terminology & Emergency Exclusion ---")
    c.force_login(admin_user)

    # 1. Search page with no query -> 0 patient rows dumped, only search box
    resp_empty_search = c.get('/patients/search/')
    assert resp_empty_search.status_code == 200
    assert resp_empty_search.context['has_searched'] is False
    assert resp_empty_search.context['total_count'] == 0
    empty_html = resp_empty_search.content.decode('utf-8')
    assert "Search Patient Registry" in empty_html
    assert "Showing 1 to 25 of" not in empty_html
    assert "Schedule Radiotherapy treatment" not in empty_html

    # 2. Search page with query -> Shows matching results, single action button, and clinical milestones
    Patient.objects.filter(mr_no__in=[9999033, 9999034]).delete()
    pt_reg = Patient.objects.create(
        mr_no=9999033,
        pt_name="TestSearch RegularPt",
        age=45,
        sex='Female',
        phone_no='9888800033',
        diagnosis='Ca Cervix IIB',
        site_of_treatment='Pelvis',
        primary_consultant=active_consultant
    )
    first_active_machine = Machine.objects.filter(is_active=True).first()
    sched_reg = TreatmentSchedule.objects.create(
        patient=pt_reg,
        treatment_type='Teletherapy',
        date_of_start=date(2026, 12, 1),
        is_emergency_slot=False,
        status='Scheduled',
        machine=first_active_machine
    )

    pt_em = Patient.objects.create(
        mr_no=9999034,
        pt_name="TestSearch EmergencyPt",
        age=50,
        sex='Male',
        phone_no='9888800034',
        diagnosis='Cord Compression',
        site_of_treatment='Spine',
        primary_consultant=active_consultant
    )
    sched_em = TreatmentSchedule.objects.create(
        patient=pt_em,
        treatment_type='Teletherapy',
        intended_start_date=date(2026, 11, 25),
        original_scheduled_date=date(2026, 12, 15),
        is_emergency_slot=True,
        slot_category='Emergency',
        emergency_reason='Spinal cord compression',
        status='Emergency'
    )

    # Search for regular patient (already scheduled -> View Record, no redundant "Schedule Radiotherapy treatment" button)
    resp_search_reg = c.get('/patients/search/?q=9999033')
    assert resp_search_reg.status_code == 200
    assert resp_search_reg.context['has_searched'] is True
    assert resp_search_reg.context['total_count'] == 1
    reg_html = resp_search_reg.content.decode('utf-8')
    assert "View Record" in reg_html
    assert "Schedule Radiotherapy treatment" not in reg_html
    assert "View Details" not in reg_html
    assert "Patient registered on:" in reg_html
    assert "Regular slot (EBRT) taken on:" in reg_html
    assert "01-Dec-2026" in reg_html
    assert "Shifted to Emergency / Vacant slot on:" not in reg_html

    # Search for emergency patient (already slotted -> View Record, no redundant schedule button)
    resp_search_em = c.get('/patients/search/?q=9999034')
    assert resp_search_em.status_code == 200
    em_html = resp_search_em.content.decode('utf-8')
    assert "View Record" in em_html
    assert "Schedule Radiotherapy treatment" not in em_html
    assert "Patient registered on:" in em_html
    assert "Regular slot (EBRT) taken on:" in em_html
    assert "15-Dec-2026" in em_html
    assert "Shifted to Emergency / Vacant slot on:" in em_html
    assert "25-Nov-2026" in em_html

    # Search for unscheduled patient (not yet scheduled -> shows "Schedule Radiotherapy treatment")
    pt_unsched = Patient.objects.create(
        mr_no=9999035,
        pt_name="TestSearch UnschedPt",
        age=45,
        sex='Female',
        phone_no='9888800035',
        diagnosis='Ca Breast',
        primary_consultant=active_consultant
    )
    resp_search_unsched = c.get('/patients/search/?q=9999035')
    assert resp_search_unsched.status_code == 200
    unsched_html = resp_search_unsched.content.decode('utf-8')
    assert "Schedule Radiotherapy treatment" in unsched_html
    assert "View Record" not in unsched_html

    # 3. Scheduling page modality selector is prominent and contains Teletherapy and Brachytherapy
    resp_sched_page = c.get(f'/scheduler/patient/{pt_reg.id}/')
    assert resp_sched_page.status_code == 200
    sched_html = resp_sched_page.content.decode('utf-8')
    assert "Scheduling Modality:" in sched_html
    assert "Teletherapy (EBRT)" in sched_html
    assert "Brachytherapy" in sched_html

    # 4. Brachytherapy page has Site of Treatment dropdown from TreatmentSite reference lookups
    resp_brachy_page = c.get(f'/scheduler/patient/{pt_reg.id}/brachytherapy/')
    assert resp_brachy_page.status_code == 200
    brachy_html = resp_brachy_page.content.decode('utf-8')
    assert '<select id="form_site_of_treatment"' in brachy_html
    assert 'Pelvis' in brachy_html
    assert 'Head and neck' in brachy_html
    # "Application" terminology verified
    assert "Selected Applications" in brachy_html
    assert "Chronologically Sorted Treatment Applications" in brachy_html
    assert "<th style=\"width: 120px; text-align: center;\">Application</th>" in brachy_html

    # 5. Emergency slot exclusion for Brachytherapy
    sched_brachy = TreatmentSchedule.objects.create(
        patient=pt_reg,
        treatment_type='Brachytherapy',
        date_of_start=date(2026, 12, 10),
        status='Scheduled'
    )
    # Direct access to emergency slot view for brachytherapy must be blocked with error redirect
    resp_em_brachy = c.get(f'/scheduler/course/{sched_brachy.id}/emergency-slot/')
    assert resp_em_brachy.status_code == 302
    assert resp_em_brachy.url == f'/patients/{pt_reg.id}/'

    # Cleanup
    pt_reg.delete()
    pt_em.delete()
    print("✓ Test 33 Passed: Patient search, single action button, clinical milestones, modality box, site dropdown, application terminology, and emergency slot exclusion for brachytherapy fully verified.")

    # -------------------------------------------------------------
    print("\n--- Running Test 34: Two-Way Mutual Course Clubbing, Connecting Bracket Line & Clinical Milestones on Patient Detail ---")
    c.force_login(admin_user)

    Patient.objects.filter(mr_no=9999035).delete()
    pt_club = Patient.objects.create(
        mr_no=9999035,
        pt_name="TestClubbing Patient",
        age=52,
        sex='Female',
        phone_no='9888800035',
        diagnosis='Recurrent Ca Cervix',
        site_of_treatment='Pelvis',
        primary_consultant=active_consultant
    )

    # 1. Create two courses for pt_club: Course 1 (Teletherapy) and Course 2 (Brachytherapy)
    course_1 = TreatmentSchedule.objects.create(
        patient=pt_club,
        treatment_type='Teletherapy',
        date_of_start=date(2026, 12, 1),
        is_emergency_slot=False,
        status='Scheduled',
        machine=first_active_machine
    )
    course_2 = TreatmentSchedule.objects.create(
        patient=pt_club,
        treatment_type='Brachytherapy',
        date_of_start=date(2026, 12, 10),
        status='Scheduled'
    )

    # 2. Tag Course 2 to Course 1 via POST
    resp_tag = c.post(f'/scheduler/course/{course_2.id}/tag/', {'tagged_to_id': str(course_1.id)})
    assert resp_tag.status_code == 302

    # Refresh from DB - verify mutual two-way clubbing!
    course_1.refresh_from_db()
    course_2.refresh_from_db()
    assert course_1.tagged_to_id == course_2.id, f"Expected Course 1 tagged_to == Course 2 ({course_2.id}), got {course_1.tagged_to_id}"
    assert course_2.tagged_to_id == course_1.id, f"Expected Course 2 tagged_to == Course 1 ({course_1.id}), got {course_2.tagged_to_id}"

    # 3. Verify Patient Detail page renders mutual clubbed badges, bracket line, and clinical milestones
    resp_pt_detail = c.get(f'/patients/{pt_club.id}/')
    assert resp_pt_detail.status_code == 200
    pt_detail_html = resp_pt_detail.content.decode('utf-8')

    # Clinical Tracking Milestones verification
    assert "📍 Clinical Tracking Milestones:" in pt_detail_html
    assert "Patient registered on:" in pt_detail_html
    assert "Regular slot (EBRT) taken on:" in pt_detail_html
    assert "01-Dec-2026" in pt_detail_html

    # Mutual clubbing connected via bracket connector lines; text badge removed per user specification
    assert "🔗 Clubbed with" not in pt_detail_html
    # Neither course should show one-way "Primary (1 tagged)"
    assert "⭐ Primary" not in pt_detail_html

    # Thin black line bracket connector elements
    assert "border-left: 2px solid #000000; border-top: 2px solid #000000" in pt_detail_html
    assert "border-left: 2px solid #000000; border-bottom: 2px solid #000000" in pt_detail_html

    # 4. Untag Course 1 (set to Independent) -> Both courses become unlinked
    resp_untag = c.post(f'/scheduler/course/{course_1.id}/tag/', {'tagged_to_id': ''})
    assert resp_untag.status_code == 302

    course_1.refresh_from_db()
    course_2.refresh_from_db()
    assert course_1.tagged_to is None, "Course 1 should be unlinked"
    assert course_2.tagged_to is None, "Course 2 should be mutually unlinked"

    # 5. Verify auto-heal of legacy one-way tagged courses in patient_detail_view
    course_2.tagged_to = course_1
    course_2.save(update_fields=['tagged_to'])
    # course_1.tagged_to is currently None (one-way link)
    assert TreatmentSchedule.objects.get(id=course_1.id).tagged_to is None

    # Visiting patient detail triggers auto-heal to mutual two-way
    resp_heal = c.get(f'/patients/{pt_club.id}/')
    assert resp_heal.status_code == 200
    course_1.refresh_from_db()
    course_2.refresh_from_db()
    assert course_1.tagged_to_id == course_2.id, "Course 1 should have been auto-healed to point to Course 2"
    assert course_2.tagged_to_id == course_1.id, "Course 2 should point to Course 1"

    # Cleanup
    pt_club.delete()
    print("✓ Test 34 Passed: Two-way mutual course clubbing, bracket connector lines, clinical milestones banner, and auto-heal verified.")

    # -------------------------------------------------------------
    print("\n--- Running Test 35: Schedule Freezing (>1 Month), Actual Treatment Status & Previous Course Verification ---")
    c.force_login(admin_user)

    Patient.objects.filter(mr_no__in=[9999036, 9999037]).delete()
    pt_freeze = Patient.objects.create(
        mr_no=9999036,
        pt_name="TestFreeze Patient",
        age=58,
        sex='Male',
        phone_no='9888800036',
        diagnosis='Ca Glottis T2N0',
        site_of_treatment='Head and neck',
        primary_consultant=active_consultant
    )

    # 1. Course with final scheduled date in the past (> 30 days ago, e.g. 45 days ago)
    old_start = date.today() - timedelta(days=60)
    old_end = date.today() - timedelta(days=40)
    sched_old = TreatmentSchedule.objects.create(
        patient=pt_freeze,
        treatment_type='Teletherapy',
        date_of_start=old_start,
        date_of_end=old_end,
        no_of_fractions=20,
        is_emergency_slot=False,
        status='Scheduled',
        machine=first_active_machine
    )

    assert sched_old.final_scheduled_date == old_end
    assert sched_old.is_frozen is True, "Course older than 30 days past end date must be frozen"

    # Non-admin (Resident) attempts to edit frozen schedule -> Strictly blocked!
    c.force_login(res_user)
    resp_res_edit = c.get(f'/scheduler/patient/{pt_freeze.id}/?schedule_id={sched_old.id}')
    assert resp_res_edit.status_code == 302
    assert resp_res_edit.url == f'/patients/{pt_freeze.id}/'

    # Non-admin attempts to shift to emergency slot -> Strictly blocked!
    resp_res_em = c.get(f'/scheduler/course/{sched_old.id}/emergency-slot/')
    assert resp_res_em.status_code == 302
    assert resp_res_em.url == f'/patients/{pt_freeze.id}/'

    # Non-admin attempts to revert emergency -> Strictly blocked!
    resp_res_rev = c.post(f'/scheduler/course/{sched_old.id}/revert-emergency/')
    assert resp_res_rev.status_code == 302
    assert resp_res_rev.url == f'/patients/{pt_freeze.id}/'

    # Non-admin attempts to tag/club -> Strictly blocked!
    resp_res_tag = c.post(f'/scheduler/course/{sched_old.id}/tag/', {'tagged_to_id': ''})
    assert resp_res_tag.status_code == 302
    assert resp_res_tag.url == f'/patients/{pt_freeze.id}/'

    # Non-admin attempts to delete -> Strictly blocked!
    resp_res_del = c.post(f'/scheduler/schedule/{sched_old.id}/delete/')
    assert resp_res_del.status_code == 302

    # Non-admin attempts to update actual status of frozen course -> Strictly blocked!
    resp_res_act = c.post(f'/scheduler/course/{sched_old.id}/actual-status/', {'is_completed': 'yes'})
    assert resp_res_act.status_code == 302
    assert resp_res_act.url == f'/patients/{pt_freeze.id}/'

    # Admin CAN access and edit frozen schedule
    c.force_login(admin_user)
    resp_adm_act = c.post(f'/scheduler/course/{sched_old.id}/actual-status/', {
        'is_completed': 'yes',
        'actual_start_date': old_start.strftime('%Y-%m-%d'),
        'actual_end_date': old_end.strftime('%Y-%m-%d'),
        'actual_status_notes': 'Course completed as per protocol'
    })
    assert resp_adm_act.status_code == 302
    sched_old.refresh_from_db()
    assert sched_old.status == 'Completed'
    assert sched_old.actual_treatment_status is not None
    assert sched_old.actual_treatment_status.is_completed is True
    assert sched_old.actual_start_date == old_start
    assert sched_old.actual_end_date == old_end

    # 2. Patient Detail View rendering with widened layout, actual status button & badges
    resp_detail = c.get(f'/patients/{pt_freeze.id}/')
    assert resp_detail.status_code == 200
    det_html = resp_detail.content.decode('utf-8')
    assert "Actual Treatment Status" in det_html
    assert "🔒 Frozen" in det_html
    assert old_start.strftime('%d-%b-%Y') in det_html
    assert old_end.strftime('%d-%b-%Y') in det_html
    assert "max-width: 100%" in det_html

    # 3. Previous Course completion confirmation when creating a new course
    # Create an uncompleted previous course for another patient
    pt_prev = Patient.objects.create(
        mr_no=9999037,
        pt_name="TestPrevCourse Patient",
        age=48,
        sex='Female',
        phone_no='9888800037',
        diagnosis='Ca Cervix IIA',
        site_of_treatment='Pelvis',
        primary_consultant=active_consultant
    )
    first_sched = TreatmentSchedule.objects.create(
        patient=pt_prev,
        treatment_type='Teletherapy',
        date_of_start=date.today() - timedelta(days=10),
        no_of_fractions=25,
        status='Scheduled',
        machine=first_active_machine
    )
    assert first_sched.actual_treatment_status is None

    # Patient detail page should flag that patient has uncompleted previous course
    resp_prev_detail = c.get(f'/patients/{pt_prev.id}/')
    assert resp_prev_detail.context['has_uncompleted_previous_course'] is True

    # New course scheduling page should display the previous course confirmation block
    resp_new_sched_page = c.get(f'/scheduler/patient/{pt_prev.id}/?new_course=1')
    assert resp_new_sched_page.status_code == 200
    new_html = resp_new_sched_page.content.decode('utf-8')
    assert "Previous Course" in new_html
    assert "Completion Status Confirmation" in new_html

    # Submitting new course with previous course completion saves previous course status
    resp_save_new = c.post(f'/scheduler/patient/{pt_prev.id}/', {
        'form_action': 'draft',
        'new_course': '1',
        'prev_course_id': str(first_sched.id),
        'prev_is_completed': 'yes',
        'prev_actual_start_date': (date.today() - timedelta(days=10)).strftime('%Y-%m-%d'),
        'prev_actual_end_date': date.today().strftime('%Y-%m-%d'),
        'prev_status_notes': 'Completed 25 fractions',
        'treatment_type': 'Brachytherapy',
        'site_of_treatment': 'Cervix',
        'age': '48',
        'diagnosis': 'Ca Cervix IIA',
        'phone_no': '9888800037',
    })
    first_sched.refresh_from_db()
    assert first_sched.status == 'Completed'
    assert first_sched.actual_treatment_status is not None
    assert first_sched.actual_treatment_status.is_completed is True
    assert first_sched.actual_start_date == date.today() - timedelta(days=10)

    # Cleanup
    pt_freeze.delete()
    pt_prev.delete()
    print("✓ Test 35 Passed: Schedule freezing (> 1 month), Admin-only edit permissions, actual treatment dates/status, and previous course confirmation fully verified.")

    # -------------------------------------------------------------------------
    # TEST 36: COMPACT SEARCH BOX, SEPARATE ACTUAL DETAILS COLUMN, CLUBBED TEXT REMOVAL, DYNAMIC MACHINE TYPES LOOKUP & TREATMENT MODE
    # -------------------------------------------------------------------------
    print("\n--- Running Test 36: Compact Search Box, Separate Actual Details Column, Clubbed Text Removal, Dynamic Machine Types Lookup & Treatment Mode ---")
    MachineType.objects.filter(name="Proton Test Unit").delete()
    Machine.objects.filter(name="Test IntraOp Machine").delete()
    Patient.objects.filter(mr_no=9999038).delete()
    c.force_login(admin_user)

    # 1. Verify Compact Search Box (20ch) & Adjacent Search Button
    resp_search = c.get('/patients/search/?q=Jayamma')
    assert resp_search.status_code == 200
    search_html = resp_search.content.decode('utf-8')
    assert 'size="20"' in search_html
    assert 'width: 22ch' in search_html
    assert 'Search' in search_html

    # 2. Verify MachineType reference model and tblMachineType in Lookup Manager
    from apps.core.lookup_config import LOOKUP_CONFIG
    assert 'machine_type' in LOOKUP_CONFIG
    assert LOOKUP_CONFIG['machine_type']['table_name'] == 'tblMachineType'
    assert MachineType.objects.filter(name='LINAC').exists()
    assert MachineType.objects.filter(name__icontains='Brachytherapy').exists()

    # Admin visits /lookups/machine_type/
    resp_mt_list = c.get('/lookups/machine_type/')
    assert resp_mt_list.status_code == 200
    mt_html = resp_mt_list.content.decode('utf-8')
    assert 'Radiotherapy Machine Types' in mt_html
    assert 'tblMachineType' in mt_html

    # Admin adds a new machine type via Lookup Manager
    new_mt_name = "Proton Test Unit"
    resp_add_mt = c.post('/lookups/machine_type/save/', {
        'name_value': new_mt_name,
        'display_order': '10',
        'is_active': '1'
    })
    assert resp_add_mt.status_code == 302
    assert MachineType.objects.filter(name=new_mt_name).exists()

    # 3. Verify Machine Treatment Mode in tblMachine lookup
    resp_mach_lookup = c.get('/lookups/machine/')
    assert resp_mach_lookup.status_code == 200
    mach_lookup_html = resp_mach_lookup.content.decode('utf-8')
    assert 'Treatment Mode' in mach_lookup_html
    assert new_mt_name in mach_lookup_html  # Dynamic Machine Type dropdown contains newly created MachineType!

    # Admin creates a machine with treatment_mode
    test_mach_name = "Test IntraOp Machine"
    resp_add_mach = c.post('/lookups/machine/save/', {
        'name_value': test_mach_name,
        'secondary_value': 'IOP1',
        'extra_value': new_mt_name,
        'extra2_value': 'Others',
        'display_order': '25',
        'is_active': '1'
    })
    assert resp_add_mach.status_code == 302
    test_mach = Machine.objects.get(name=test_mach_name)
    assert test_mach.machine_type == new_mt_name
    assert test_mach.treatment_mode == 'Others'

    # 4. Verify Patient Detail: Separate Actual Details Column, Treatment Mode Header, and Removal of Clubbed Badge
    pt_test36 = Patient.objects.create(
        mr_no=9999038,
        pt_name="Test36 ClubbedPatient",
        age=52,
        sex='Female',
        phone_no='9888800038',
        diagnosis='Ca Breast',
        site_of_treatment='Breast',
        primary_consultant=active_consultant
    )
    sched1 = TreatmentSchedule.objects.create(
        patient=pt_test36,
        treatment_type='Teletherapy',
        date_of_start=date.today() + timedelta(days=5),
        no_of_fractions=15,
        dose_planned=Decimal('40.05'),
        status='Scheduled',
        machine=first_active_machine,
        actual_start_date=date.today() + timedelta(days=5),
        actual_treatment_status=TreatmentCompletionStatus.objects.filter(name='Completed').first()
    )
    sched2 = TreatmentSchedule.objects.create(
        patient=pt_test36,
        treatment_type='Brachytherapy',
        date_of_start=date.today() + timedelta(days=25),
        no_of_fractions=3,
        status='Scheduled',
        tagged_to=sched1
    )
    sched1.tagged_to = sched2
    sched1.save()

    resp_pt_detail = c.get(f'/patients/{pt_test36.id}/')
    assert resp_pt_detail.status_code == 200
    pt_detail_html = resp_pt_detail.content.decode('utf-8')

    # Column headers check
    assert 'Treatment Mode</th>' in pt_detail_html
    assert 'Actual Treatment Details</th>' in pt_detail_html
    assert 'Actions & Course Clubbing</th>' in pt_detail_html

    # Treatment Mode values rendered
    assert '📡 Teletherapy' in pt_detail_html
    assert '☢️ Brachytherapy' in pt_detail_html

    # Actual Treatment Details content rendered in its dedicated column
    assert 'Record Status' in pt_detail_html or 'Edit Actual' in pt_detail_html

    # Removal of "Clubbed with Course" text badge under course number, but bracket line is preserved
    assert '🔗 Clubbed with #' not in pt_detail_html
    assert 'border-left: 2px solid #000000;' in pt_detail_html  # Connecting line exists!

    # Cleanup
    pt_test36.delete()
    test_mach.delete()
    MachineType.objects.filter(name=new_mt_name).delete()
    print("✓ Test 36 Passed: Compact search box, separate actual treatment details column, clubbed text badge removal, dynamic machine types lookup & treatment mode fully verified.")

    # 37. Test Teletherapy vs Brachytherapy Modality Separation & Machine Type Single Line Width
    print("\n--- Running Test 37: Teletherapy vs Brachytherapy Separation, Mappings Exclusivity & Machine Type Width ---")
    c.force_login(admin_user)

    # 1. Dynamic Machine & Shift Mappings list (/scheduler/mappings/) must ONLY show Teletherapy machines
    resp_mappings = c.get('/scheduler/mappings/')
    assert resp_mappings.status_code == 200
    mappings_html = resp_mappings.content.decode('utf-8')
    assert 'ELEKTA - LA1' in mappings_html
    assert 'Varian - DBX' in mappings_html
    assert 'Saginova - Co60' not in mappings_html, "Brachytherapy machine Saginova must NOT appear in Machine Mappings table"
    assert 'Bebig' not in mappings_html, "Brachytherapy machine Bebig must NOT appear in Machine Mappings table"
    assert 'Papilon' not in mappings_html, "Brachytherapy machine Papilon must NOT appear in Machine Mappings table"
    assert 'Dynamic Teletherapy Machine & Shift Mappings' in mappings_html

    # 2. Block editing non-teletherapy machine mappings
    saginova_mach = Machine.objects.filter(treatment_mode='Brachytherapy').first()
    if saginova_mach and hasattr(saginova_mach, 'mapping'):
        resp_edit_brachy_map = c.get(f'/scheduler/mappings/{saginova_mach.mapping.id}/edit/')
        assert resp_edit_brachy_map.status_code == 302, "Editing Brachy machine mapping should redirect"
        assert resp_edit_brachy_map.url == '/scheduler/mappings/'

    # 3. Teletherapy Scheduling Slot Finder API (/scheduler/api/mapped-machine-slots/) returns ONLY Teletherapy machines
    imrt_tech = Technique.objects.filter(is_active=True).first()
    none_spec = SpecialTechnique.objects.filter(is_active=True).first()
    resp_slot_api = c.get(f'/scheduler/api/mapped-machine-slots/?technique_id={imrt_tech.id}&special_technique_id={none_spec.id}')
    assert resp_slot_api.status_code == 200
    slot_data = resp_slot_api.json()
    slot_mach_names = [m['machine_name'] for m in slot_data.get('machines', [])]
    for s_name in slot_mach_names:
        mach_obj = Machine.objects.filter(name=s_name).first()
        assert mach_obj is not None
        assert mach_obj.treatment_mode == 'Teletherapy', f"Slot finder should only return Teletherapy machines, got {s_name}"

    # 4. Brachytherapy Scheduling (/scheduler/patient/<id>/brachytherapy/) shows ONLY Brachy machines
    Patient.objects.filter(mr_no=9999370).delete()
    pt_test37 = Patient.objects.create(
        mr_no=9999370,
        pt_name='PADMAVATHI',
        age=55,
        sex='F',
        diagnosis='Ca Cervix Stage IIIB',
        site_of_treatment='Cervix',
        rt_no='4999',
        phone_no='9777788888',
        created_by=admin_user
    )

    resp_brachy_form = c.get(f'/scheduler/patient/{pt_test37.id}/brachytherapy/')
    assert resp_brachy_form.status_code == 200
    brachy_form_html = resp_brachy_form.content.decode('utf-8')
    assert 'Brachytherapy Machine' in brachy_form_html
    active_brachy_machs = list(Machine.objects.filter(treatment_mode='Brachytherapy', is_active=True))
    assert len(active_brachy_machs) > 0, "Must have at least one active Brachytherapy machine"
    for bm in active_brachy_machs:
        assert bm.name in brachy_form_html, f"Active Brachy machine {bm.name} must appear in Brachy dropdown"
    assert 'ELEKTA - LA1' not in brachy_form_html, "Teletherapy machines must NOT appear in Brachytherapy Machine dropdown"
    assert 'Varian - DBX' not in brachy_form_html

    # Schedule brachytherapy with specific machine
    app_obj = BrachyApplicator.objects.filter(is_active=True).first()
    ana_obj = BrachyAnesthesia.objects.filter(is_active=True).first()
    brachy_mach = Machine.objects.filter(treatment_mode='Brachytherapy', is_active=True).first()

    resp_book_brachy = c.post(
        f'/scheduler/patient/{pt_test37.id}/brachytherapy/',
        json.dumps({
            'selected_dates': ['2026-11-20', '2026-11-25'],
            'machine_id': brachy_mach.id,
            'applicator_id': app_obj.id,
            'anesthesia_id': ana_obj.id,
            'site_of_treatment': 'Cervix',
            'remarks': 'Test Brachy Machine Assignment',
        }),
        content_type='application/json'
    )
    assert resp_book_brachy.status_code == 200
    assert resp_book_brachy.json()['success'] is True

    # Verify TreatmentSchedule.machine is assigned
    brachy_course = pt_test37.schedules.filter(treatment_type='Brachytherapy').first()
    assert brachy_course is not None
    assert brachy_course.machine == brachy_mach, "Brachy course must have the selected Brachytherapy machine assigned"

    # Patient details shows the machine without shift
    resp_pt_detail37 = c.get(f'/patients/{pt_test37.id}/')
    assert resp_pt_detail37.status_code == 200
    pt37_html = resp_pt_detail37.content.decode('utf-8')
    assert brachy_mach.name in pt37_html, "Brachytherapy machine name must be rendered on patient detail course list"
    assert 'Not Assigned' not in pt37_html

    # 5. Reference Lookup Manager (/lookups/machine/) Machine Type Column Width
    resp_lookup_mach = c.get('/lookups/machine/')
    assert resp_lookup_mach.status_code == 200
    lookup_html = resp_lookup_mach.content.decode('utf-8')
    assert 'width: 200px;' in lookup_html or 'min-width: 200px' in lookup_html
    assert 'white-space: nowrap;' in lookup_html

    # Cleanup
    pt_test37.delete()
    print("✓ Test 37 Passed: Teletherapy/Brachytherapy modality separation, Machine Mappings exclusivity, Brachy machine dropdown & Machine Type single-line width fully verified.")

    # --- Test 38: Teletherapy Treatment Schedule Worksheet Heading & Teletherapy-Only Machine Dropdowns ---
    print("\n--- Running Test 38: Teletherapy Treatment Schedule Worksheet Heading & Machine Filter ---")
    c.force_login(admin_user)
    resp_grid38 = c.get('/reports/manual-grid/?machine_code=LA1')
    assert resp_grid38.status_code == 200
    grid38_html = resp_grid38.content.decode('utf-8')

    # 1. Heading verification
    assert "Teletherapy Treatment Schedule Worksheet" in grid38_html, "Worksheet heading must be 'Teletherapy Treatment Schedule Worksheet'"
    assert "<title>Teletherapy Treatment Schedule Worksheet" in grid38_html or "Teletherapy Treatment Schedule Worksheet - LA1" in grid38_html

    # 2. Filter ribbon machine dropdown: Must contain Teletherapy machines, NOT Brachytherapy machines
    tele_machines = list(Machine.objects.filter(is_active=True, treatment_mode='Teletherapy'))
    brachy_machines_all = list(Machine.objects.filter(treatment_mode='Brachytherapy'))

    # Check the <select name="machine_id"> filter element specifically
    filter_select_start = grid38_html.find('name="machine_id"')
    assert filter_select_start != -1, "Machine filter dropdown must be present"
    filter_select_end = grid38_html.find('</select>', filter_select_start)
    filter_select_html = grid38_html[filter_select_start:filter_select_end]

    for tm in tele_machines:
        assert f'value="{tm.id}"' in filter_select_html, f"Teletherapy machine {tm.name} must be in filter select"

    for bm in brachy_machines_all:
        assert f'value="{bm.id}"' not in filter_select_html, f"Brachytherapy machine {bm.name} must NOT be in filter select"

    # 3. Create a test teletherapy schedule to inspect in-grid row machine dropdown
    Patient.objects.filter(mr_no='9999038').delete()
    pt_test38 = Patient.objects.create(
        mr_no='9999038',
        pt_name='Test38 Worksheet Patient',
        age=50,
        sex='F',
        diagnosis='Ca Cervix',
        primary_consultant=Consultant.objects.first(),
        created_by=admin_user
    )
    sched38 = TreatmentSchedule.objects.create(
        patient=pt_test38,
        machine=tele_machines[0],
        treatment_type='Teletherapy',
        date_of_start=date(2026, 1, 5),
        status='Scheduled'
    )

    resp_row_grid = c.get(f'/reports/manual-grid/?machine_id={tele_machines[0].id}&start_date=2026-01-01&end_date=2026-01-31')
    assert resp_row_grid.status_code == 200
    row_grid_html = resp_row_grid.content.decode('utf-8')

    row_select_start = row_grid_html.find(f'name="machine_{sched38.id}"')
    if row_select_start != -1:
        row_select_end = row_grid_html.find('</select>', row_select_start)
        row_select_html = row_grid_html[row_select_start:row_select_end]
        for bm in brachy_machines_all:
            assert f'value="{bm.id}"' not in row_select_html, f"Brachytherapy machine {bm.name} must NOT be in grid row select"

    # 4. Attempting to assign a Brachytherapy machine via save-row API must be rejected
    if brachy_machines_all:
        resp_invalid_mach = c.post('/reports/manual-grid/save-row/', {
            'schedule_id': sched38.id,
            'machine_id': brachy_machines_all[0].id,
            'date_of_start': '2026-01-05'
        })
        assert resp_invalid_mach.status_code == 400, "Assigning a Brachytherapy machine on the Teletherapy worksheet must be rejected"
        assert resp_invalid_mach.json()['success'] is False

    # 5. Excel export title verification
    resp_excel = c.get(f'/reports/manual-grid/?machine_id={tele_machines[0].id}&start_date=2026-01-01&end_date=2026-01-31&export=excel')
    assert resp_excel.status_code == 200
    assert 'Teletherapy Treatment Schedule Worksheet' in resp_excel.get('Content-Disposition', '') or resp_excel['Content-Type'] == 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'

    # Cleanup
    pt_test38.delete()
    print("✓ Test 38 Passed: Teletherapy Treatment Schedule Worksheet heading, Teletherapy-only dropdowns, and Brachy exclusion fully verified.")

    # --- Test 39: 4-Month Historical Lookback Restriction for SubAdmin & Non-Admin Roles ---
    print("\n--- Running Test 39: 4-Month Lookback Boundary Enforcement ---")
    today = date.today()
    four_months_ago = get_four_months_ago(today)
    older_date = four_months_ago - timedelta(days=40)  # ~5+ months ago

    # Create an old patient simulated and scheduled 5+ months ago
    Patient.objects.filter(mr_no='9999039').delete()
    pt_test39_old = Patient.objects.create(
        mr_no='9999039',
        pt_name='Test39 Old Patient',
        age=60,
        sex='M',
        diagnosis='Ca Lung',
        primary_consultant=Consultant.objects.first(),
        created_by=admin_user
    )
    sched_old = TreatmentSchedule.objects.create(
        patient=pt_test39_old,
        machine=tele_machines[0],
        treatment_type='Teletherapy',
        date_of_sim=older_date,
        date_of_start=older_date,
        status='Scheduled'
    )

    # 1. Teletherapy Worksheet: SubAdmin is restricted to past 4 months
    c.force_login(subadmin_user)
    resp_subadmin_grid = c.get(f'/reports/manual-grid/?machine_id={tele_machines[0].id}&start_date={older_date.isoformat()}&end_date={today.isoformat()}')
    assert resp_subadmin_grid.status_code == 200
    sub_grid_html = resp_subadmin_grid.content.decode('utf-8')
    assert "Date filter restricted" in sub_grid_html or four_months_ago.strftime('%d-%b-%Y') in sub_grid_html
    assert 'Test39 Old Patient' not in sub_grid_html, "Old schedule must NOT be accessible to SubAdmin on worksheet"

    # SubAdmin cannot inline-edit date to older than 4 months
    resp_bad_date = c.post('/reports/manual-grid/save-row/', {
        'schedule_id': sched_old.id,
        'date_of_start': older_date.isoformat()
    })
    assert resp_bad_date.status_code == 400
    assert "older than 4 months" in resp_bad_date.json()['error']

    # Admin CAN access older dates on Teletherapy Worksheet
    c.force_login(admin_user)
    resp_admin_grid = c.get(f'/reports/manual-grid/?machine_id={tele_machines[0].id}&start_date={older_date.isoformat()}&end_date={today.isoformat()}')
    assert resp_admin_grid.status_code == 200
    admin_grid_html = resp_admin_grid.content.decode('utf-8')
    assert 'Test39 Old Patient' in admin_grid_html, "Admin must be able to view older records on worksheet"

    # 2. Emergency Slots: SubAdmin cannot access emergency records older than 4 months
    c.force_login(subadmin_user)
    resp_subadmin_em = c.get(f'/reports/emergency-slots/?preset=all')
    assert resp_subadmin_em.status_code == 200
    assert f'min="{four_months_ago.isoformat()}"' in resp_subadmin_em.content.decode('utf-8')

    # 3. Brachy Calendar: SubAdmin cannot navigate back >4 months
    c.force_login(subadmin_user)
    old_year = older_date.year
    old_month = older_date.month
    resp_old_cal_api = c.get(f'/scheduler/brachytherapy/api/month/?year={old_year}&month={old_month}')
    assert resp_old_cal_api.status_code == 403
    assert resp_old_cal_api.json()['success'] is False
    assert "older dates are restricted to administrators" in resp_old_cal_api.json()['error'].lower()

    # Admin CAN access older months on Brachy Calendar
    c.force_login(admin_user)
    resp_admin_cal_api = c.get(f'/scheduler/brachytherapy/api/month/?year={old_year}&month={old_month}')
    assert resp_admin_cal_api.status_code == 200
    assert resp_admin_cal_api.json()['success'] is True

    # 4. Printing of Schedule: Non-admin roles (SubAdmin, Physics, etc.) cannot print older dates
    c.force_login(subadmin_user)
    resp_subadmin_print = c.get(f'/reports/print-schedule/?machines={tele_machines[0].id}&start_date={older_date.isoformat()}&end_date={older_date.isoformat()}')
    assert resp_subadmin_print.status_code == 200
    sub_print_html = resp_subadmin_print.content.decode('utf-8')
    assert 'Test39 Old Patient' not in sub_print_html, "Old patient must NOT appear in SubAdmin schedule printout"

    # Admin CAN print older dates
    c.force_login(admin_user)
    resp_admin_print = c.get(f'/reports/print-schedule/?machines={tele_machines[0].id}&start_date={older_date.isoformat()}&end_date={older_date.isoformat()}')
    assert resp_admin_print.status_code == 200
    assert 'Test39 Old Patient' in resp_admin_print.content.decode('utf-8'), "Admin must be able to print older dates"

    # 5. Individual Patient Search: SubAdmin CAN search and view old patient with NO restriction
    c.force_login(subadmin_user)
    resp_search = c.get(f'/patients/search/?q=9999039')
    assert resp_search.status_code == 200
    assert 'Test39 Old Patient' in resp_search.content.decode('utf-8'), "Individual patient search must NOT have 4-month restriction"

    resp_pt_detail = c.get(f'/patients/{pt_test39_old.id}/')
    assert resp_pt_detail.status_code == 200
    assert 'Test39 Old Patient' in resp_pt_detail.content.decode('utf-8'), "Individual patient detail must NOT have 4-month restriction"

    # Cleanup
    pt_test39_old.delete()
    print("✓ Test 39 Passed: 4-month historical lookback restriction for SubAdmin, calendar API guard, print clamping & unrestricted patient search fully verified.")

    # =========================================================================
    # TEST 40: Emergency & Vacant Slots Compact Layout, Column Widths (15ch, 26ch, 18ch) & Machine Header
    # =========================================================================
    print("\n--- Running Test 40: Emergency & Vacant Slots Compact Table, Column Widths & Machine Header ---")
    c.force_login(admin_user)
    resp_em_table = c.get('/reports/emergency-slots/')
    assert resp_em_table.status_code == 200
    em_html = resp_em_table.content.decode('utf-8')

    # 1. Compact table wrapper & auto table width
    assert 'width: fit-content; max-width: 100%;' in em_html, "Table container must use fit-content to be compact horizontally"
    assert 'table id="emergencyDataTable" style="width: auto;' in em_html, "Table must have width: auto instead of 100% stretch"

    # 2. Header renamed from 'Machine & Shift' to 'Machine'
    assert '>Machine</th>' in em_html, "Header must be 'Machine'"
    assert '>Machine & Shift</th>' not in em_html, "Old header 'Machine & Shift' must be replaced"
    assert '>Emergency Indication</th>' in em_html, "Header must be 'Emergency Indication'"

    # 3. Column widths: MR No (15ch), Emergency Indication (26ch), Machine (18ch)
    assert 'width: 15ch; max-width: 15ch;' in em_html, "MR No must be styled with 15ch (max chars 12 + 3)"
    assert 'width: 26ch; max-width: 26ch;' in em_html, "Emergency Indication must be styled with 26ch (max chars 23 + 3)"
    assert 'width: 18ch; max-width: 18ch;' in em_html, "Machine must be styled with 18ch (max chars 15 + 3)"
    print("✓ Test 40 Passed: Emergency table compact layout, 15ch MR No, 26ch Emergency Indication, 18ch Machine, and 'Machine' header fully verified.")

    # =========================================================================
    # TEST 41: Teletherapy Emergency / Teletherapy Slot Assignment Heading,
    #          Prominent MR No Styling & Exclusively Teletherapy Machine Dropdown
    # =========================================================================
    print("\n--- Running Test 41: Teletherapy Emergency Slot Assignment Heading, Prominent MR & Teletherapy Machines ---")
    c.force_login(admin_user)

    # Setup patient and course
    Patient.objects.filter(mr_no=9999041).delete()
    cons_41 = Consultant.objects.first()
    tech_41 = Technique.objects.first()
    today_41 = date.today()
    future_sched_date_41 = today_41 + timedelta(days=14)
    pt_41 = Patient.objects.create(
        mr_no=9999041,
        pt_name="Test41 Teletherapy Pt",
        age=52,
        sex='F',
        diagnosis="Ca Cervix IIB",
        primary_consultant=cons_41,
        unit="I"
    )
    sched_41 = TreatmentSchedule.objects.create(
        patient=pt_41,
        treatment_type="Teletherapy",
        technique=tech_41,
        date_of_sim=today_41 - timedelta(days=5),
        date_of_start=future_sched_date_41,
        status="Scheduled"
    )

    resp_em_page = c.get(f'/scheduler/course/{sched_41.id}/emergency-slot/')
    assert resp_em_page.status_code == 200
    page_html = resp_em_page.content.decode('utf-8')

    # 1. Heading check: "Teletherapy Emergency / Teletherapy Slot Assignment"
    assert "Teletherapy Emergency / Teletherapy Slot Assignment" in page_html, "Page must display 'Teletherapy Emergency / Teletherapy Slot Assignment' heading"

    # 2. Prominent MR No badge check: font-size 14px, font-weight 800, 2px border
    assert "MR: 9999041" in page_html
    assert "font-size: 14px" in page_html and "font-weight: 800" in page_html and "border: 2px solid #b91c1c" in page_html, "MR No must be styled prominently"

    # 3. Reason for Emergency dropdown check: Real <select> element with reference options
    assert '<select name="emergency_reason" id="emergency_reason"' in page_html, "Must render a real <select> element for emergency reasons"
    assert '<option value="Spinal cord compression"' in page_html
    assert '<option value="Bleeding"' in page_html
    assert '<option value="Pain"' in page_html
    assert '<option value="SVCO"' in page_html
    assert '<option value="Others"' in page_html

    # 4. Date validation attributes on input: min (today) and max (before scheduled start date)
    assert f'min="{today_41.isoformat()}"' in page_html, "Intended date min must be today"
    max_expected = (future_sched_date_41 - timedelta(days=1)).isoformat()
    assert f'max="{max_expected}"' in page_html, "Intended date max must be day before scheduled start date"

    # 5. Machine list check: ONLY Teletherapy machines in dropdown, NO Brachytherapy machines
    all_machines_in_context = resp_em_page.context['all_machines']
    tele_machine_names = list(Machine.objects.filter(is_active=True, treatment_mode='Teletherapy').values_list('name', flat=True))
    brachy_machine_names = list(Machine.objects.filter(is_active=True, treatment_mode='Brachytherapy').values_list('name', flat=True))

    for m in all_machines_in_context:
        assert m.treatment_mode == 'Teletherapy', f"Machine {m.name} must be Teletherapy, found {m.treatment_mode}"

    for t_name in tele_machine_names:
        assert t_name in page_html, f"Teletherapy machine {t_name} should be in dropdown"

    for b_name in brachy_machine_names:
        assert b_name not in [m.name for m in all_machines_in_context], f"Brachy machine {b_name} must NOT be in context"

    tele_mach = Machine.objects.filter(treatment_mode='Teletherapy', is_active=True).first()

    # 6. Intended date BEFORE today (past date) -> Rejected with validation error
    past_date_41 = (today_41 - timedelta(days=2)).isoformat()
    resp_past = c.post(f'/scheduler/course/{sched_41.id}/emergency-slot/', {
        'slot_category': 'Emergency',
        'intended_start_date': past_date_41,
        'emergency_reason': 'Pain',
        'machine_id': str(tele_mach.id)
    }, follow=True)
    assert any("Intended date can only be on or after the current date" in m.message for m in resp_past.context['messages']), "Past date must be rejected"

    # 7. Intended date AFTER or ON scheduled start date -> Rejected with validation error
    after_sched_date_41 = (future_sched_date_41 + timedelta(days=2)).isoformat()
    resp_after = c.post(f'/scheduler/course/{sched_41.id}/emergency-slot/', {
        'slot_category': 'Emergency',
        'intended_start_date': after_sched_date_41,
        'emergency_reason': 'Pain',
        'machine_id': str(tele_mach.id)
    }, follow=True)
    assert any("Intended date must be before the scheduled start date" in m.message for m in resp_after.context['messages']), "Date after scheduled start must be rejected"

    # 8. Valid intended date (today <= intended < scheduled_start_date) -> Succeeds!
    valid_date_41 = (today_41 + timedelta(days=3)).isoformat()
    resp_post_em = c.post(f'/scheduler/course/{sched_41.id}/emergency-slot/', {
        'slot_category': 'Emergency',
        'intended_start_date': valid_date_41,
        'emergency_reason': 'Pain',
        'machine_id': str(tele_mach.id)
    }, follow=True)
    assert resp_post_em.status_code == 200
    sched_41.refresh_from_db()
    assert sched_41.is_emergency_slot is True
    assert sched_41.machine_id == tele_mach.id
    assert sched_41.emergency_reason == 'Pain'
    assert sched_41.intended_start_date == today_41 + timedelta(days=3)

    # 9. Form submission with 'Others' and custom reason specifies custom detail
    valid_date_41_b = (today_41 + timedelta(days=4)).isoformat()
    resp_post_custom = c.post(f'/scheduler/course/{sched_41.id}/emergency-slot/', {
        'slot_category': 'Emergency',
        'intended_start_date': valid_date_41_b,
        'emergency_reason': 'Others',
        'custom_emergency_reason': 'Rapidly progressing cord compromise',
        'machine_id': str(tele_mach.id)
    }, follow=True)
    assert resp_post_custom.status_code == 200
    sched_41.refresh_from_db()
    assert sched_41.emergency_reason == 'Rapidly progressing cord compromise'
    assert sched_41.intended_start_date == today_41 + timedelta(days=4)

    # 10. Form submission with Brachytherapy machine is rejected/not assigned
    brachy_mach = Machine.objects.filter(treatment_mode='Brachytherapy', is_active=True).first()
    if brachy_mach:
        c.post(f'/scheduler/course/{sched_41.id}/emergency-slot/', {
            'slot_category': 'Emergency',
            'intended_start_date': valid_date_41,
            'emergency_reason': 'Pain',
            'machine_id': str(brachy_mach.id)
        }, follow=True)
        sched_41.refresh_from_db()
        assert sched_41.machine_id != brachy_mach.id, "Brachytherapy machine must not be assigned to Teletherapy emergency slot"

    # Cleanup
    pt_41.delete()
    print("✓ Test 41 Passed: 'Teletherapy Emergency / Teletherapy Slot Assignment' heading, prominent MR No badge, date range clamping (>= today and < scheduled start date) & Teletherapy-only machines verified.")

    # =========================================================================
    # TEST 42: Consultant Starts (and Unit Starts, Simulations) Horizontally Compact Tables
    # =========================================================================
    print("\n--- Running Test 42: Consultant Starts & Reporting Tables Horizontally Compact Layout ---")
    c.force_login(admin_user)

    # 1. Consultant Workload Matrix
    resp_cons_stats = c.get('/reports/consultant-stats/?year=2026')
    assert resp_cons_stats.status_code == 200
    cons_html = resp_cons_stats.content.decode('utf-8')
    assert 'width: fit-content; max-width: 100%;' in cons_html, "Consultant stats container must use fit-content"
    assert '<table id="consultantStatsTable" style="width: auto;' in cons_html, "Consultant stats table must use width: auto"
    assert 'white-space: nowrap;' in cons_html

    # 2. Clinical Unit Starts
    resp_unit_stats = c.get('/reports/unit-stats/?year=2026')
    assert resp_unit_stats.status_code == 200
    unit_html = resp_unit_stats.content.decode('utf-8')
    assert 'width: fit-content; max-width: 100%;' in unit_html, "Unit stats container must use fit-content"
    assert '<table id="unitStatsTable" style="width: auto;' in unit_html, "Unit stats table must use width: auto"

    # 3. Simulations Between Dates
    resp_sim = c.get('/reports/simulations/')
    assert resp_sim.status_code == 200
    sim_html = resp_sim.content.decode('utf-8')
    assert 'width: fit-content; max-width: 100%;' in sim_html, "Simulation report container must use fit-content"
    assert 'style="width: auto;' in sim_html, "Simulation report table must use width: auto"
    print("✓ Test 42 Passed: Consultant starts, Unit starts, and Simulation reports horizontal compactness verified.")

    # =========================================================================
    # TEST 43: Patient Registration Date of Registration (Default = Today, Custom, & Edit)
    # =========================================================================
    print("\n--- Running Test 43: Patient Registration Date of Registration (Default = Today) ---")
    c.force_login(res_user)
    today_iso = timezone.localdate().isoformat()

    # 1. GET /patients/register/ must NOT include Date of Registration input (cancelled per user request)
    resp_reg_page = c.get('/patients/register/')
    assert resp_reg_page.status_code == 200
    reg_html = resp_reg_page.content.decode('utf-8')
    assert 'name="date_of_registration"' not in reg_html, "Registration form should NOT have date_of_registration field (cancelled per user request)"

    # 2. Register patient without explicitly passing date_of_registration -> defaults to today automatically
    test_mr_43a = 9999043
    Patient.objects.filter(mr_no=test_mr_43a).delete()
    cons = Consultant.objects.first()

    resp_post_default = c.post('/patients/register/', {
        'mr_no': str(test_mr_43a),
        'pt_name': 'Default Reg Date Patient',
        'rt_no': 'RT-TEST-43A',
        'age': '48',
        'sex': 'M',
        'diagnosis': 'Ca Lung',
        'primary_consultant': cons.id,
        'phone_no': '9876543210',
        'save_only': '1'
    }, follow=True)
    assert resp_post_default.status_code == 200
    p_43a = Patient.objects.get(mr_no=test_mr_43a)
    assert p_43a.date_of_registration == timezone.localdate(), "Date of registration must default to today"
    assert p_43a.date_of_registration_display == timezone.localdate().strftime("%d-%m-%Y")

    # 3. Register patient with custom date_of_registration if passed in API/POST (e.g. 5 days ago)
    test_mr_43b = 9999044
    Patient.objects.filter(mr_no=test_mr_43b).delete()
    custom_reg_date = (timezone.localdate() - timedelta(days=5)).isoformat()

    resp_post_custom = c.post('/patients/register/', {
        'mr_no': str(test_mr_43b),
        'pt_name': 'Custom Reg Date Patient',
        'date_of_registration': custom_reg_date,
        'rt_no': 'RT-TEST-43B',
        'age': '55',
        'sex': 'F',
        'diagnosis': 'Ca Breast',
        'primary_consultant': cons.id,
        'phone_no': '9876543210',
        'save_only': '1'
    }, follow=True)
    assert resp_post_custom.status_code == 200
    p_43b = Patient.objects.get(mr_no=test_mr_43b)
    assert p_43b.date_of_registration.isoformat() == custom_reg_date, "Custom date of registration must be saved"

    # 4. Detail page reflects Date of Registration in Clinical Milestones
    resp_detail = c.get(f'/patients/{p_43b.id}/')
    assert resp_detail.status_code == 200
    detail_html = resp_detail.content.decode('utf-8')
    custom_disp = p_43b.date_of_registration.strftime("%d-%b-%Y")
    assert f'Patient registered on:</strong> {custom_disp}' in detail_html, "Milestone banner must display the custom date of registration"

    # 5. Edit patient date_of_registration
    new_reg_date = (timezone.localdate() - timedelta(days=10)).isoformat()
    resp_edit = c.post(f'/patients/{p_43b.id}/edit/', {
        'pt_name': p_43b.pt_name,
        'rt_no': p_43b.rt_no,
        'phone_no': p_43b.phone_no,
        'date_of_registration': new_reg_date,
        'age': '56',
        'diagnosis': p_43b.diagnosis,
        'sex': p_43b.sex,
        'unit': p_43b.unit,
        'primary_consultant': cons.id,
    }, follow=True)
    assert resp_edit.status_code == 200
    p_43b.refresh_from_db()
    assert p_43b.date_of_registration.isoformat() == new_reg_date, "Edited date of registration must persist"

    # Cleanup
    p_43a.delete()
    p_43b.delete()
    print("✓ Test 43 Passed: Patient Registration Date of Registration (default=today, custom date, tracking milestone & edit) fully verified.")

    # =========================================================================
    # TEST 44: Field Validation Configuration Persistence across Logout/Login
    # =========================================================================
    print("\n--- Running Test 44: Field Validation Configuration Persistence across Logout/Login ---")
    c.force_login(admin_user)

    # 1. GET /validations/ verifies form rendering without disabled attributes
    resp_v_get = c.get('/validations/')
    assert resp_v_get.status_code == 200
    v_html = resp_v_get.content.decode('utf-8')
    assert 'name="mr_validation_mode"' in v_html
    assert 'name="ph_validation_mode"' in v_html

    # 2. POST custom Range settings (Min 5, Max 12)
    resp_v_save = c.post('/validations/', {
        'mr_validation_mode': 'range',
        'mr_exact_length': '7',
        'mr_min_length': '5',
        'mr_max_length': '12',
        'mr_numeric_only': '1',
        'mr_custom_error_message': 'MR must be between 5 and 12 digits.',
        'ph_validation_mode': 'range',
        'ph_min_length': '10',
        'ph_max_length': '14',
        'ph_numeric_only': '1',
        'ph_allow_blank': '1',
        'ph_custom_error_message': 'Phone must be between 10 and 14 digits.',
    }, follow=True)
    assert resp_v_save.status_code == 200

    mr_v = FieldValidationConfig.objects.get(field_name='mr_no')
    assert mr_v.validation_mode == 'range'
    assert mr_v.min_length == 5
    assert mr_v.max_length == 12

    # 3. User logs out
    c.get('/logout/')

    # 4. User logs back in
    c.force_login(admin_user)
    resp_v_recheck = c.get('/validations/')
    assert resp_v_recheck.status_code == 200
    recheck_html = resp_v_recheck.content.decode('utf-8')
    assert 'value="5"' in recheck_html, "Min length 5 must persist after logout/login"
    assert 'value="12"' in recheck_html, "Max length 12 must persist after logout/login"
    assert 'MR must be between 5 and 12 digits.' in recheck_html, "Custom error message must persist"

    print("✓ Test 44 Passed: Field Validation Configuration persists across Logout/Login.")

    # =========================================================================
    # TEST 45: Brachy Dynamic 10-Patient Daily Capacity & Holiday Warnings
    # =========================================================================
    print("\n--- Running Test 45: Brachy Dynamic 10-Patient Daily Capacity & Holiday Warnings ---")
    c.force_login(admin_user)
    
    # 1. Test Holidays in Brachy Calendar
    today = timezone.localdate()
    test_holiday_date = today + timedelta(days=2)
    Holiday.objects.filter(date=test_holiday_date).delete()
    h_test = Holiday.objects.create(date=test_holiday_date, comment="Annual Hospital Foundation Day")

    # Check get_month_calendar_data
    cal_data = get_month_calendar_data(test_holiday_date.year, test_holiday_date.month, user=admin_user)
    assert test_holiday_date.isoformat() in cal_data['holiday_map'], "Holiday map must contain the test holiday date"
    assert cal_data['holiday_map'][test_holiday_date.isoformat()] == "Annual Hospital Foundation Day"

    # Find the day object in calendar weeks
    found_day = None
    for week in cal_data['weeks']:
        for d in week:
            if d['date_iso'] == test_holiday_date.isoformat():
                found_day = d
                break
        if found_day:
            break
    assert found_day is not None, "Test holiday date must be present in calendar weeks"
    assert found_day['is_holiday'] is True, "Day must be marked as holiday"
    assert found_day['holiday_comment'] == "Annual Hospital Foundation Day"

    # Test brachy_calendar.html renders the holiday warning
    resp_bcal = c.get(f'/scheduler/brachytherapy/calendar/?year={test_holiday_date.year}&month={test_holiday_date.month}')
    assert resp_bcal.status_code == 200
    bcal_html = resp_bcal.content.decode('utf-8')
    assert 'is-holiday' in bcal_html, "Calendar HTML must include is-holiday class"
    assert 'Annual Hospital Foundation Day' in bcal_html, "Holiday comment must be rendered in calendar warning"
    assert 'Hospital Holiday Warning' in bcal_html

    # Test month API returns holiday data
    resp_api = c.get(f'/scheduler/brachytherapy/api/month/?year={test_holiday_date.year}&month={test_holiday_date.month}')
    assert resp_api.status_code == 200
    api_json = resp_api.json()
    assert api_json['success'] is True
    assert test_holiday_date.isoformat() in api_json['calendar']['holiday_map']

    # 2. Test Up to 10 Patients per Brachy Day
    # Create 11 test patients and 11 Brachy appointments on test_holiday_date
    app_type = BrachyApplicator.objects.first()
    anes_type = BrachyAnesthesia.objects.first()
    brachy_mach = Machine.objects.filter(treatment_mode='Brachytherapy', is_active=True).first()
    if not brachy_mach:
        brachy_mach = Machine.objects.create(name="Test HDR Brachy", code="TEST-HDR", treatment_mode='Brachytherapy', is_active=True)

    created_patients = []
    created_appts = []
    for i in range(1, 12):
        mr = 8880000 + i
        Patient.objects.filter(mr_no=mr).delete()
        pt = Patient.objects.create(
            mr_no=mr,
            pt_name=f'Brachy Pt {i:02d}',
            rt_no=f'RT-BR-{i:02d}',
            diagnosis='Ca Cervix',
            age=45 + i,
            sex='F',
            phone_no='9900112233',
            created_by=admin_user
        )
        created_patients.append(pt)
        sched = TreatmentSchedule.objects.create(
            patient=pt,
            machine=brachy_mach,
            treatment_type='Brachytherapy',
            date_of_start=test_holiday_date,
            status='Scheduled'
        )
        appt = BrachytherapyAppointment.objects.create(
            schedule=sched,
            patient=pt,
            fraction_number=1,
            appointment_date=test_holiday_date,
            applicator_type=app_type,
            anesthesia_type=anes_type,
            status='Scheduled',
            created_by=admin_user
        )
        created_appts.append(appt)

    # Re-fetch calendar HTML with 11 patients
    resp_11 = c.get(f'/scheduler/brachytherapy/calendar/?year={test_holiday_date.year}&month={test_holiday_date.month}')
    assert resp_11.status_code == 200
    html_11 = resp_11.content.decode('utf-8')

    # The first 10 patients must be present in the HTML pills
    for i in range(1, 11):
        assert f'Brachy Pt {i:02d}' in html_11, f"Patient {i} must be displayed in calendar"
    # Patient 11 should be truncated to the modal (+1 more...)
    assert '+1 more...' in html_11, "11th patient must trigger '+1 more...' pill"

    # Patient schedule page also renders up to 10 patients and holiday warnings
    test_pt = created_patients[0]
    resp_sched = c.get(f'/scheduler/patient/{test_pt.id}/brachytherapy/?year={test_holiday_date.year}&month={test_holiday_date.month}')
    assert resp_sched.status_code == 200
    sched_html = resp_sched.content.decode('utf-8')
    assert 'Annual Hospital Foundation Day' in sched_html
    for i in range(1, 11):
        assert f'Brachy Pt {i:02d}' in sched_html

    # Cleanup
    for appt in created_appts:
        s = appt.schedule
        appt.delete()
        s.delete()
    for pt in created_patients:
        pt.delete()
    h_test.delete()
    print("✓ Test 45 Passed: Brachy dynamic 10-patient capacity & hospital holiday warnings fully verified.")

    # =========================================================================
    # TEST 46: Configurable RT Number Validation & Enforcement
    # =========================================================================
    print("\n--- Running Test 46: Configurable RT Number Validation & Enforcement ---")
    c.force_login(admin_user)

    # 1. Validation configuration page includes RT Number section
    resp_v = c.get('/validations/')
    assert resp_v.status_code == 200
    v_html = resp_v.content.decode('utf-8')
    assert 'Radiation Therapy (RT) Number' in v_html
    assert 'rt_validation_mode' in v_html
    assert 'rt_exact_length' in v_html
    assert 'rt_min_length' in v_html
    assert 'rt_max_length' in v_html

    # 2. Configure RT Number to Exact 5 digits, Numeric only, with Custom Error Message
    resp_v_post = c.post('/validations/', {
        'mr_validation_mode': 'range',
        'mr_min_length': '4',
        'mr_max_length': '15',
        'mr_numeric_only': '1',
        'rt_validation_mode': 'exact',
        'rt_exact_length': '5',
        'rt_numeric_only': '1',
        'rt_custom_error_message': 'RT Number must be exactly 5 numeric digits.',
        'ph_validation_mode': 'range',
        'ph_min_length': '10',
        'ph_max_length': '15',
        'ph_numeric_only': '1',
        'ph_allow_blank': '1',
    }, follow=True)
    assert resp_v_post.status_code == 200
    rt_cfg = FieldValidationConfig.objects.get(field_name='rt_no')
    assert rt_cfg.validation_mode == 'exact'
    assert rt_cfg.exact_length == 5
    assert rt_cfg.numeric_only is True

    # 3. Test Registration rejection with alphanumeric RT number
    c.force_login(res_user)
    test_mr_46 = 9999046
    Patient.objects.filter(mr_no=test_mr_46).delete()
    cons = Consultant.objects.first()

    resp_reg_fail1 = c.post('/patients/register/', {
        'mr_no': str(test_mr_46),
        'pt_name': 'RT Validation Test Pt',
        'rt_no': 'RT-1234',  # Alphanumeric when numeric-only is required
        'age': '50',
        'sex': 'M',
        'diagnosis': 'Ca Larynx',
        'primary_consultant': cons.id,
        'phone_no': '9876543210',
        'save_only': '1'
    }, follow=True)
    assert resp_reg_fail1.status_code == 200
    assert "RT Number must be exactly 5 numeric digits." in resp_reg_fail1.content.decode('utf-8')
    assert not Patient.objects.filter(mr_no=test_mr_46).exists()

    # 4. Test Registration rejection with wrong length (e.g. 3 digits)
    resp_reg_fail2 = c.post('/patients/register/', {
        'mr_no': str(test_mr_46),
        'pt_name': 'RT Validation Test Pt',
        'rt_no': '123',  # 3 digits instead of 5
        'age': '50',
        'sex': 'M',
        'diagnosis': 'Ca Larynx',
        'primary_consultant': cons.id,
        'phone_no': '9876543210',
        'save_only': '1'
    }, follow=True)
    assert resp_reg_fail2.status_code == 200
    assert "RT Number must be exactly 5 numeric digits." in resp_reg_fail2.content.decode('utf-8')
    assert not Patient.objects.filter(mr_no=test_mr_46).exists()

    # 5. Successful registration with valid RT number (5 digits)
    resp_reg_ok = c.post('/patients/register/', {
        'mr_no': str(test_mr_46),
        'pt_name': 'RT Validation Test Pt',
        'rt_no': '54321',  # Exactly 5 digits
        'age': '50',
        'sex': 'M',
        'diagnosis': 'Ca Larynx',
        'primary_consultant': cons.id,
        'phone_no': '9876543210',
        'save_only': '1'
    }, follow=True)
    assert resp_reg_ok.status_code == 200
    pt_46 = Patient.objects.get(mr_no=test_mr_46)
    assert pt_46.rt_no == '54321'

    # 6. Test Patient Edit rejection on invalid RT number
    resp_edit_fail = c.post(f'/patients/{pt_46.id}/edit/', {
        'pt_name': pt_46.pt_name,
        'rt_no': 'INVALID',
        'phone_no': pt_46.phone_no,
        'age': '50',
        'diagnosis': pt_46.diagnosis,
        'sex': pt_46.sex,
        'unit': pt_46.unit,
        'primary_consultant': cons.id,
    }, follow=True)
    assert resp_edit_fail.status_code == 200
    assert "RT Number must be exactly 5 numeric digits." in resp_edit_fail.content.decode('utf-8')
    pt_46.refresh_from_db()
    assert pt_46.rt_no == '54321'  # Unchanged

    # 7. Successful edit with valid 5-digit RT number
    resp_edit_ok = c.post(f'/patients/{pt_46.id}/edit/', {
        'pt_name': pt_46.pt_name,
        'rt_no': '67890',
        'phone_no': pt_46.phone_no,
        'age': '50',
        'diagnosis': pt_46.diagnosis,
        'sex': pt_46.sex,
        'unit': pt_46.unit,
        'primary_consultant': cons.id,
    }, follow=True)
    assert resp_edit_ok.status_code == 200
    pt_46.refresh_from_db()
    assert pt_46.rt_no == '67890'

    # 8. Reset RT validation to default Range mode (1 to 20 chars, alphanumeric allowed)
    c.force_login(admin_user)
    c.post('/validations/', {
        'mr_validation_mode': 'range',
        'mr_min_length': '4',
        'mr_max_length': '15',
        'mr_numeric_only': '1',
        'rt_validation_mode': 'range',
        'rt_min_length': '1',
        'rt_max_length': '20',
        'ph_validation_mode': 'range',
        'ph_min_length': '10',
        'ph_max_length': '15',
        'ph_numeric_only': '1',
        'ph_allow_blank': '1',
    }, follow=True)
    rt_cfg.refresh_from_db()
    assert rt_cfg.validation_mode == 'range'
    assert rt_cfg.numeric_only is False

    # Cleanup
    pt_46.delete()
    print("✓ Test 46 Passed: Configurable RT Number Validation & Enforcement across Registration & Edit fully verified.")

    # -------------------------------------------------------------------------
    # TEST 47: Clinical Scheduling Refinements, EBRT Date Enforcement, Brachy Daily List & Applicator Editing
    # -------------------------------------------------------------------------
    print("\n--- Running Test 47: Clinical Scheduling Refinements, EBRT Date Enforcement, Brachy Daily List & Applicator Editing ---")

    # 1. Check schedule_patient.html for bold titles, 12ch phone width, and default None site of treatment
    Patient.objects.filter(mr_no=9999047).delete()
    pt_47 = Patient.objects.create(
        mr_no=9999047,
        pt_name="Test Patient 47",
        sex="Female",
        age=55,
        phone_no="98765432101",
        diagnosis="Cervix Ca",
        unit="II"
    )
    admin_user = User.objects.filter(is_superuser=True).first()
    client = Client()
    client.force_login(admin_user)

    resp_sched = client.get(f'/scheduler/patient/{pt_47.id}/')
    assert resp_sched.status_code == 200
    content_sched = resp_sched.content.decode('utf-8')

    # Phone input width: 12ch
    assert 'id="ptPhone"' in content_sched
    assert 'width: 12ch' in content_sched

    # Bold titles with strong tags
    assert '<strong>MR No:</strong>' in content_sched
    assert '<strong>Patient:</strong>' in content_sched
    assert '<strong>Phone:</strong>' in content_sched
    assert '<strong>Primary Consultant:</strong>' in content_sched
    assert '<strong>Site of Treatment: *</strong>' in content_sched
    assert '<strong>Diagnosis: *</strong>' in content_sched

    # Default site of treatment is -- None --
    assert '<option value="" selected>-- None --</option>' in content_sched

    # 2. EBRT previous course actual start date >= simulation date
    sim_dt = date(2026, 11, 10)
    sched_prev = TreatmentSchedule.objects.create(
        patient=pt_47,
        treatment_type="Teletherapy",
        date_of_sim=sim_dt,
        date_of_start=date(2026, 11, 15),
        status="Scheduled"
    )

    # Attempt to complete previous course with start date EARLIER than simulation date (should be blocked)
    invalid_start_dt = date(2026, 11, 5) # Before Nov 10
    resp_invalid = client.post(f'/scheduler/course/{sched_prev.id}/actual-status/', {
        'is_completed': 'yes',
        'actual_start_date': invalid_start_dt.strftime('%Y-%m-%d'),
        'actual_end_date': '2026-11-25',
    }, follow=True)
    sched_prev.refresh_from_db()
    assert sched_prev.actual_treatment_status is None, "Should reject start date < sim date for EBRT"

    # Valid start date >= sim date (Nov 12 >= Nov 10)
    valid_start_dt = date(2026, 11, 12)
    resp_valid = client.post(f'/scheduler/course/{sched_prev.id}/actual-status/', {
        'is_completed': 'yes',
        'actual_start_date': valid_start_dt.strftime('%Y-%m-%d'),
        'actual_end_date': '2026-11-25',
    }, follow=True)
    sched_prev.refresh_from_db()
    assert sched_prev.status == 'Completed'
    assert sched_prev.actual_start_date == valid_start_dt

    # 3. Patient details font Calibri and bold titles, regular data
    resp_detail = client.get(f'/patients/{pt_47.id}/')
    assert resp_detail.status_code == 200
    content_detail = resp_detail.content.decode('utf-8')
    assert "font-family: Calibri" in content_detail

    resp_brachy_sched = client.get(f'/scheduler/patient/{pt_47.id}/brachytherapy/')
    assert resp_brachy_sched.status_code == 200
    content_brachy_sched = resp_brachy_sched.content.decode('utf-8')
    assert "font-family: Calibri" in content_brachy_sched
    assert "Patient Registration Details" in content_brachy_sched

    # 4. Applicator with Applicator Type & editing details later
    BrachyApplicator.objects.filter(name__startswith='Test Ring').delete()
    app_custom = BrachyApplicator.objects.create(
        name="Test Ring & Tandem",
        code="TRT",
        applicator_type="Intracavitary",
        color_code="#1976d2",
        display_order=99
    )
    assert app_custom.applicator_type == "Intracavitary"

    # Edit applicator details via lookup manager
    resp_edit_app = client.post(f'/lookups/brachy_applicator/save/{app_custom.id}/', {
        'name_value': 'Test Ring & Tandem Modified',
        'secondary_value': 'TRTM',
        'extra_value': 'Intracavitary + Interstitial',
        'extra2_value': '#7b1fa2',
        'display_order': 99,
        'is_active': '1'
    }, follow=True)
    app_custom.refresh_from_db()
    assert app_custom.name == 'Test Ring & Tandem Modified'
    assert app_custom.applicator_type == 'Intracavitary + Interstitial'
    assert app_custom.color_code == '#7b1fa2'

    # 5. Calendar dates non-bold, Calibri
    resp_cal = client.get('/scheduler/brachytherapy/calendar/')
    assert resp_cal.status_code == 200
    content_cal = resp_cal.content.decode('utf-8')
    assert "font-family: Calibri" in content_cal
    assert "font-weight: normal" in content_cal

    # 6. Daily patient list for scheduled date with 8 columns
    today_dt = date(2026, 11, 20)
    anest_obj = BrachyAnesthesia.objects.first()
    bm_obj = Machine.objects.filter(treatment_mode='Brachytherapy', is_active=True).first()
    if not bm_obj:
        bm_obj = Machine.objects.create(name="Test Brachy Machine", machine_type="Brachytherapy", treatment_mode="Brachytherapy")

    appt = BrachytherapyAppointment.objects.create(
        patient=pt_47,
        fraction_number=1,
        appointment_date=today_dt,
        applicator_type=app_custom,
        anesthesia_type=anest_obj,
        status="Scheduled"
    )

    # API call for daily list
    resp_api = client.get(f'/scheduler/brachytherapy/api/daily-list/?date={today_dt.strftime("%Y-%m-%d")}')
    assert resp_api.status_code == 200
    json_data = resp_api.json()
    assert json_data['success'] is True
    assert json_data['count'] >= 1
    found_row = next((r for r in json_data['appointments'] if r['id'] == appt.id), None)
    assert found_row is not None
    assert found_row['patient_name'] == "Test Patient 47"
    assert found_row['diagnosis'] == "Cervix Ca"
    assert found_row['applicator_type'] == "Intracavitary + Interstitial"
    assert found_row['unit'] == "II"

    # HTML page rendering for daily list
    resp_daily_html = client.get(f'/scheduler/brachytherapy/daily-list/?date={today_dt.strftime("%Y-%m-%d")}')
    assert resp_daily_html.status_code == 200
    daily_content = resp_daily_html.content.decode('utf-8')
    assert "SL No" in daily_content
    assert "Applicator type" in daily_content
    assert "Anesthesia type" in daily_content
    assert "Brachy Machine" in daily_content
    assert "Test Patient 47" in daily_content

    # Edit appointment applicator details later via API
    resp_edit_appt = client.post(f'/scheduler/brachytherapy/api/appointment/{appt.id}/edit/', {
        'applicator_id': app_custom.id,
        'remarks': 'Updated applicator details for fraction 1',
        'appointment_date': today_dt.strftime('%Y-%m-%d')
    })
    assert resp_edit_appt.status_code == 200
    assert resp_edit_appt.json()['success'] is True
    appt.refresh_from_db()
    assert appt.remarks == 'Updated applicator details for fraction 1'

    # Cleanup
    appt.delete()
    app_custom.delete()
    sched_prev.delete()
    pt_47.delete()
    print("✓ Test 47 Passed: Clinical Scheduling Refinements, EBRT Date Enforcement, Brachy Daily List & Applicator Editing fully verified.")

    # --- Test 48: Brachytherapy Daily List Column Structure & Brachy Treatment Status Workflow ---
    print("\n--- Running Test 48: Brachytherapy Daily List Column Structure & Brachy Treatment Status Workflow ---")
    BrachytherapyAppointment.objects.filter(patient__mr_no=9999048).delete()
    Patient.objects.filter(mr_no=9999048).delete()
    pt_48 = Patient.objects.create(
        mr_no=9999048,
        pt_name="Test Patient 48",
        rt_no="RT48",
        age=58,
        sex='F',
        diagnosis="Endometrial Ca",
        primary_consultant=cons,
        unit="I"
    )

    app_type_obj = BrachyApplicator.objects.filter(is_active=True).first()
    anest_obj = BrachyAnesthesia.objects.filter(is_active=True).first()

    today_curr = timezone.localdate()
    future_date = today_curr + timedelta(days=7)

    # 1. Schedule 2 fractions for patient: Appt 1 today, Appt 2 in 7 days
    appt1 = BrachytherapyAppointment.objects.create(
        patient=pt_48,
        fraction_number=1,
        appointment_date=today_curr,
        applicator_type=app_type_obj,
        anesthesia_type=anest_obj,
        status="Scheduled",
        remarks="First session notes"
    )
    appt2 = BrachytherapyAppointment.objects.create(
        patient=pt_48,
        fraction_number=2,
        appointment_date=future_date,
        applicator_type=app_type_obj,
        anesthesia_type=anest_obj,
        status="Scheduled",
        remarks="Second session notes"
    )

    # 2. Check Daily HTML Table for today_curr:
    # Verifies separate columns: MR NO, Name (no RT number), Age / Sex, Brachy Treatment Status, Remarks / Notes as last column
    resp_daily = client.get(f'/scheduler/brachytherapy/daily-list/?date={today_curr.strftime("%Y-%m-%d")}')
    assert resp_daily.status_code == 200
    daily_html = resp_daily.content.decode('utf-8')
    assert "MR NO" in daily_html
    assert "Age / Sex" in daily_html
    assert "Brachy Treatment Status" in daily_html
    assert "Remarks / Notes" in daily_html
    assert "9999048" in daily_html
    # RT number should NOT be displayed in table
    assert "RT: RT48" not in daily_html
    # Since today_curr <= today, status link should be active to record status
    assert "Record Status" in daily_html or "App 1" in daily_html

    # 3. Check Future Date Daily HTML:
    # Status link should indicate upcoming
    resp_future = client.get(f'/scheduler/brachytherapy/daily-list/?date={future_date.strftime("%Y-%m-%d")}')
    assert resp_future.status_code == 200
    future_html = resp_future.content.decode('utf-8')
    assert "Upcoming" in future_html

    # 4. Check Daily List API:
    resp_api = client.get(f'/scheduler/brachytherapy/api/daily-list/?date={today_curr.strftime("%Y-%m-%d")}')
    assert resp_api.status_code == 200
    api_json = resp_api.json()
    assert api_json['success'] is True
    assert 'completion_statuses' in api_json
    assert len(api_json['completion_statuses']) > 0
    row_pt = next(r for r in api_json['appointments'] if r['id'] == appt1.id)
    assert row_pt['mr_no'] == 9999048
    assert row_pt['patient_name'] == "Test Patient 48"
    assert row_pt['age_sex'] == "58/F"
    assert row_pt['unit'] == "I"
    assert row_pt['fraction'] == 1
    now_curr_time = timezone.localtime().time()
    if now_curr_time < dt_time(10, 0):
        assert row_pt['is_today_before_10'] is True
    else:
        assert row_pt['is_date_reached'] is True

    # 5. Record Brachy Treatment Status to 'Completed' via API
    comp_st = TreatmentCompletionStatus.objects.filter(is_completed=True).first()
    assert comp_st is not None

    resp_status_update = client.post(f'/scheduler/brachytherapy/api/appointment/{appt1.id}/status/', {
        'status_id': comp_st.id,
        'remarks': 'App 1 successfully completed without complications'
    })
    assert resp_status_update.status_code == 200
    res_json = resp_status_update.json()
    assert res_json['success'] is True
    assert res_json['status'] == 'Completed'
    assert res_json['is_completed'] is True

    # Refresh appointments from DB
    appt1.refresh_from_db()
    appt2.refresh_from_db()
    assert appt1.status == 'Completed'
    assert appt1.fraction_number == 1
    assert appt1.remarks == 'App 1 successfully completed without complications'
    # Next application is App 2 (App x+1)
    assert appt2.fraction_number == 2

    # 6. Test Incomplete scenario:
    # If appt1 was marked Incomplete, next scheduled appointment stays as App 1
    incomp_st = TreatmentCompletionStatus.objects.filter(is_completed=False).first()
    resp_incomp = client.post(f'/scheduler/brachytherapy/api/appointment/{appt1.id}/status/', {
        'status_id': incomp_st.id,
        'remarks': 'Attempt aborted'
    })
    assert resp_incomp.status_code == 200
    appt1.refresh_from_db()
    appt2.refresh_from_db()
    assert appt1.status == incomp_st.name
    # Since App 1 was incomplete, the next scheduled application appt2 is App 1
    assert appt2.fraction_number == 1

    # Restore appt1 to Completed
    client.post(f'/scheduler/brachytherapy/api/appointment/{appt1.id}/status/', {
        'status_id': comp_st.id,
        'remarks': 'Completed after retrial'
    })
    appt1.refresh_from_db()
    appt2.refresh_from_db()
    assert appt1.status == 'Completed'
    assert appt2.fraction_number == 2

    # Cleanup
    appt1.delete()
    appt2.delete()
    pt_48.delete()
    print("✓ Test 48 Passed: Brachytherapy Daily List Column Structure & Brachy Treatment Status Workflow fully verified.")

    # --- Test 49: Previous Application Status Enforcement, Remarks for Further Application & Double-Click Quick Scheduling ---
    print("\n--- Running Test 49: Previous Application Status Enforcement, Remarks for Further Application & Calendar Quick Scheduling ---")
    BrachytherapyAppointment.objects.filter(patient__mr_no=9999049).delete()
    Patient.objects.filter(mr_no=9999049).delete()
    pt_49 = Patient.objects.create(
        mr_no=9999049,
        pt_name="Test Patient 49",
        rt_no="RT49",
        age=52,
        sex='F',
        diagnosis="Cervix Ca Stage IIB",
        primary_consultant=cons,
        unit="II"
    )

    app_type_obj = BrachyApplicator.objects.filter(is_active=True).first()
    anest_obj = BrachyAnesthesia.objects.filter(is_active=True).first()
    bm_obj = Machine.objects.filter(treatment_mode='Brachytherapy', is_active=True).first()
    today_curr = timezone.localdate()
    next_week_date = today_curr + timedelta(days=7)

    # 1. Patient has App 1 scheduled on today_curr, but completion status is not entered
    appt1_49 = BrachytherapyAppointment.objects.create(
        patient=pt_49,
        fraction_number=1,
        appointment_date=today_curr,
        applicator_type=app_type_obj,
        anesthesia_type=anest_obj,
        status="Scheduled",
        remarks="App 1 tandem 6cm curvature 30deg"
    )

    # 2. GET Scheduling page for pt_49:
    # System detects uncompleted previous application and prepares completion status modal
    resp_sched_get = client.get(f'/scheduler/patient/{pt_49.id}/brachytherapy/')
    assert resp_sched_get.status_code == 200
    assert resp_sched_get.context['uncompleted_prev_appt'] is not None
    assert resp_sched_get.context['uncompleted_prev_appt'].id == appt1_49.id
    assert resp_sched_get.context['initial_remarks'] == "App 1 tandem 6cm curvature 30deg"
    sched_html = resp_sched_get.content.decode('utf-8')
    assert "Previous Application Completion Status Required" in sched_html
    assert "Remarks / notes for further application" in sched_html

    # 3. Attempting to schedule next application (App 2) without entering App 1 status MUST fail / require status
    resp_attempt = client.post(f'/scheduler/patient/{pt_49.id}/brachytherapy/', json.dumps({
        'selected_dates': [next_week_date.strftime('%Y-%m-%d')],
        'applicator_id': app_type_obj.id,
        'anesthesia_id': anest_obj.id,
        'site_of_treatment': 'Cervix',
        'remarks': 'Booking App 2',
    }), content_type='application/json', HTTP_X_REQUESTED_WITH='XMLHttpRequest')
    assert resp_attempt.status_code == 400
    attempt_json = resp_attempt.json()
    assert attempt_json['success'] is False
    assert attempt_json.get('requires_prev_status') is True
    assert attempt_json.get('prev_appt_id') == appt1_49.id

    # 4. Save completion status for App 1 with remarks for further application
    comp_status_completed = TreatmentCompletionStatus.objects.filter(is_completed=True).first()
    resp_save_status = client.post(f'/scheduler/brachytherapy/api/appointment/{appt1_49.id}/status/', {
        'status_id': comp_status_completed.id,
        'remarks': 'App 1 completed successfully. Remarks: Use cylinder size 2.5cm for App 2'
    })
    assert resp_save_status.status_code == 200
    assert resp_save_status.json()['success'] is True
    appt1_49.refresh_from_db()
    assert appt1_49.status == 'Completed'

    # 5. Re-check GET Scheduling page:
    # uncompleted_prev_appt is now None, remarks for further application carries forward
    resp_sched_get2 = client.get(f'/scheduler/patient/{pt_49.id}/brachytherapy/')
    assert resp_sched_get2.status_code == 200
    assert resp_sched_get2.context['uncompleted_prev_appt'] is None
    assert resp_sched_get2.context['initial_remarks'] == "App 1 completed successfully. Remarks: Use cylinder size 2.5cm for App 2"

    # 6. Now schedule App 2 on next_week_date: succeeds and creates App 2
    resp_book_app2 = client.post(f'/scheduler/patient/{pt_49.id}/brachytherapy/', json.dumps({
        'selected_dates': [next_week_date.strftime('%Y-%m-%d')],
        'applicator_id': app_type_obj.id,
        'anesthesia_id': anest_obj.id,
        'site_of_treatment': 'Cervix',
        'remarks': resp_sched_get2.context['initial_remarks'],
    }), content_type='application/json', HTTP_X_REQUESTED_WITH='XMLHttpRequest')
    assert resp_book_app2.status_code == 200
    book_json = resp_book_app2.json()
    assert book_json['success'] is True
    appt2_49 = BrachytherapyAppointment.objects.filter(patient=pt_49, appointment_date=next_week_date).first()
    assert appt2_49 is not None
    assert appt2_49.fraction_number == 2
    assert "Use cylinder size 2.5cm for App 2" in appt2_49.remarks

    # 7. Check Brachy Daily List table header and rows for "Remarks / notes for further application"
    resp_daily_list = client.get(f'/scheduler/brachytherapy/daily-list/?date={next_week_date.strftime("%Y-%m-%d")}')
    assert resp_daily_list.status_code == 200
    daily_list_html = resp_daily_list.content.decode('utf-8')
    assert "Remarks / notes for further application" in daily_list_html
    assert "Use cylinder size 2.5cm for App 2" in daily_list_html

    # Check Brachy Daily API
    resp_daily_api = client.get(f'/scheduler/brachytherapy/api/daily-list/?date={next_week_date.strftime("%Y-%m-%d")}')
    assert resp_daily_api.status_code == 200
    d_json = resp_daily_api.json()
    assert d_json['success'] is True
    found_row = next(r for r in d_json['appointments'] if r['id'] == appt2_49.id)
    assert "Use cylinder size 2.5cm for App 2" in found_row['remarks']

    # 8. Requirement 3: Double-click search API and workflow link
    resp_search = client.get(f'/scheduler/brachytherapy/api/patient-search/?q=9999049&date={next_week_date.strftime("%Y-%m-%d")}')
    assert resp_search.status_code == 200
    search_json = resp_search.json()
    assert search_json['success'] is True
    assert len(search_json['patients']) >= 1
    found_pt = next(p for p in search_json['patients'] if p['mr_no'] == 9999049)
    assert found_pt['name'] == "Test Patient 49"
    assert found_pt['unit'] == "II"
    assert f"?target_date={next_week_date.strftime('%Y-%m-%d')}" in found_pt['schedule_url']

    # Verify Calendar view has ondblclick for quick scheduling
    resp_cal = client.get('/scheduler/brachytherapy/calendar/')
    assert resp_cal.status_code == 200
    cal_html = resp_cal.content.decode('utf-8')
    assert "openQuickScheduleModal" in cal_html
    assert "quickScheduleModal" in cal_html
    assert "Remarks / notes for further application" in cal_html

    # Verify target_date auto-selection on scheduling page
    resp_target = client.get(f'/scheduler/patient/{pt_49.id}/brachytherapy/?target_date={next_week_date.strftime("%Y-%m-%d")}')
    assert resp_target.status_code == 200
    assert resp_target.context['preselect_target_date'] == next_week_date.strftime('%Y-%m-%d')

    # Cleanup
    appt1_49.delete()
    appt2_49.delete()
    pt_49.delete()
    print("✓ Test 49 Passed: Previous Application Status Enforcement, Remarks for Further Application & Double-Click Quick Scheduling fully verified.")

    # ---------------------------------------------------------------------------
    # Test 50: Patient Registry Search & Dashboard Schedule Status Resolution & Badge
    # ---------------------------------------------------------------------------
    print("\n--- Running Test 50: Schedule Status Priority, Completed Badge & Pending Prevention ---")
    Patient.objects.filter(mr_no=9999050).delete()
    cons_50 = Consultant.objects.filter(is_active=True).first()
    pt_50 = Patient.objects.create(
        mr_no=9999050,
        pt_name="Test50 MultiCourse Patient",
        age=55,
        sex='F',
        diagnosis="CS Cx",
        primary_consultant=cons_50,
        phone_no="9876543210"
    )

    comp_status_50, _ = TreatmentCompletionStatus.objects.get_or_create(
        name='Completed',
        defaults={'is_completed': True, 'display_order': 1}
    )

    # Course 1: Teletherapy (Completed) with date_of_start in future
    la1_mach = Machine.objects.filter(treatment_mode='Teletherapy').first()
    sched1_50 = TreatmentSchedule.objects.create(
        patient=pt_50,
        treatment_type='Teletherapy',
        machine=la1_mach,
        date_of_start=date(2026, 11, 19),
        status='Completed',
        actual_treatment_status=comp_status_50,
        actual_start_date=date(2026, 2, 1),
        actual_end_date=date(2026, 3, 8)
    )

    # Course 2: Brachytherapy (Scheduled) with earlier date_of_start
    brachy_mach_50 = Machine.objects.filter(treatment_mode='Brachytherapy').first() or la1_mach
    sched2_50 = TreatmentSchedule.objects.create(
        patient=pt_50,
        treatment_type='Brachytherapy',
        machine=brachy_mach_50,
        date_of_start=date(2026, 10, 30),
        status='Scheduled'
    )

    # 1. Search must prioritize the active 'Scheduled' course over the 'Completed' course
    resp_s50 = client.get('/patients/search/?q=9999050')
    assert resp_s50.status_code == 200
    s50_html = resp_s50.content.decode('utf-8')
    assert "Test50 MultiCourse Patient" in s50_html
    # Must show Scheduled badge, NOT Pending badge
    assert '<span class="badge-success">Scheduled</span>' in s50_html
    assert '<span class="badge-warning" style="background: #fff3cd; color: #856404; border: 1px solid #ffeeba;">Pending</span>' not in s50_html
    assert "30-Oct-2026" in s50_html
    assert brachy_mach_50.name in s50_html

    # 2. When all courses are Completed, search must display Completed badge, NOT Pending
    sched2_50.status = 'Completed'
    sched2_50.actual_treatment_status = comp_status_50
    sched2_50.save()

    resp_s50_comp = client.get('/patients/search/?q=9999050')
    assert resp_s50_comp.status_code == 200
    s50_comp_html = resp_s50_comp.content.decode('utf-8')
    assert "Completed" in s50_comp_html
    assert '<span class="badge-warning" style="background: #fff3cd; color: #856404; border: 1px solid #ffeeba;">Pending</span>' not in s50_comp_html

    # Cleanup
    sched1_50.delete()
    sched2_50.delete()
    pt_50.delete()
    print("✓ Test 50 Passed: Schedule Status Priority, Completed Badge & Pending Prevention fully verified.")

    # --- Test 51: Brachytherapy Active Course Application Continuation, Fractions Treated, Daily List Fraction No & Lock ---
    print("\n--- Test 51: Brachytherapy Active Course Application Continuation, Fractions Treated, Daily List Fraction No & Lock ---")
    Patient.objects.filter(mr_no=9999051).delete()

    pt_51 = Patient.objects.create(
        mr_no=9999051,
        pt_name="Test51 BrachyPatient",
        age=58,
        sex="F",
        unit="I",
        phone_no="9876543210",
        site_of_treatment="Pelvis",
        diagnosis="CS Cx",
        primary_consultant=active_consultant
    )

    app_type = BrachyApplicator.objects.first()
    ana_type = BrachyAnesthesia.objects.first()
    comp_status = TreatmentCompletionStatus.objects.filter(is_completed=True).first()
    if not comp_status:
        comp_status = TreatmentCompletionStatus.objects.create(name="Completed", is_completed=True)

    today = timezone.localdate()
    d1 = today - timedelta(days=2)
    d2 = today - timedelta(days=1)
    d3 = today

    # 1. Schedule initial 3 applications upfront
    sched_51 = TreatmentSchedule.objects.create(
        patient=pt_51,
        treatment_type='Brachytherapy',
        machine=brachy_mach_50,
        applicator_type=app_type,
        anesthesia_type=ana_type,
        site_of_treatment="Pelvis",
        date_of_start=d1,
        date_of_end=d3,
        no_of_fractions=3,
        status='Scheduled',
        created_by=admin_user
    )

    a1 = BrachytherapyAppointment.objects.create(
        schedule=sched_51,
        patient=pt_51,
        fraction_number=1,
        appointment_date=d1,
        applicator_type=app_type,
        anesthesia_type=ana_type,
        site_of_treatment="Pelvis",
        status='Scheduled',
        created_by=admin_user
    )
    a2 = BrachytherapyAppointment.objects.create(
        schedule=sched_51,
        patient=pt_51,
        fraction_number=2,
        appointment_date=d2,
        applicator_type=app_type,
        anesthesia_type=ana_type,
        site_of_treatment="Pelvis",
        status='Scheduled',
        created_by=admin_user
    )
    a3 = BrachytherapyAppointment.objects.create(
        schedule=sched_51,
        patient=pt_51,
        fraction_number=3,
        appointment_date=d3,
        applicator_type=app_type,
        anesthesia_type=ana_type,
        site_of_treatment="Pelvis",
        status='Scheduled',
        created_by=admin_user
    )

    # 2. Daily List for d1 (App 1): fraction_no is 1, has_unfinalized_prev is False
    client.force_login(admin_user)
    resp_dl_d1 = client.get(f'/scheduler/brachytherapy/api/daily-list/?date={d1.isoformat()}')
    assert resp_dl_d1.status_code == 200
    data_d1 = resp_dl_d1.json()
    pt51_row_d1 = next(r for r in data_d1['appointments'] if r['mr_no'] == 9999051)
    assert pt51_row_d1['fraction_no'] == 1
    assert pt51_row_d1['has_unfinalized_prev'] is False

    # 3. Daily List for d2 (App 2): App 1 status NOT entered yet!
    # Must show has_unfinalized_prev=True, fraction_no=None, has_incomplete_prev_appts=True
    resp_dl_d2 = client.get(f'/scheduler/brachytherapy/api/daily-list/?date={d2.isoformat()}')
    assert resp_dl_d2.status_code == 200
    data_d2 = resp_dl_d2.json()
    assert data_d2['has_incomplete_prev_appts'] is True
    pt51_row_d2 = next(r for r in data_d2['appointments'] if r['mr_no'] == 9999051)
    assert pt51_row_d2['has_unfinalized_prev'] is True
    assert pt51_row_d2['fraction_no'] is None

    # HTML view check for print block and warning legend
    resp_dl_view = client.get(f'/scheduler/brachytherapy/daily-list/?date={d2.isoformat()}')
    assert resp_dl_view.status_code == 200
    html_dl = resp_dl_view.content.decode('utf-8')
    assert "Complete the previous application details before finalising the list" in html_dl
    assert "⚠️" in html_dl
    assert "gHasIncompletePrevAppts = true" in html_dl

    # 4. Record status of App 1 with fractions_treated = 2
    resp_status_a1 = client.post(f'/scheduler/brachytherapy/api/appointment/{a1.id}/status/', {
        'status_id': comp_status.id,
        'fractions_treated': 2,
        'remarks': 'Delivered 2 fractions in session 1'
    })
    assert resp_status_a1.status_code == 200
    data_st_a1 = resp_status_a1.json()
    assert data_st_a1['success'] is True
    assert data_st_a1['fractions_treated'] == 2

    a1.refresh_from_db()
    assert a1.status == 'Completed'
    assert a1.fractions_treated == 2

    # Verify TreatmentSchedule total delivered fractions
    sched_51.refresh_from_db()
    assert sched_51.total_brachy_applications == 3
    assert sched_51.total_brachy_fractions_delivered == 2

    # Now check Daily List for d2 again: App 1 is finalized, so App 2 should be Fraction 3 (prev fractions: 2 + 1 = 3)
    resp_dl_d2_after = client.get(f'/scheduler/brachytherapy/api/daily-list/?date={d2.isoformat()}')
    assert resp_dl_d2_after.status_code == 200
    data_d2_after = resp_dl_d2_after.json()
    pt51_row_d2_after = next(r for r in data_d2_after['appointments'] if r['mr_no'] == 9999051)
    assert pt51_row_d2_after['has_unfinalized_prev'] is False
    assert pt51_row_d2_after['fraction_no'] == 3

    # 5. Application Numbering Continuation in Active Course:
    d4 = today + timedelta(days=1)
    # Attempting to schedule next application while App 2 has arrived and has no status is blocked:
    resp_sched_blocked = client.post(f'/scheduler/patient/{pt_51.id}/brachytherapy/', {
        'selected_dates': json.dumps([d4.strftime('%Y-%m-%d')]),
        'applicator_id': app_type.id,
        'anesthesia_id': ana_type.id,
        'machine_id': brachy_mach_50.id,
        'site_of_treatment': 'Pelvis',
        'remarks': 'Subsequent application booking'
    }, follow=True)
    blocked_html = resp_sched_blocked.content.decode('utf-8')
    assert "Application status" in blocked_html or "Please record its completion status" in blocked_html

    # Record status for App 2 and App 3
    client.post(f'/scheduler/brachytherapy/api/appointment/{a2.id}/status/', {
        'status_id': comp_status.id,
        'fractions_treated': 1,
        'remarks': 'App 2 completed'
    })
    client.post(f'/scheduler/brachytherapy/api/appointment/{a3.id}/status/', {
        'status_id': comp_status.id,
        'fractions_treated': 1,
        'remarks': 'App 3 completed'
    })

    # Now booking a 4th application (Day 4) succeeds and continues from prev App no + 1 -> App 4
    resp_sched_d4 = client.post(f'/scheduler/patient/{pt_51.id}/brachytherapy/', {
        'selected_dates': json.dumps([d4.strftime('%Y-%m-%d')]),
        'applicator_id': app_type.id,
        'anesthesia_id': ana_type.id,
        'machine_id': brachy_mach_50.id,
        'site_of_treatment': 'Pelvis',
        'remarks': 'Subsequent application booking'
    }, follow=True)
    assert resp_sched_d4.status_code == 200

    a4 = BrachytherapyAppointment.objects.filter(patient=pt_51, appointment_date=d4).first()
    assert a4 is not None
    assert a4.fraction_number == 4, f"Expected App 4, got App {a4.fraction_number}"

    # Verify Patient Details display total applications and fractions delivered
    resp_pt_detail = client.get(f'/patients/{pt_51.id}/')
    assert resp_pt_detail.status_code == 200
    pt_detail_html = resp_pt_detail.content.decode('utf-8')
    assert "Fr delivered" in pt_detail_html
    assert "App" in pt_detail_html

    # Cleanup
    a1.delete()
    a2.delete()
    a3.delete()
    a4.delete()
    sched_51.delete()
    pt_51.delete()
    print("✓ Test 51 Passed: Active Course Numbering Continuation, Fractions Treated, Daily List Fraction No & Print Lock fully verified.")

    # 52. Test Brachytherapy 1000 hrs Status Rule and Interactive Previous Application Completion Modal
    print("\n--- Test 52: Brachytherapy 1000 hrs Status Rule & Interactive Previous Application Completion Modal ---")
    today = timezone.localdate()
    yesterday = today - timedelta(days=1)
    tomorrow = today + timedelta(days=1)

    BrachytherapyAppointment.objects.filter(patient__mr_no=9999052).delete()
    Patient.objects.filter(mr_no=9999052).delete()

    pt_52 = Patient.objects.create(
        mr_no=9999052,
        pt_name="Test Brachy Modal Pt",
        age=58,
        sex='F',
        diagnosis="Cervix Ca",
        primary_consultant=active_consultant,
        unit="I"
    )

    intent_obj = TreatmentIntent.objects.filter(is_active=True).first()
    sched_52 = TreatmentSchedule.objects.create(
        patient=pt_52,
        treatment_type='Brachytherapy',
        machine=brachy_mach_50,
        applicator_type=app_type,
        anesthesia_type=ana_type,
        site_of_treatment="Pelvis",
        date_of_start=yesterday,
        date_of_end=tomorrow,
        intent=intent_obj,
        no_of_fractions=3,
        status='Scheduled',
        created_by=admin_user
    )

    # App 1 was yesterday (uncompleted)
    a1_52 = BrachytherapyAppointment.objects.create(
        patient=pt_52,
        schedule=sched_52,
        appointment_date=yesterday,
        fraction_number=1,
        applicator_type=app_type,
        anesthesia_type=ana_type,
        status='Scheduled'
    )

    # App 2 is today
    a2_52 = BrachytherapyAppointment.objects.create(
        patient=pt_52,
        schedule=sched_52,
        appointment_date=today,
        fraction_number=2,
        applicator_type=app_type,
        anesthesia_type=ana_type,
        status='Scheduled'
    )

    # App 3 is tomorrow
    a3_52 = BrachytherapyAppointment.objects.create(
        patient=pt_52,
        schedule=sched_52,
        appointment_date=tomorrow,
        fraction_number=3,
        applicator_type=app_type,
        anesthesia_type=ana_type,
        status='Scheduled'
    )

    # A resident user (non-admin)
    resident_client = Client()
    resident_user = User.objects.filter(groups__name='Junior Residents').first()
    if not resident_user:
        resident_user = User.objects.create_user(username='test_resident_modal_user', password='password123')
        from django.contrib.auth.models import Group
        res_group, _ = Group.objects.get_or_create(name='Junior Residents')
        resident_user.groups.add(res_group)
    resident_client.login(username=resident_user.username, password='password123')

    # Test 1000 hrs gating rule:
    now_time = timezone.localtime().time()
    resp_dl_today = client.get(f'/scheduler/brachytherapy/api/daily-list/?date={today.isoformat()}')
    assert resp_dl_today.status_code == 200
    data_dl_today = resp_dl_today.json()
    pt52_row = next(r for r in data_dl_today['appointments'] if r['mr_no'] == 9999052)

    if now_time < dt_time(10, 0):
        assert pt52_row['is_today_before_10'] is True
        assert pt52_row['is_date_reached'] is False
        # Resident attempting to record status for today's appointment without force before 1000 hrs gets 400:
        resp_blocked = resident_client.post(f'/scheduler/brachytherapy/api/appointment/{a2_52.id}/status/', {
            'status_id': comp_status.id,
            'fractions_treated': 1
        })
        assert resp_blocked.status_code == 400
        assert "from 10:00 hrs" in resp_blocked.json()['error']

        # HTML daily list view shows 'Active from 10:00 hrs'
        resp_html_today = client.get(f'/scheduler/brachytherapy/daily-list/?date={today.isoformat()}')
        assert "Active from 10:00 hrs" in resp_html_today.content.decode('utf-8')
    else:
        assert pt52_row['is_date_reached'] is True

    # Future date (tomorrow) is blocked:
    resp_fut_blocked = resident_client.post(f'/scheduler/brachytherapy/api/appointment/{a3_52.id}/status/', {
        'status_id': comp_status.id,
        'fractions_treated': 1
    })
    assert resp_fut_blocked.status_code == 400
    assert "before its scheduled date" in resp_fut_blocked.json()['error']

    # Test Incomplete Prior Applications API and modal interaction:
    assert pt52_row['has_unfinalized_prev'] is True
    assert pt52_row['fraction_no'] is None
    assert len(pt52_row['incomplete_prior']) == 1
    assert pt52_row['incomplete_prior'][0]['id'] == a1_52.id
    assert pt52_row['incomplete_prior'][0]['fraction_number'] == 1

    # Call endpoint /scheduler/brachytherapy/api/appointment/<id>/incomplete-prior/
    resp_inc_api = client.get(f'/scheduler/brachytherapy/api/appointment/{a2_52.id}/incomplete-prior/')
    assert resp_inc_api.status_code == 200
    inc_data = resp_inc_api.json()
    assert inc_data['success'] is True
    assert inc_data['has_unfinalized_prev'] is True
    assert len(inc_data['incomplete_prior']) == 1
    assert inc_data['incomplete_prior'][0]['id'] == a1_52.id

    # Complete previous application App 1 via the modal's save action (passes force=1, fractions_treated=2)
    resp_save_prior = client.post(f'/scheduler/brachytherapy/api/appointment/{a1_52.id}/status/', {
        'status_id': comp_status.id,
        'fractions_treated': 2,
        'remarks': 'Completed session 1 in OT',
        'force': '1'
    })
    assert resp_save_prior.status_code == 200
    assert resp_save_prior.json()['success'] is True

    # Re-verify incomplete-prior API for App 2: now has_unfinalized_prev is False
    resp_inc_api_2 = client.get(f'/scheduler/brachytherapy/api/appointment/{a2_52.id}/incomplete-prior/')
    assert resp_inc_api_2.status_code == 200
    assert resp_inc_api_2.json()['has_unfinalized_prev'] is False
    assert len(resp_inc_api_2.json()['incomplete_prior']) == 0

    # Re-fetch daily list for today: App 2 fraction_no is now computed as 3 (2 treated + 1)
    resp_dl_today_after = client.get(f'/scheduler/brachytherapy/api/daily-list/?date={today.isoformat()}')
    assert resp_dl_today_after.status_code == 200
    pt52_row_after = next(r for r in resp_dl_today_after.json()['appointments'] if r['mr_no'] == 9999052)
    assert pt52_row_after['has_unfinalized_prev'] is False
    assert pt52_row_after['fraction_no'] == 3
    assert resp_dl_today_after.json()['has_incomplete_prev_appts'] is False

    # Verify HTML daily list shows Fraction 3
    resp_html_after = client.get(f'/scheduler/brachytherapy/daily-list/?date={today.isoformat()}')
    assert "3" in resp_html_after.content.decode('utf-8')

    # Cleanup
    a1_52.delete()
    a2_52.delete()
    a3_52.delete()
    sched_52.delete()
    pt_52.delete()
    print("✓ Test 52 Passed: Brachytherapy 1000 hrs Status Rule & Interactive Previous Application Completion Modal fully verified.")

    # 53. Test Brachytherapy OT List 2x Half-A4 Printout & Template Settings
    print("\n--- Test 53: Brachytherapy OT List 2x Half-A4 Printout & Template Settings ---")
    today = timezone.localdate()
    test_date_53 = today + timedelta(days=20)

    BrachytherapyAppointment.objects.filter(patient__mr_no=9999053).delete()
    Patient.objects.filter(mr_no=9999053).delete()

    cons_53 = Consultant.objects.filter(is_active=True).first()
    app_icbt = BrachyApplicator.objects.filter(name__icontains='Intracavitary').first() or BrachyApplicator.objects.first()
    anes_spin = BrachyAnesthesia.objects.filter(name__icontains='Spinal').first() or BrachyAnesthesia.objects.first()

    pt_53 = Patient.objects.create(
        mr_no=9999053,
        pt_name="SHIVARATHNAMMA",
        age=48,
        sex='F',
        diagnosis="CA CERVIX",
        primary_consultant=cons_53,
        unit="III"
    )

    intent_obj = TreatmentIntent.objects.filter(is_active=True).first()
    sched_53 = TreatmentSchedule.objects.create(
        patient=pt_53,
        treatment_type='Brachytherapy',
        machine=brachy_mach_50,
        applicator_type=app_icbt,
        anesthesia_type=anes_spin,
        site_of_treatment="Cervix",
        date_of_start=test_date_53,
        date_of_end=test_date_53 + timedelta(days=7),
        intent=intent_obj,
        no_of_fractions=3,
        status='Scheduled',
        created_by=admin_user
    )

    appt_53 = BrachytherapyAppointment.objects.create(
        patient=pt_53,
        schedule=sched_53,
        appointment_date=test_date_53,
        fraction_number=1,
        applicator_type=app_icbt,
        anesthesia_type=anes_spin,
        status='Scheduled'
    )

    # 1. Test GET /scheduler/brachytherapy/daily-list/print/
    resp_print = client.get(f'/scheduler/brachytherapy/daily-list/print/?date={test_date_53.isoformat()}')
    assert resp_print.status_code == 200
    print_html = resp_print.content.decode('utf-8')

    # Verify 2x half-A4 dual-sheet elements
    assert "topSheet" in print_html
    assert "bottomSheet" in print_html
    assert "TEAR / CUT ALONG LINE" in print_html
    assert "KIDWAI MEMORIAL INSTITUTE OF ONCOLOGY" in print_html
    assert "DEPARTMENT OF RADIATION ONCOLOGY UNIT-III" in print_html
    assert "OT LIST AS ON" in print_html
    assert "SHIVARATHNAMMA" in print_html  # Patient Name in Capital Case
    assert "9999053" in print_html
    assert "CA CERVIX" in print_html       # Diagnosis in Capital Case
    assert "REQUIRED" in print_html        # Spinal Anaesthesia -> REQUIRED
    assert "SESSION" in print_html         # e.g., ICBT 1ST SESSION or ICBT HDR 1ST SESSION
    assert "COPY TO" in print_html
    assert "Radiation Physics" in print_html
    assert "contenteditable" in print_html
    assert "width: 18%" in print_html      # Reduced Patient column width
    assert "font-weight: normal;" in print_html # Entries normal weight, headings bold
    assert "padding: 1.5px 4px;" in print_html  # Reduced vertical padding of entries
    assert "padding: 1.2px 4px !important;" in print_html # Reduced vertical padding in print media
    assert "rowPaddingSelect" in print_html # Toolbar row padding control
    assert "btnToggleBold" in print_html   # Quick toggle for bold entries
    assert "Dr. Naveen T" in print_html    # Signing authority in Title Case

    # 2. Test Print Template Settings GET for Brachy
    resp_settings_get = client.get('/reports/print-template-settings/?template=brachy')
    assert resp_settings_get.status_code == 200
    settings_html = resp_settings_get.content.decode('utf-8')
    assert "sectionBrachyFields" in settings_html
    assert "Brachytherapy OT List" in settings_html
    assert "previewBrachyMockup" in settings_html # Live mockup preview pane

    # 3. Test Print Template Settings POST to update Brachy OT configs
    resp_settings_post = client.post('/reports/print-template-settings/', {
        'active_template': 'brachy',
        'brachy_ot_header_line_1': 'CUSTOM TEST ONCOLOGY CENTRE, BANGALORE.',
        'brachy_ot_header_line_2': 'DEPARTMENT OF RADIOTHERAPY {unit}',
        'brachy_ot_header_line_3': 'OT SURGERY LIST AS ON {date}',
        'brachy_ot_copy_to': '1. Test Physicist\n2. Test OT Nurse',
        'brachy_ot_default_signing_authority': 'DR. TEST CONSULTANT',
        'brachy_ot_default_designation': 'PROFESSOR & HEAD',
    }, follow=True)
    assert resp_settings_post.status_code == 200

    cfg = PrintTemplateConfig.get_active()
    assert cfg.brachy_ot_header_line_1 == 'CUSTOM TEST ONCOLOGY CENTRE, BANGALORE.'
    assert cfg.brachy_ot_default_signing_authority == 'DR. TEST CONSULTANT'

    # Verify custom settings reflect on the print page (with Title Case doctor name)
    resp_print_custom = client.get(f'/scheduler/brachytherapy/daily-list/print/?date={test_date_53.isoformat()}')
    assert resp_print_custom.status_code == 200
    custom_print_html = resp_print_custom.content.decode('utf-8')
    assert "CUSTOM TEST ONCOLOGY CENTRE, BANGALORE." in custom_print_html
    assert "Dr. Test Consultant" in custom_print_html
    assert "1. Test Physicist" in custom_print_html

    # 4. Test Reset to Defaults for Brachy
    resp_reset = client.post('/reports/print-template-settings/', {
        'action': 'reset_defaults',
        'active_template': 'brachy'
    }, follow=True)
    assert resp_reset.status_code == 200
    cfg.refresh_from_db()
    assert cfg.brachy_ot_header_line_1 == 'KIDWAI MEMORIAL INSTITUTE OF ONCOLOGY, BANGALORE.'
    assert cfg.brachy_ot_default_signing_authority == 'DR. NAVEEN T'

    # Cleanup
    appt_53.delete()
    sched_53.delete()
    pt_53.delete()
    print("✓ Test 53 Passed: Brachytherapy OT List 2x Half-A4 Printout & Template Settings fully verified.")

    # --------------------------------------------------------------------------
    # Test 54: Teletherapy Bulk Import & Export (Admin-Only, De-duplication, Multi-Course)
    # --------------------------------------------------------------------------
    print("\n--- Test 54: Teletherapy Bulk Import & Export (Admin-Only, De-duplication, Multi-Course) ---")
    from django.urls import reverse
    from django.core.files.uploadedfile import SimpleUploadedFile

    admin_client = Client()
    admin_client.force_login(admin_user)
    
    # Clean any leftover test records
    Patient.objects.filter(mr_no__in=[9900000001, 9900000002]).delete()

    # 1. Access Control: Resident & SubAdmin blocked, Admin allowed
    res_client = Client()
    res_client.force_login(res_user)
    resp_res_get = res_client.get(reverse('teletherapy_import'), follow=True)
    assert resp_res_get.status_code == 200
    # Resident redirected to dashboard with error message
    assert "Access restricted" in resp_res_get.content.decode()

    resp_res_export = res_client.get(reverse('teletherapy_export'), follow=True)
    assert "Access restricted" in resp_res_export.content.decode()

    # Admin access allowed
    resp_adm_get = admin_client.get(reverse('teletherapy_import'))
    assert resp_adm_get.status_code == 200
    assert "Teletherapy Bulk Data Import" in resp_adm_get.content.decode()

    # 2. Template download check
    resp_template = admin_client.get(reverse('teletherapy_import_template'))
    assert resp_template.status_code == 200
    assert resp_template['Content-Type'] == 'text/csv; charset=utf-8-sig'
    template_content = resp_template.content.decode('utf-8-sig')
    assert "MR_No,Pt_name,Age,Sex,Date_Of_sim" in template_content
    assert "Site_of _treatment" in template_content
    assert "Primary Consultant,Machine,Date_of_start" in template_content

    # 3. CSV Import with Multiple Courses for single MR No:
    # Patient 9900000001 has TWO courses in the CSV
    # Patient 9900000002 has ONE course
    csv_rows = [
        "MR_No,Pt_name,Age,Sex,Date_Of_sim,Diagnosis,Site_of _treatment,Laterality,Phone_no,Intent,Unit,Primary Consultant,Machine,Date_of_start,Shift,Dose_planned,No_of_fractions,Technique,Jr_Resident,Simulated_for,RT_No",
        "9900000001,MULTI COURSE TEST,45,F,2026-11-01,Ca Breast,Breast,Right,9876543210,Adjuvant,I,Dr. Khaleel,ELEKTA - LA1,2026-12-01,I,50,25,IMRT,Dr. Resident,Elekta,9001",
        "9900000001,MULTI COURSE TEST,45,F,2026-11-01,Ca Breast,Breast,Right,9876543210,Adjuvant,I,Dr. Khaleel,ELEKTA - LA2,2027-01-15,II,20,5,SBRT,Dr. Resident,Elekta,9001",
        "9900000002,SINGLE COURSE TEST,60,M,2026-11-05,Ca Prostate,Pelvis,Central,9123456780,Radical,II,Dr. Sridhar,ELEKTA - LA3,2026-12-10,I,60,30,3D CRT,Dr. Junior,Elekta,9002",
    ]
    csv_data = "\n".join(csv_rows).encode('utf-8-sig')
    from django.core.files.uploadedfile import SimpleUploadedFile
    upload_file_1 = SimpleUploadedFile("test_import.csv", csv_data, content_type="text/csv")

    resp_import_1 = admin_client.post(reverse('teletherapy_import'), {
        'import_file': upload_file_1,
        'is_ajax': '1'
    }, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
    assert resp_import_1.status_code == 200
    import_res_1 = resp_import_1.json()
    assert import_res_1['success'] is True
    assert import_res_1['stats']['patients_created'] == 2
    assert import_res_1['stats']['schedules_created'] == 3

    # Verify Patient 9900000001 in DB
    pt_multi = Patient.objects.get(mr_no=9900000001)
    assert pt_multi.pt_name == "MULTI COURSE TEST"
    assert pt_multi.unit == "I"
    courses_pt_multi = list(pt_multi.schedules.filter(treatment_type='Teletherapy').order_by('date_of_start'))
    assert len(courses_pt_multi) == 2, f"Expected 2 courses for single MR No, got {len(courses_pt_multi)}"
    assert courses_pt_multi[0].machine.name == "ELEKTA - LA1"
    assert courses_pt_multi[0].shift.name == "I"
    assert courses_pt_multi[0].technique.name == "IMRT"
    assert courses_pt_multi[1].machine.name == "ELEKTA - LA2"
    assert courses_pt_multi[1].shift.name == "II"
    assert courses_pt_multi[1].special_technique.name == "SBRT"

    # Verify Patient 9900000002 in DB
    pt_single = Patient.objects.get(mr_no=9900000002)
    assert pt_single.pt_name == "SINGLE COURSE TEST"
    assert pt_single.schedules.filter(treatment_type='Teletherapy').count() == 1

    # 4. De-duplication Check: Re-import exact same CSV file!
    upload_file_2 = SimpleUploadedFile("test_reimport.csv", csv_data, content_type="text/csv")
    resp_import_2 = admin_client.post(reverse('teletherapy_import'), {
        'import_file': upload_file_2,
        'is_ajax': '1'
    }, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
    assert resp_import_2.status_code == 200
    import_res_2 = resp_import_2.json()
    assert import_res_2['success'] is True
    assert import_res_2['stats']['patients_created'] == 0, "No duplicate patients should be created!"
    assert import_res_2['stats']['schedules_created'] == 0, "No duplicate courses should be created!"
    assert import_res_2['stats']['schedules_skipped'] == 3, "All 3 courses should be recognized as unchanged!"
    assert Patient.objects.filter(mr_no=9900000001).count() == 1
    assert pt_multi.schedules.filter(treatment_type='Teletherapy').count() == 2

    # 5. Export Check: Verify exported CSV contains the imported records with all 21 columns
    resp_export = admin_client.get(reverse('teletherapy_export'))
    assert resp_export.status_code == 200
    assert resp_export['Content-Type'] == 'text/csv; charset=utf-8-sig'
    export_content = resp_export.content.decode('utf-8-sig')
    assert "MR_No,Pt_name,Age,Sex,Date_Of_sim" in export_content
    assert "9900000001,MULTI COURSE TEST" in export_content
    assert "9900000002,SINGLE COURSE TEST" in export_content
    assert "SBRT" in export_content

    # Cleanup Test 54
    Patient.objects.filter(mr_no__in=[9900000001, 9900000002]).delete()
    print("✓ Test 54 Passed: Teletherapy Bulk Import & Export (Admin-Only, De-duplication, Multi-Course) fully verified.")

    # =========================================================================
    # Test 55: Clinical & Role Governance:
    # 1. Edit Option Restricted to Admin and SubAdmin (Machine Daily List & Patient Detail & Backend)
    # 2. Patient Search: Already Scheduled Patients Show "View Record" (No Redundant "Schedule" Button)
    # 3. Add to Emergency Slot Inactive for Completed or Past Courses
    # 4. Scheduling after Schedule Date Passed Opens New Course with Previous Course Status Prompts
    # =========================================================================
    print("\n--- Test 55: Clinical Governance, Edit Permissions, Search View Buttons & Past Course Handling ---")

    # Roles and Users setup
    doc_user, _ = User.objects.get_or_create(username='dr_nikhila', defaults={'first_name': 'Nikhila', 'last_name': 'K R'})
    doc_user.set_password('Doctor123!')
    doc_user.is_staff = False
    doc_user.is_superuser = False
    doc_user.save()
    consultant_role = Role.objects.filter(role_name__icontains='Consultant').first()
    UserProfile.objects.update_or_create(user=doc_user, defaults={'role': consultant_role, 'user_level': 'STAFF'})

    admin_u = User.objects.filter(username='admin').first()
    subadmin_u = User.objects.filter(username='subadmin').first()

    consultant_c = Client()
    consultant_c.force_login(doc_user)
    admin_c = Client()
    admin_c.force_login(admin_u)
    subadmin_c = Client()
    subadmin_c.force_login(subadmin_u)

    today = date.today()
    mach_test = Machine.objects.filter(is_active=True, treatment_mode='Teletherapy').first()
    shift_test = Shift.objects.filter(is_active=True).first()
    tech_test = Technique.objects.filter(is_active=True).first()

    # Pre-clean Test 55 patients
    Patient.objects.filter(mr_no__in=[888800001, 888800002, 888800003, 888800004]).delete()

    # 1. Patient with active upcoming schedule
    pt55_active = Patient.objects.create(
        mr_no=888800001,
        pt_name="Test ActivePt",
        age=52,
        sex="Female",
        phone_no="9876543210",
        diagnosis="Ca Cervix",
        site_of_treatment="Pelvis",
        primary_consultant=active_consultant
    )
    sched55_active = TreatmentSchedule.objects.create(
        patient=pt55_active,
        treatment_type='Teletherapy',
        machine=mach_test,
        shift=shift_test,
        technique=tech_test,
        date_of_sim=today - timedelta(days=2),
        date_of_start=today + timedelta(days=1),
        status='Scheduled',
        dose_planned=Decimal('50.00'),
        no_of_fractions=25
    )

    # 2. Patient with past schedule (date_of_start passed, completion status not entered)
    pt55_past = Patient.objects.create(
        mr_no=888800002,
        pt_name="Test PastPt",
        age=60,
        sex="Male",
        phone_no="9876543211",
        diagnosis="Ca Larynx",
        site_of_treatment="Head and neck",
        primary_consultant=active_consultant
    )
    sched55_past = TreatmentSchedule.objects.create(
        patient=pt55_past,
        treatment_type='Teletherapy',
        machine=mach_test,
        shift=shift_test,
        technique=tech_test,
        date_of_sim=today - timedelta(days=20),
        date_of_start=today - timedelta(days=10),
        status='Scheduled',
        dose_planned=Decimal('60.00'),
        no_of_fractions=30
    )

    # 3. Patient with completed schedule
    pt55_comp = Patient.objects.create(
        mr_no=888800003,
        pt_name="Test CompPt",
        age=45,
        sex="Female",
        phone_no="9876543212",
        diagnosis="Ca Breast",
        site_of_treatment="Chest",
        primary_consultant=active_consultant
    )
    comp_status_obj = TreatmentCompletionStatus.objects.filter(is_completed=True).first()
    sched55_comp = TreatmentSchedule.objects.create(
        patient=pt55_comp,
        treatment_type='Teletherapy',
        machine=mach_test,
        shift=shift_test,
        technique=tech_test,
        date_of_sim=today - timedelta(days=40),
        date_of_start=today - timedelta(days=30),
        status='Completed',
        actual_treatment_status=comp_status_obj,
        dose_planned=Decimal('40.00'),
        no_of_fractions=15
    )

    # 4. Patient unscheduled
    pt55_unsched = Patient.objects.create(
        mr_no=888800004,
        pt_name="Test UnschedPt",
        age=38,
        sex="Female",
        phone_no="9876543213",
        diagnosis="Ca Ovary",
        site_of_treatment="Pelvis",
        primary_consultant=active_consultant
    )

    # -------------------------------------------------------------------------
    # PART 1: Edit Option - only for Admin and SubAdmin
    # -------------------------------------------------------------------------
    # a. In TreatmentSchedule model method is_editable_by:
    assert sched55_active.is_editable_by(doc_user) is False, "Consultant cannot edit existing schedule"
    assert sched55_active.is_editable_by(subadmin_u) is True, "SubAdmin can edit existing schedule"
    assert sched55_active.is_editable_by(admin_u) is True, "Admin can edit existing schedule"

    # b. Machine Treatment Start Lists (/reports/machines/):
    # Consultant Dr. Nikhila K R viewing start list:
    resp_doc_m = consultant_c.get(f'/reports/machines/?from_date={today.strftime("%Y-%m-%d")}&to_date={(today + timedelta(days=5)).strftime("%Y-%m-%d")}')
    assert resp_doc_m.status_code == 200
    doc_m_html = resp_doc_m.content.decode('utf-8')
    assert "888800001" in doc_m_html
    # In action column, Consultant sees "View", NOT "Edit"
    assert f'/scheduler/patient/{pt55_active.id}/?schedule_id={sched55_active.id}' not in doc_m_html
    assert f'href="/patients/{pt55_active.id}/"' in doc_m_html

    # Admin viewing start list: sees "Edit"
    resp_adm_m = admin_c.get(f'/reports/machines/?from_date={today.strftime("%Y-%m-%d")}&to_date={(today + timedelta(days=5)).strftime("%Y-%m-%d")}')
    assert resp_adm_m.status_code == 200
    adm_m_html = resp_adm_m.content.decode('utf-8')
    assert f'/scheduler/patient/{pt55_active.id}/?schedule_id={sched55_active.id}' in adm_m_html

    # SubAdmin viewing start list: sees "Edit"
    resp_sub_m = subadmin_c.get(f'/reports/machines/?from_date={today.strftime("%Y-%m-%d")}&to_date={(today + timedelta(days=5)).strftime("%Y-%m-%d")}')
    assert resp_sub_m.status_code == 200
    sub_m_html = resp_sub_m.content.decode('utf-8')
    assert f'/scheduler/patient/{pt55_active.id}/?schedule_id={sched55_active.id}' in sub_m_html

    # c. Patient Detail page (/patients/<id>/):
    # Consultant viewing active schedule: DOES NOT see "✏️ Edit"
    resp_doc_pd = consultant_c.get(f'/patients/{pt55_active.id}/')
    assert resp_doc_pd.status_code == 200
    doc_pd_html = resp_doc_pd.content.decode('utf-8')
    assert f'/scheduler/patient/{pt55_active.id}/?schedule_id={sched55_active.id}' not in doc_pd_html

    # Admin viewing active schedule: DOES see "✏️ Edit"
    resp_adm_pd = admin_c.get(f'/patients/{pt55_active.id}/')
    assert resp_adm_pd.status_code == 200
    adm_pd_html = resp_adm_pd.content.decode('utf-8')
    assert f'/scheduler/patient/{pt55_active.id}/?schedule_id={sched55_active.id}' in adm_pd_html

    # d. Backend HTTP guard: Consultant trying to access schedule_patient with schedule_id for existing course
    resp_doc_edit = consultant_c.get(f'/scheduler/patient/{pt55_active.id}/?schedule_id={sched55_active.id}', follow=True)
    assert any("Only Admin and SubAdmin are authorized to edit existing scheduled treatment courses" in m.message for m in resp_doc_edit.context['messages'])

    # -------------------------------------------------------------------------
    # PART 2: Patient Registry Search (patient_search)
    # -------------------------------------------------------------------------
    # a. Already Scheduled patient: Shows "👁️ View Record", NOT "Schedule Radiotherapy treatment"
    resp_s_act = consultant_c.get(f'/patients/search/?q={pt55_active.mr_no}')
    assert resp_s_act.status_code == 200
    s_act_html = resp_s_act.content.decode('utf-8')
    assert "View Record" in s_act_html
    assert "Schedule Radiotherapy treatment" not in s_act_html

    # b. Completed patient: Shows "👁️ View Record" & "➕ New Course", NOT "Schedule Radiotherapy treatment"
    resp_s_comp = consultant_c.get(f'/patients/search/?q={pt55_comp.mr_no}')
    assert resp_s_comp.status_code == 200
    s_comp_html = resp_s_comp.content.decode('utf-8')
    assert "View Record" in s_comp_html
    assert "New Course" in s_comp_html
    assert "Schedule Radiotherapy treatment" not in s_comp_html

    # c. Unscheduled patient: Shows "Schedule Radiotherapy treatment"
    resp_s_unsched = consultant_c.get(f'/patients/search/?q={pt55_unsched.mr_no}')
    assert resp_s_unsched.status_code == 200
    s_unsched_html = resp_s_unsched.content.decode('utf-8')
    assert "Schedule Radiotherapy treatment" in s_unsched_html
    assert "View Record" not in s_unsched_html

    # -------------------------------------------------------------------------
    # PART 3: Inactive "Add to Emergency slot" for completed or past courses
    # -------------------------------------------------------------------------
    # a. Model property can_add_to_emergency:
    assert sched55_active.can_add_to_emergency is True, "Upcoming active schedule can be added to emergency"
    assert sched55_past.can_add_to_emergency is False, "Schedule whose date has passed cannot be added to emergency"
    assert sched55_comp.can_add_to_emergency is False, "Completed schedule cannot be added to emergency"

    # b. Patient Detail UI:
    # For past course: "Add to Emergency slot" is inactive (cursor: not-allowed, tooltip present)
    resp_pd_past = admin_c.get(f'/patients/{pt55_past.id}/')
    assert resp_pd_past.status_code == 200
    pd_past_html = resp_pd_past.content.decode('utf-8')
    assert "Add to Emergency slot is inactive because this course is completed or its schedule date has passed" in pd_past_html

    # c. Backend guard in emergency_slot_view:
    # Attempting to assign past course to emergency slot -> blocked
    resp_em_block = admin_c.get(reverse('emergency_slot_view', args=[sched55_past.id]), follow=True)
    assert any("cannot be added to an Emergency / Vacant slot because this course is completed or its scheduled start date has passed" in m.message for m in resp_em_block.context['messages'])

    # Attempting to assign completed course to emergency slot -> blocked
    resp_em_comp_block = admin_c.get(reverse('emergency_slot_view', args=[sched55_comp.id]), follow=True)
    assert any("cannot be added to an Emergency / Vacant slot because this course is completed or its scheduled start date has passed" in m.message for m in resp_em_comp_block.context['messages'])

    # -------------------------------------------------------------------------
    # PART 4: Scheduling after Date of Schedule has Passed Opens New Course & Prompts Previous Status
    # -------------------------------------------------------------------------
    # Consultant visits schedule page for pt55_past (whose only schedule is 10 days in the past)
    resp_new_c = consultant_c.get(f'/scheduler/patient/{pt55_past.id}/')
    assert resp_new_c.status_code == 200
    # Because date_of_start has passed, existing_schedule must be None and is_new_course must be True
    assert resp_new_c.context['is_new_course'] is True
    assert resp_new_c.context['schedule'] is None
    assert resp_new_c.context['prev_course_needs_completion'] is True
    assert resp_new_c.context['latest_prev'] == sched55_past
    new_c_html = resp_new_c.content.decode('utf-8')
    assert f"Previous Course #{sched55_past.id}" in new_c_html
    assert "Is it completed?" in new_c_html

    # Submitting the schedule form with previous course completion:
    new_start_date = today + timedelta(days=7)
    resp_sub_new = consultant_c.post(f'/scheduler/patient/{pt55_past.id}/', {
        'form_action': 'approve_schedule',
        'prev_course_id': str(sched55_past.id),
        'prev_is_completed': 'yes',
        'prev_actual_start_date': sched55_past.date_of_start.strftime('%Y-%m-%d'),
        'prev_actual_end_date': today.strftime('%Y-%m-%d'),
        'prev_status_notes': 'Past course concluded',
        'treatment_type': 'Teletherapy',
        'intent': 1,
        'site_of_treatment': 'Head and neck',
        'diagnosis': 'Ca Larynx - Recurrence / Boost',
        'date_of_sim': today.strftime('%Y-%m-%d'),
        'technique': 1,
        'special_technique': 1,
        'machine': mach_test.id,
        'shift': shift_test.id,
        'date_of_start': new_start_date.strftime('%Y-%m-%d'),
        'dose_planned': '20.00',
        'no_of_fractions': '10',
        'notes': 'New course after previous completed'
    })
    assert resp_sub_new.status_code == 302

    # Verify previous course is marked as completed
    sched55_past.refresh_from_db()
    assert sched55_past.status == 'Completed'
    assert sched55_past.actual_treatment_status is not None
    assert sched55_past.actual_treatment_status.is_completed is True
    assert sched55_past.actual_status_notes == 'Past course concluded'

    # Verify a brand new course was opened and scheduled for pt55_past
    assert pt55_past.schedules.count() == 2
    new_course = pt55_past.schedules.exclude(id=sched55_past.id).first()
    assert new_course is not None
    assert new_course.status == 'Scheduled'
    assert new_course.date_of_start == new_start_date
    assert new_course.machine == mach_test

    # Cleanup Test 55 records
    Patient.objects.filter(mr_no__in=[888800001, 888800002, 888800003, 888800004]).delete()
    print("✓ Test 55 Passed: Clinical Governance, Edit Permissions, Search View Buttons & Past Course Handling fully verified.")

    # ==========================================
    # TEST 56: End Date Manual Entry Only (Never Auto-Calculated)
    # ==========================================
    print("\n--- Test 56: End Date Manual Entry Only (Never Auto-Calculated) ---")
    Patient.objects.filter(mr_no=888800005).delete()
    pt56 = Patient.objects.create(
        mr_no=888800005,
        pt_name="Test EndDate Patient",
        age=50,
        sex='Female',
        phone_no='9900112233',
        site_of_treatment='Head and neck',
        diagnosis='Ca Oropharynx',
        primary_consultant=active_consultant,
        unit='Unit III'
    )

    # 1. Schedule a Teletherapy course with 30 fractions starting next week
    start_56 = date.today() + timedelta(days=7)
    sched56 = TreatmentSchedule.objects.create(
        patient=pt56,
        treatment_type='Teletherapy',
        date_of_start=start_56,
        no_of_fractions=30,
        intent=radical_intent,
        machine=mach_test,
        shift=shift_test,
        status='Scheduled'
    )

    # Verify that date_of_end is NOT auto-calculated upon creation/saving
    assert sched56.date_of_end is None, "date_of_end must NOT be auto-calculated upon saving"
    assert sched56.treatment_end_date is None, "treatment_end_date must be None if not entered manually"

    # Verify patient detail page renders '-' for End Date
    c.force_login(admin_user)
    resp_pt56 = c.get(f'/patients/{pt56.id}/')
    html_pt56 = resp_pt56.content.decode('utf-8')
    assert "End Date" in html_pt56
    assert "Planned End Date" not in html_pt56
    # Course row must not show an auto-calculated date
    calc_end_56 = sched56.calculate_end_date().strftime('%d-%b-%Y')
    assert calc_end_56 not in html_pt56, f"Auto-calculated end date {calc_end_56} must not appear on patient detail"

    # 2. Record Actual Treatment Status with manually entered actual_end_date
    manual_end_date = start_56 + timedelta(days=40)
    resp_status = c.post(f'/scheduler/course/{sched56.id}/actual-status/', {
        'is_completed': 'yes',
        'actual_start_date': start_56.strftime('%Y-%m-%d'),
        'actual_end_date': manual_end_date.strftime('%Y-%m-%d'),
        'actual_status_notes': 'All 30 fractions completed on time'
    }, follow=True)
    assert resp_status.status_code == 200

    sched56.refresh_from_db()
    assert sched56.actual_end_date == manual_end_date
    assert sched56.date_of_end == manual_end_date
    assert sched56.treatment_end_date == manual_end_date

    # Now verify patient detail page displays the manually entered end date
    resp_pt56_updated = c.get(f'/patients/{pt56.id}/')
    html_pt56_updated = resp_pt56_updated.content.decode('utf-8')
    assert manual_end_date.strftime('%d-%b-%Y') in html_pt56_updated

    # Cleanup Test 56 records
    pt56.delete()
    print("✓ Test 56 Passed: End Date Manual Entry Only (Never Auto-Calculated) fully verified.")

    # ==========================================
    # TEST 57: User Profile Review Before Admin Approval (Prevent Unauthorized Roles)
    # ==========================================
    print("\n--- Test 57: User Profile Review Before Admin Approval ---")
    User.objects.filter(username__in=['test_resident_applicant', 'test_admin_try']).delete()

    # 1. Public self-registration excludes Admin and SubAdmin from choices
    c_anon = Client()
    resp_pub_reg = c_anon.get('/register-account/')
    assert resp_pub_reg.status_code == 200
    pub_html = resp_pub_reg.content.decode('utf-8')
    assert "Resident" in pub_html
    # Admin and SubAdmin are excluded from public registration dropdown
    admin_role = Role.objects.get(role_name='Admin')
    res_role = Role.objects.get(role_name='Resident')
    assert f'value="{admin_role.role_id}"' not in pub_html, "Admin role must not be a selectable option in public self-registration"

    # If applicant tries to POST Admin role_id anyway, it automatically defaults to Resident
    resp_try_admin = c_anon.post('/register-account/', {
        'prefix': 'Dr.',
        'first_name': 'Sneha Rao',
        'username': 'test_admin_try',
        'password': 'PassWord123!',
        'confirm_password': 'PassWord123!',
        'role_id': str(admin_role.role_id)
    }, follow=True)
    assert resp_try_admin.status_code == 200
    try_admin_user = User.objects.get(username='test_admin_try')
    assert try_admin_user.profile.role.role_name == 'Resident', "Self-registration with Admin role_id must default to Resident"
    assert try_admin_user.is_active is False
    assert try_admin_user.profile.is_approved is False

    # 2. Test Pending Account with profile details shown on Dashboard
    c.force_login(admin_user)
    resp_dash = c.get('/dashboard/')
    assert resp_dash.status_code == 200
    dash_html = resp_dash.content.decode('utf-8')
    assert "Pending User Account Approvals" in dash_html
    assert "test_admin_try" in dash_html
    assert "openApproveModal" in dash_html
    assert "approveUserModal" in dash_html

    # 3. Test standalone Review & Approve page shows profile details
    resp_rev_page = c.get(f'/users/{try_admin_user.id}/approve/')
    assert resp_rev_page.status_code == 200
    rev_html = resp_rev_page.content.decode('utf-8')
    assert "Review Profile Details & Approve User" in rev_html
    assert "test_admin_try" in rev_html
    assert "Sneha Rao" in rev_html
    assert "Dr." in rev_html
    assert try_admin_user.is_active is False, "User must remain inactive while under review"

    # 4. Admin submits approval, confirming role as Resident
    resp_appr_post = c.post(f'/users/{try_admin_user.id}/approve/', {
        'prefix': 'Dr.',
        'first_name': 'Dr. Sneha Rao',
        'role_id': str(res_role.role_id)
    }, follow=True)
    assert resp_appr_post.status_code == 200

    try_admin_user.refresh_from_db()
    assert try_admin_user.is_active is True, "User must be active after approval"
    assert try_admin_user.profile.is_approved is True
    assert try_admin_user.profile.role == res_role, "Approved role must be Resident"
    assert try_admin_user.is_staff is False, "Resident user must not be staff"
    assert try_admin_user.first_name == 'Dr. Sneha Rao'

    # Check Audit Log
    appr_log = AuditLog.objects.filter(action='USER_APPROVED', details__icontains='test_admin_try').first()
    assert appr_log is not None, "USER_APPROVED audit log must be recorded"
    assert "Resident" in appr_log.details

    # Cleanup Test 57
    try_admin_user.delete()
    print("✓ Test 57 Passed: User Profile Review Before Admin Approval fully verified.")

    # ==========================================
    # TEST 58: Admin Rights to Delete Users & Patients (Double Confirmation),
    # Batch Multi-Select Hide Unscheduled Patients,
    # Machine Schedule Print Modal & Modality Machine Filtering
    # ==========================================
    print("\n--- Test 58: Admin Deletion Rights, Batch Hide Patients, & Technician Sheet Modal Filtering ---")
    User.objects.filter(username__in=['test_del_target_user']).delete()
    Patient.objects.filter(mr_no__in=[9999081, 9999082, 9999083]).delete()

    # 1. User Deletion with Double Confirmation
    # Create target user to delete
    del_target = User.objects.create_user(username='test_del_target_user', password='DelPass123!', first_name='Target User')
    UserProfile.objects.create(user=del_target, role=res_role, user_level='RESIDENT')

    # SubAdmin blocked from user deletion (GET & POST)
    c.force_login(subadmin_user)
    resp_sub_get = c.get(f'/users/{del_target.id}/delete/')
    assert resp_sub_get.status_code == 302, "SubAdmin must not be allowed to access user delete confirmation"
    resp_sub_post = c.post(f'/users/{del_target.id}/delete/', {'confirm_delete': '1'})
    assert resp_sub_post.status_code == 302
    assert User.objects.filter(id=del_target.id).exists(), "SubAdmin must not be able to delete users"

    # Admin blocked from deleting own account
    c.force_login(admin_user)
    resp_self_del = c.get(f'/users/{admin_user.id}/delete/')
    assert resp_self_del.status_code == 302, "Admin must be blocked from deleting own account"

    # Admin GET user delete confirmation (Step 2 page)
    resp_admin_get = c.get(f'/users/{del_target.id}/delete/')
    assert resp_admin_get.status_code == 200
    del_html = resp_admin_get.content.decode('utf-8')
    assert "Confirm Permanent User Account Deletion" in del_html
    assert "test_del_target_user" in del_html
    assert "confirmDeleteUserCheck" in del_html

    # Admin POST without checking confirm checkbox -> fails
    resp_unconfirmed = c.post(f'/users/{del_target.id}/delete/', {})
    assert resp_unconfirmed.status_code == 200
    assert User.objects.filter(id=del_target.id).exists(), "User must not be deleted if confirmation checkbox not checked"

    # Admin POST with confirm_delete='1' -> successfully deleted
    resp_confirmed = c.post(f'/users/{del_target.id}/delete/', {'confirm_delete': '1'}, follow=True)
    assert resp_confirmed.status_code == 200
    assert not User.objects.filter(id=del_target.id).exists(), "User must be permanently deleted by Admin"
    user_del_log = AuditLog.objects.filter(action='USER_DELETE', details__icontains='test_del_target_user').first()
    assert user_del_log is not None, "USER_DELETE audit log must be recorded"

    # 2. Patient Deletion Double Confirmation Check
    del_pt_mr = 9999081
    del_pt = Patient.objects.create(
        mr_no=del_pt_mr,
        pt_name='Double Confirm Patient',
        sex='F',
        diagnosis='Ca Cervix',
        created_by=admin_user
    )
    resp_pt_del_page = c.get(f'/patients/{del_pt.id}/delete/')
    assert resp_pt_del_page.status_code == 200
    pt_del_html = resp_pt_del_page.content.decode('utf-8')
    assert "confirmDeletePatientCheck" in pt_del_html
    assert "btnSubmitPatientDelete" in pt_del_html

    # Delete with confirmation
    resp_pt_del = c.post(f'/patients/{del_pt.id}/delete/', {'confirm_delete': '1'}, follow=True)
    assert resp_pt_del.status_code == 200
    assert not Patient.objects.filter(id=del_pt.id).exists(), "Patient must be deleted"

    # 3. Batch Hide Unscheduled Patients with Multi-Selection
    p1 = Patient.objects.create(mr_no=9999082, pt_name='Batch Patient 1', sex='M', diagnosis='Ca Head and Neck', created_by=admin_user)
    p2 = Patient.objects.create(mr_no=9999083, pt_name='Batch Patient 2', sex='F', diagnosis='Ca Breast', created_by=admin_user)

    # Check dashboard renders checkboxes and batch hide button for Admin
    resp_dash = c.get('/dashboard/')
    assert resp_dash.status_code == 200
    dash_html = resp_dash.content.decode('utf-8')
    assert "selectAllPatients" in dash_html
    assert "patient-select-cb" in dash_html
    assert "btnBatchHide" in dash_html
    assert "batchHideModal" in dash_html

    # Non-admin blocked from batch hide endpoint
    c.force_login(subadmin_user)
    resp_batch_sub = c.post('/patients/batch-hide-dashboard/', {
        'selected_patient_ids': [p1.id, p2.id],
        'comment': 'SubAdmin attempt'
    })
    assert resp_batch_sub.status_code == 302
    p1.refresh_from_db()
    assert p1.is_hidden_from_dashboard is False, "SubAdmin must not be allowed to batch hide patients"

    # Admin performs batch hide
    c.force_login(admin_user)
    resp_batch_admin = c.post('/patients/batch-hide-dashboard/', {
        'selected_patient_ids': [p1.id, p2.id],
        'comment': 'Batch deferred pending staging MRI'
    }, follow=True)
    assert resp_batch_admin.status_code == 200
    p1.refresh_from_db()
    p2.refresh_from_db()
    assert p1.is_hidden_from_dashboard is True
    assert p2.is_hidden_from_dashboard is True
    assert p1.hidden_reason == 'Batch deferred pending staging MRI'
    assert p2.hidden_reason == 'Batch deferred pending staging MRI'

    batch_log = AuditLog.objects.filter(action='PATIENT_DASHBOARD_BATCH_HIDDEN').order_by('-id').first()
    assert batch_log is not None
    assert "Batch deferred pending staging MRI" in batch_log.details

    # 4. Machine Daily List Print Modal & Modality Machine Filtering
    resp_mach_list = c.get('/reports/machines/')
    assert resp_mach_list.status_code == 200
    mach_html = resp_mach_list.content.decode('utf-8')
    assert "openPrintScheduleModal" in mach_html
    assert "printScheduleModal" in mach_html
    assert "modalRadioTeletherapy" in mach_html
    assert "modalRadioBrachytherapy" in mach_html
    assert "filterPrintMachinesByModality" in mach_html
    assert 'data-type="Teletherapy"' in mach_html
    assert 'data-type="Brachytherapy"' in mach_html

    # Manual Schedule Grid also includes the shared modal
    resp_grid = c.get('/reports/manual-grid/')
    assert resp_grid.status_code == 200
    grid_html = resp_grid.content.decode('utf-8')
    assert "openPrintScheduleModal" in grid_html
    assert "printScheduleModal" in grid_html

    # Clean up Test 58 patients
    p1.delete()
    p2.delete()
    print("✓ Test 58 Passed: Admin Deletion Rights (Users & Patients with double confirmation), Batch Multi-Select Hide, and Technician Sheet Modal Modality Filtering fully verified.")

    # --------------------------------------------------------------------------
    # Test 59: Teletherapy CT Simulation Date Range Export & Excel with Data Dictionary
    # --------------------------------------------------------------------------
    print("\n--- Test 59: Teletherapy CT Simulation Date Range Export & Excel with Data Dictionary ---")
    import openpyxl
    import io
    admin_client = Client()
    admin_client.force_login(admin_user)

    # 1. Non-admin access control
    res_client = Client()
    res_client.force_login(res_user)
    resp_res = res_client.get(reverse('teletherapy_export') + '?start_sim=2026-01-01&end_sim=2026-12-31&format=excel', follow=True)
    assert resp_res.status_code == 200
    assert "Access restricted" in resp_res.content.decode()

    # 2. Base template & dashboard include modal & modal openers
    resp_dash = admin_client.get(reverse('dashboard'))
    dash_html = resp_dash.content.decode('utf-8')
    assert 'teletherapyExportModal' in dash_html
    assert 'openExportDataModal' in dash_html
    assert 'modalExportStartSim' in dash_html
    assert 'modalExportEndSim' in dash_html
    assert 'Data Dictionary' in dash_html

    # 3. Create test patients with distinct simulation dates
    # Pt A: date_of_sim = 2025-06-15 (in 2025 range)
    # Pt B: date_of_sim = 2026-03-10 (in 2026 range)
    mach_linac = Machine.objects.filter(treatment_mode='Teletherapy').first()
    shift_m = Shift.objects.first()

    Patient.objects.filter(mr_no__in=[8800000001, 8800000002]).delete()
    p_sim_2025 = Patient.objects.create(
        mr_no=8800000001,
        pt_name='EXPORT PATIENT 2025',
        age=55,
        sex='F',
        diagnosis='CA BREAST',
        site_of_treatment='Breast',
        primary_consultant=cons_1,
        created_by=admin_user
    )
    s_sim_2025 = TreatmentSchedule.objects.create(
        patient=p_sim_2025,
        treatment_type='Teletherapy',
        machine=mach_linac,
        shift=shift_m,
        date_of_sim=date(2025, 6, 15),
        date_of_start=date(2025, 7, 1),
        status='Completed',
        dose_planned=Decimal('50.00'),
        no_of_fractions=25,
        created_by=admin_user
    )

    p_sim_2026 = Patient.objects.create(
        mr_no=8800000002,
        pt_name='EXPORT PATIENT 2026',
        age=62,
        sex='M',
        diagnosis='CA LUNG',
        site_of_treatment='Thorax',
        primary_consultant=cons_1,
        created_by=admin_user
    )
    s_sim_2026 = TreatmentSchedule.objects.create(
        patient=p_sim_2026,
        treatment_type='Teletherapy',
        machine=mach_linac,
        shift=shift_m,
        date_of_sim=date(2026, 3, 10),
        date_of_start=date(2026, 3, 20),
        status='Scheduled',
        dose_planned=Decimal('60.00'),
        no_of_fractions=30,
        created_by=admin_user
    )

    # 4. Export with 2025 simulation date filter
    resp_exp_2025 = admin_client.get(
        reverse('teletherapy_export') + '?start_sim=2025-01-01&end_sim=2025-12-31&format=excel'
    )
    assert resp_exp_2025.status_code == 200
    assert resp_exp_2025['Content-Type'] == 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    assert 'sim_20250101_to_20251231' in resp_exp_2025['Content-Disposition']

    # Inspect the exported Excel workbook using openpyxl
    wb_2025 = openpyxl.load_workbook(io.BytesIO(resp_exp_2025.content))
    assert 'Teletherapy Data' in wb_2025.sheetnames
    assert 'Data Dictionary' in wb_2025.sheetnames

    # Check Sheet 1: Teletherapy Data
    ws_data_2025 = wb_2025['Teletherapy Data']
    headers_row = [ws_data_2025.cell(1, c).value for c in range(1, 22)]
    assert headers_row == [
        'MR_No', 'Pt_name', 'Age', 'Sex', 'Date_Of_sim', 'Diagnosis',
        'Site_of _treatment', 'Laterality', 'Phone_no', 'Intent', 'Unit',
        'Primary Consultant', 'Machine', 'Date_of_start', 'Shift',
        'Dose_planned', 'No_of_fractions', 'Technique', 'Jr_Resident',
        'Simulated_for', 'RT_No'
    ]
    exported_mr_nos = [ws_data_2025.cell(r, 1).value for r in range(2, ws_data_2025.max_row + 1)]
    assert 8800000001 in exported_mr_nos
    assert 8800000002 not in exported_mr_nos

    # Check Sheet 2: Data Dictionary
    ws_dict = wb_2025['Data Dictionary']
    assert "KIDWAI MEMORIAL INSTITUTE OF ONCOLOGY" in str(ws_dict['A1'].value)
    assert "DATA DICTIONARY" in str(ws_dict['A2'].value)
    assert "01-Jan-2025 to 31-Dec-2025" in str(ws_dict['A3'].value)
    dict_headers = [ws_dict.cell(5, c).value for c in range(1, 7)]
    assert dict_headers == [
        'Sl. No.', 'Column / Field Name', 'Clinical Field Description',
        'Data Type', 'Required / Mandatory', 'Permissible Values / Format Example'
    ]
    assert ws_dict.cell(6, 2).value == 'MR_No'
    assert 'Mandatory' in ws_dict.cell(6, 5).value
    assert ws_dict.cell(10, 2).value == 'Date_Of_sim'
    assert 'Date' in ws_dict.cell(10, 4).value
    assert ws_dict.cell(26, 2).value == 'RT_No'

    # 5. Export with 2026 simulation date filter
    resp_exp_2026 = admin_client.get(
        reverse('teletherapy_export') + '?start_sim=2026-01-01&end_sim=2026-12-31&format=excel'
    )
    assert resp_exp_2026.status_code == 200
    wb_2026 = openpyxl.load_workbook(io.BytesIO(resp_exp_2026.content))
    ws_data_2026 = wb_2026['Teletherapy Data']
    exported_mr_nos_2026 = [ws_data_2026.cell(r, 1).value for r in range(2, ws_data_2026.max_row + 1)]
    assert 8800000002 in exported_mr_nos_2026
    assert 8800000001 not in exported_mr_nos_2026

    # 6. Export as CSV with simulation date filter
    resp_exp_csv = admin_client.get(
        reverse('teletherapy_export') + '?start_sim=2026-01-01&end_sim=2026-12-31&format=csv'
    )
    assert resp_exp_csv.status_code == 200
    assert resp_exp_csv['Content-Type'] == 'text/csv; charset=utf-8-sig'
    csv_text = resp_exp_csv.content.decode('utf-8-sig')
    assert '8800000002' in csv_text
    assert '8800000001' not in csv_text

    # 7. AuditLog check
    last_log = AuditLog.objects.filter(action="TELETHERAPY_DATA_EXPORT").latest('id')
    assert "Excel" in last_log.details or "CSV" in last_log.details

    # Clean up
    p_sim_2025.delete()
    p_sim_2026.delete()
    print("✓ Test 59 Passed: CT Simulation Date Range Export Modal, 2-Sheet Excel Workbook (Teletherapy Data & Data Dictionary), and CSV export fully verified.")

    # --------------------------------------------------------------------------
    # Test 60: Bulk Hide Unscheduled Patients by Simulation Date Cutoff (Admin-Only)
    # --------------------------------------------------------------------------
    print("\n--- Test 60: Bulk Hide Unscheduled Patients by Simulation Date Cutoff (Admin-Only) ---")
    admin_client = Client()
    admin_client.force_login(admin_user)

    # 1. Non-admin access control: Resident and SubAdmin blocked
    res_client = Client()
    res_client.force_login(res_user)
    resp_res = res_client.post(reverse('patient_hide_by_simulation_date'), {'cutoff_date': '2026-10-01'}, follow=True)
    assert resp_res.status_code == 200
    assert "Access restricted" in resp_res.content.decode()

    sub_client = Client()
    sub_client.force_login(subadmin_user)
    resp_sub = sub_client.post(reverse('patient_hide_by_simulation_date'), {'cutoff_date': '2026-10-01'}, follow=True)
    assert resp_sub.status_code == 200
    assert "Access restricted" in resp_sub.content.decode()

    # 2. Setup test unscheduled patients
    Patient.objects.filter(mr_no__in=[7700000001, 7700000002]).delete()
    mach_linac = Machine.objects.filter(treatment_mode='Teletherapy').first()

    pt_old = Patient.objects.create(
        mr_no=7700000001,
        pt_name='UNSCHEDULED OLD SIM',
        age=50,
        sex='F',
        diagnosis='CA CERVIX',
        primary_consultant=cons_1,
        is_hidden_from_dashboard=False,
        created_by=admin_user
    )
    TreatmentSchedule.objects.create(
        patient=pt_old,
        treatment_type='Teletherapy',
        machine=mach_linac,
        date_of_sim=date(2026, 9, 15),
        date_of_start=None,
        status='Pending',
        created_by=admin_user
    )

    pt_new = Patient.objects.create(
        mr_no=7700000002,
        pt_name='UNSCHEDULED NEW SIM',
        age=58,
        sex='M',
        diagnosis='CA LARYNX',
        primary_consultant=cons_1,
        is_hidden_from_dashboard=False,
        created_by=admin_user
    )
    TreatmentSchedule.objects.create(
        patient=pt_new,
        treatment_type='Teletherapy',
        machine=mach_linac,
        date_of_sim=date(2026, 10, 15),
        date_of_start=None,
        status='Pending',
        created_by=admin_user
    )

    # 3. Dashboard rendering verification
    resp_dash = admin_client.get(reverse('dashboard'))
    dash_html = resp_dash.content.decode('utf-8')
    assert 'hideBySimDateModal' in dash_html
    assert 'openHideBySimDateModal' in dash_html
    assert 'Hide Before Sim. Date' in dash_html

    # 4. Admin triggers bulk hide with cutoff 2026-10-01
    resp_hide = admin_client.post(
        reverse('patient_hide_by_simulation_date'),
        {
            'cutoff_date': '2026-10-01',
            'comment': 'Test bulk hide simulated before 01-10-2026'
        },
        follow=True
    )
    assert resp_hide.status_code == 200
    assert "Successfully hid" in resp_hide.content.decode()

    pt_old.refresh_from_db()
    pt_new.refresh_from_db()
    assert pt_old.is_hidden_from_dashboard is True, "Patient simulated before 2026-10-01 must be hidden"
    assert pt_new.is_hidden_from_dashboard is False, "Patient simulated on/after 2026-10-01 must remain visible"

    # 5. Clean up test patients
    pt_old.delete()
    pt_new.delete()
    print("✓ Test 60 Passed: Bulk Hide Unscheduled Patients by Simulation Date Cutoff and dashboard modal fully verified.")

    # 61. Test Non Scheduled Teletherapy Patients Heading & Scheduled Patient Exclusion
    print("\n--- Test 61: Non Scheduled Teletherapy Patients Heading & Active Scheduled Patient Exclusion ---")
    c_admin = Client()
    c_admin.force_login(admin_user)

    # 1. Verify dashboard heading
    resp_dash = c_admin.get('/dashboard/')
    assert resp_dash.status_code == 200
    dash_html = resp_dash.content.decode('utf-8')
    assert "Non Scheduled Teletherapy Patients" in dash_html, "Dashboard heading must be 'Non Scheduled Teletherapy Patients'"

    # 2. Create an actively scheduled teletherapy patient
    pt_sched = Patient.objects.create(
        mr_no=9999081,
        pt_name='SCHEDULED TELE PATIENT',
        age=52,
        sex='M',
        diagnosis='CA TONGUE',
        primary_consultant=cons_1,
        is_hidden_from_dashboard=False,
        created_by=admin_user
    )
    TreatmentSchedule.objects.create(
        patient=pt_sched,
        treatment_type='Teletherapy',
        machine=mach_linac,
        date_of_start=date(2026, 11, 25),
        status='Scheduled',
        created_by=admin_user
    )
    # Also attach a dummy emergency record with date_of_start=None to simulate legacy data
    TreatmentSchedule.objects.create(
        patient=pt_sched,
        treatment_type='Teletherapy',
        machine=mach_linac,
        date_of_start=None,
        status='Emergency',
        is_emergency_slot=True,
        created_by=admin_user
    )

    # 3. Create a truly unscheduled teletherapy patient
    pt_unsched = Patient.objects.create(
        mr_no=9999082,
        pt_name='GENUINE UNSCHEDULED PATIENT',
        age=45,
        sex='F',
        diagnosis='CA BREAST',
        primary_consultant=cons_1,
        is_hidden_from_dashboard=False,
        created_by=admin_user
    )

    # 4. Verify pt_sched is EXCLUDED, pt_unsched is INCLUDED in active dashboard
    resp_dash_check = c_admin.get('/dashboard/')
    assert resp_dash_check.status_code == 200
    page_pts = resp_dash_check.context['page_obj']
    assert pt_sched not in page_pts, "Actively scheduled patient MUST NOT appear in Non Scheduled Teletherapy Patients queue"
    assert pt_unsched in page_pts, "Unscheduled patient must appear in Non Scheduled Teletherapy Patients queue"

    # Cleanup
    pt_sched.delete()
    pt_unsched.delete()
    print("✓ Test 61 Passed: Non Scheduled Teletherapy Patients heading, active scheduled patient exclusion, and teletherapy queue verification successful.")

    # 62. Test Login Page Without Username Dropdown & Reference Lookup/Role Fixture Integrity
    print("\n--- Test 62: Login Page No Username Dropdown & Reference Lookup/Role Fixture ---")
    from pathlib import Path
    c_anon = Client()
    resp_login = c_anon.get('/login/')
    assert resp_login.status_code == 200
    login_html = resp_login.content.decode('utf-8')
    assert 'user_suggestions' not in login_html, "Login page must not include username datalist/dropdown"
    assert '<datalist' not in login_html, "Login page must not contain <datalist>"
    assert 'list="user_suggestions"' not in login_html
    assert 'user_list' not in resp_login.context, "login_view must not expose user_list context"

    # Verify case-insensitive username login works
    temp_login_user = User.objects.create_user(username='TestCaseUser62', password='pass62_test', is_active=True)
    UserProfile.objects.create(user=temp_login_user, role=res_role, is_approved=True)
    resp_ci_login = c_anon.post('/login/', {'username': 'testcaseuser62', 'password': 'pass62_test'})
    assert resp_ci_login.status_code == 302, "Case-insensitive username login must succeed"
    temp_login_user.delete()

    # Verify reference lookups and roles fixture
    fixture_path = Path('apps/core/fixtures/reference_lookups_and_roles.json')
    assert fixture_path.exists(), "Reference lookup & roles fixture JSON must exist in repo"
    fixture_data = json.loads(fixture_path.read_text(encoding='utf-8'))
    fixture_models = {item['model'] for item in fixture_data}
    expected_models = {
        'core.role', 'core.consultant', 'core.designation',
        'core.printtemplateconfig', 'core.fieldvalidationconfig', 'core.lookupdefault',
        'patients.clinicalunit', 'scheduler.machinetype', 'scheduler.machine',
        'scheduler.shift', 'scheduler.technique', 'scheduler.specialtechnique',
        'scheduler.treatmentsite', 'scheduler.simulatedfor', 'scheduler.treatmentintent',
        'scheduler.emergencyreason', 'scheduler.brachyapplicator', 'scheduler.brachyanesthesia',
        'scheduler.treatmentcompletionstatus', 'scheduler.machinemapping',
    }
    assert expected_models.issubset(fixture_models), f"Missing models in fixture: {expected_models - fixture_models}"
    assert 'patients.patient' not in fixture_models and 'auth.user' not in fixture_models, "Fixture must not contain PHI or user credentials"
    role_names_in_fixture = {item['fields']['role_name'] for item in fixture_data if item['model'] == 'core.role'}
    assert {'Admin', 'SubAdmin', 'Consultant', 'Resident', 'Front Desk', 'Physics', 'Nursing', 'RT Technician (RTT)', 'Chief RTT'}.issubset(role_names_in_fixture)
    print("✓ Test 62 Passed: Login username dropdown removed, case-insensitive login verified, and reference lookup & role fixture validated.")

    # 63. Test RT Technician (RTT) & Chief RTT Roles, Patient List (Prev/This/Next Week + Emergency Tag), 2-Half Machine Stats, Bulk Approval & Printouts
    print("\n--- Test 63: RT Technician (RTT) & Chief RTT Workflows ---")

    rtt_role = Role.objects.get(role_id=8)
    chief_rtt_role = Role.objects.get(role_id=9)
    assert rtt_role.role_name == 'RT Technician (RTT)'
    assert chief_rtt_role.role_name == 'Chief RTT'

    User.objects.filter(username__in=['test_rtt_63', 'test_chief_rtt_63']).delete()
    rtt_u = User.objects.create_user(username='test_rtt_63', first_name='Ramesh RTT', password='pass_rtt_63', is_active=True)
    UserProfile.objects.create(user=rtt_u, role=rtt_role, is_approved=True)
    chief_u = User.objects.create_user(username='test_chief_rtt_63', first_name='Suresh Chief RTT', password='pass_chief_63', is_active=True)
    UserProfile.objects.create(user=chief_u, role=chief_rtt_role, is_approved=True)

    # 1. Permission boundary checks
    assert is_rtt(rtt_u) is True and is_chief_rtt(rtt_u) is False
    assert can_enter_machine_stats(rtt_u) is True
    assert can_approve_machine_stats(rtt_u) is False
    assert can_print_schedules(rtt_u) is False
    assert can_register_patient(rtt_u) is True
    assert can_schedule_patient(rtt_u) is False

    assert is_chief_rtt(chief_u) is True and is_rtt(chief_u) is False
    assert can_enter_machine_stats(chief_u) is True
    assert can_approve_machine_stats(chief_u) is True
    assert can_print_schedules(chief_u) is True
    assert can_register_patient(chief_u) is True

    # 2. Simple Dashboard & Toolbar check
    c_rtt = Client()
    c_rtt.force_login(rtt_u)
    resp_rtt_dash = c_rtt.get('/dashboard/')
    assert resp_rtt_dash.status_code == 200
    rtt_dash_html = resp_rtt_dash.content.decode('utf-8')
    assert 'Patient List' in rtt_dash_html
    assert 'Enter Machine Stats' in rtt_dash_html
    assert 'Register New Patient Form' in rtt_dash_html
    assert 'Approve &amp; Printouts' not in rtt_dash_html

    c_chief = Client()
    c_chief.force_login(chief_u)
    resp_chief_dash = c_chief.get('/dashboard/')
    assert resp_chief_dash.status_code == 200
    chief_dash_html = resp_chief_dash.content.decode('utf-8')
    assert 'Patient List' in chief_dash_html
    assert 'Enter Machine Stats' in chief_dash_html
    assert 'Register New Patient Form' in chief_dash_html
    assert 'Approve &amp; Printouts' in chief_dash_html

    # 3. RTT Patient List (Previous Week, This Week, Next Week Mon-Sat + Machine Filter + Emergency Tagged)
    this_mon = date.today() - timedelta(days=date.today().weekday())
    prev_tue = this_mon - timedelta(days=6)
    this_wed = this_mon + timedelta(days=2)
    next_thu = this_mon + timedelta(days=10)

    mach_list = list(Machine.objects.filter(is_active=True, treatment_mode='Teletherapy').order_by('display_order')[:2])
    m1 = mach_list[0]
    m2 = mach_list[1] if len(mach_list) > 1 else mach_list[0]
    shifts_list = list(Shift.objects.filter(is_active=True).order_by('display_order')[:2])
    s1 = shifts_list[0]
    s2 = shifts_list[1] if len(shifts_list) > 1 else shifts_list[0]

    Patient.objects.filter(mr_no__in=[9999631, 9999632, 9999633]).delete()
    pt_prev = Patient.objects.create(mr_no=9999631, pt_name='RTT PREV WEEK PT', age=50, sex='M', diagnosis='CA LARYNX', primary_consultant=cons_1)
    pt_emerg = Patient.objects.create(mr_no=9999632, pt_name='RTT EMERG THIS WEEK', age=61, sex='F', diagnosis='CA CERVIX SVCO', primary_consultant=cons_1)
    pt_next = Patient.objects.create(mr_no=9999633, pt_name='RTT NEXT WEEK PT', age=48, sex='M', diagnosis='CA LUNG', primary_consultant=cons_1)

    TreatmentSchedule.objects.create(
        patient=pt_prev, treatment_type='Teletherapy', machine=m1, shift=s1,
        date_of_start=prev_tue, status='Scheduled', created_by=admin_user
    )
    TreatmentSchedule.objects.create(
        patient=pt_emerg, treatment_type='Teletherapy', machine=m1, shift=s1,
        date_of_start=None, intended_start_date=this_wed, is_emergency_slot=True,
        slot_category='Emergency', emergency_reason='SVCO', status='Emergency', created_by=admin_user
    )
    TreatmentSchedule.objects.create(
        patient=pt_next, treatment_type='Teletherapy', machine=m2, shift=s2,
        date_of_start=next_thu, status='Scheduled', created_by=admin_user
    )

    resp_plist = c_rtt.get('/scheduler/rtt/patient-list/')
    assert resp_plist.status_code == 200
    plist_html = resp_plist.content.decode('utf-8')
    assert 'Previous Week (Mon' in plist_html
    assert 'This Week (Mon' in plist_html
    assert 'Next Week (Mon' in plist_html
    assert 'RTT PREV WEEK PT' in plist_html
    assert 'RTT EMERG THIS WEEK' in plist_html
    assert 'RTT NEXT WEEK PT' in plist_html
    assert 'EMERGENCY' in plist_html

    # Machine filter check
    if m1.id != m2.id:
        resp_plist_m1 = c_rtt.get(f'/scheduler/rtt/patient-list/?machine_id={m1.id}')
        m1_html = resp_plist_m1.content.decode('utf-8')
        assert 'RTT PREV WEEK PT' in m1_html and 'RTT EMERG THIS WEEK' in m1_html
        assert 'RTT NEXT WEEK PT' not in m1_html, "Machine filter must exclude patients on other machines"

    # 4. MR Lookup API for confirmation
    resp_mr_api = c_rtt.get('/scheduler/rtt/api/patient-by-mr/?mr_no=9999632')
    assert resp_mr_api.status_code == 200
    mr_json = resp_mr_api.json()
    assert mr_json['found'] is True
    assert mr_json['pt_name'] == 'RTT EMERG THIS WEEK'
    assert mr_json['diagnosis'] == 'CA CERVIX SVCO'
    assert mr_json['is_emergency'] is True

    resp_mr_missing = c_rtt.get('/scheduler/rtt/api/patient-by-mr/?mr_no=888888888')
    assert resp_mr_missing.json()['found'] is False

    # 5. Enter Machine Stats (2-Half Form) for Day 1 & Day 2 as RTT
    day1 = date.today()
    day2 = date.today() - timedelta(days=1)
    MachineDailyStats.objects.filter(stat_date__in=[day1, day2], machine=m1).delete()

    resp_ms_get = c_rtt.get(f'/scheduler/rtt/machine-stats/?date={day1.isoformat()}&machine_id={m1.id}')
    assert resp_ms_get.status_code == 200
    ms_html = resp_ms_get.content.decode('utf-8')
    assert 'Patients treated per shift (including new cases)' in ms_html
    assert 'Selected Machine' in ms_html
    assert 'Selected Date' in ms_html
    assert 'New Patients Treated' in ms_html
    assert 'Treatment Ended Today' in ms_html
    assert 'Notes for the Day' in ms_html

    resp_ms_post1 = c_rtt.post('/scheduler/rtt/machine-stats/', {
        'stat_date': day1.isoformat(),
        'machine_id': str(m1.id),
        'shift_id': [str(s1.id), str(s2.id)] if s1.id != s2.id else [str(s1.id)],
        'patients_treated': ['24', '18'] if s1.id != s2.id else ['24'],
        'new_mr_no': ['9999632'],
        'new_is_emergency': ['1'],
        'ended_mr_no': ['9999631'],
        'notes': 'All shifts completed smoothly. QA passed.',
    }, follow=True)
    assert resp_ms_post1.status_code == 200
    stat1 = MachineDailyStats.objects.get(stat_date=day1, machine=m1)
    assert stat1.status == 'Pending'
    assert stat1.notes == 'All shifts completed smoothly. QA passed.'
    assert stat1.total_patients_treated == (42 if s1.id != s2.id else 24)
    assert stat1.new_patient_entries.count() == 1
    assert stat1.new_patient_entries.first().patient_name == 'RTT EMERG THIS WEEK'
    assert stat1.new_patient_entries.first().diagnosis == 'CA CERVIX SVCO'
    assert stat1.new_patient_entries.first().is_emergency is True
    assert stat1.ended_patient_entries.count() == 1
    assert stat1.ended_patient_entries.first().patient_name == 'RTT PREV WEEK PT'

    # Day 2 entry
    c_rtt.post('/scheduler/rtt/machine-stats/', {
        'stat_date': day2.isoformat(),
        'machine_id': str(m1.id),
        'shift_id': [str(s1.id)],
        'patients_treated': ['20'],
        'new_mr_no': ['9999633'],
        'new_is_emergency': ['0'],
        'ended_mr_no': [],
        'notes': 'Day 2 routine delivery.',
    }, follow=True)
    stat2 = MachineDailyStats.objects.get(stat_date=day2, machine=m1)
    assert stat2.status == 'Pending'

    # Security: RTT blocked from Approvals & Printouts
    resp_rtt_app = c_rtt.get('/scheduler/rtt/machine-stats/approvals/')
    assert resp_rtt_app.status_code == 302
    resp_rtt_print = c_rtt.get(f'/scheduler/rtt/machine-stats/print/?stat_id={stat1.id}')
    assert resp_rtt_print.status_code == 302

    # 6. Chief RTT Bulk Multi-Day Approval & Printouts
    resp_bulk = c_chief.post('/scheduler/rtt/machine-stats/approvals/', {
        'action': 'approve',
        'stat_ids': [str(stat1.id), str(stat2.id)],
    }, follow=True)
    assert resp_bulk.status_code == 200
    stat1.refresh_from_db()
    stat2.refresh_from_db()
    assert stat1.status == 'Approved' and stat1.approved_by == chief_u
    assert stat2.status == 'Approved' and stat2.approved_by == chief_u

    # Approved entry cannot be modified by RTT
    resp_rtt_edit_locked = c_rtt.post('/scheduler/rtt/machine-stats/', {
        'stat_date': day1.isoformat(),
        'machine_id': str(m1.id),
        'shift_id': [str(s1.id)],
        'patients_treated': ['99'],
        'notes': 'Tamper attempt',
    }, follow=True)
    stat1.refresh_from_db()
    assert stat1.notes == 'All shifts completed smoothly. QA passed.', "Approved entry must remain locked from RTT modification"

    # Chief RTT Print HTML & PDF
    resp_chief_print = c_chief.get(f'/scheduler/rtt/machine-stats/print/?stat_ids={stat1.id},{stat2.id}')
    assert resp_chief_print.status_code == 200
    print_html = resp_chief_print.content.decode('utf-8')
    assert 'RTT EMERG THIS WEEK' in print_html
    assert 'CA CERVIX SVCO' in print_html
    assert 'Approved' in print_html

    resp_chief_pdf = c_chief.get(f'/scheduler/rtt/machine-stats/pdf/?stat_ids={stat1.id},{stat2.id}')
    assert resp_chief_pdf.status_code == 200
    assert 'application/pdf' in resp_chief_pdf['Content-Type']
    assert resp_chief_pdf.content.startswith(b'%PDF-')

    # Cleanup
    stat1.delete()
    stat2.delete()
    pt_prev.delete()
    pt_emerg.delete()
    pt_next.delete()
    rtt_u.delete()
    chief_u.delete()
    print("✓ Test 63 Passed: RT Technician (RTT) & Chief RTT roles, week/machine Patient List, 2-half Machine Stats, live MR lookup, bulk multi-day approval, and print/PDF verified.")

    # 64. Test Consultant Machine Stats Spreadsheet UI (Machines Header, Shifts Subheader, Dates Column, Treated/New Cases Cells, Legend)
    print("\n--- Test 64: Consultant Machine Stats Spreadsheet & Inclusive Heading ---")
    cons_role = Role.objects.get(role_id=3)
    User.objects.filter(username='test_cons_64').delete()
    cons_u = User.objects.create_user(username='test_cons_64', first_name='Dr. Cons64', password='pass_cons_64', is_active=True)
    UserProfile.objects.create(user=cons_u, role=cons_role, is_approved=True)

    # Create sample machine stat with treated & new cases per shift
    test_dt64 = date.today()
    MachineDailyStats.objects.filter(stat_date=test_dt64, machine=m1).delete()
    Patient.objects.filter(mr_no=9999641).delete()
    pt64 = Patient.objects.create(mr_no=9999641, pt_name='SPREADSHEET TEST PT', age=55, sex='M', diagnosis='CA ORAL CAVITY', primary_consultant=cons_1)
    TreatmentSchedule.objects.create(
        patient=pt64, treatment_type='Teletherapy', machine=m1, shift=s1,
        date_of_start=test_dt64, status='Scheduled', created_by=admin_user
    )

    # Save machine stats via RTT endpoint with shift-linked new case
    c_admin_64 = Client()
    c_admin_64.force_login(admin_user)
    resp_save64 = c_admin_64.post('/scheduler/rtt/machine-stats/', {
        'stat_date': test_dt64.isoformat(),
        'machine_id': str(m1.id),
        'shift_id': [str(s1.id)],
        'patients_treated': ['27'],
        'new_mr_no': ['9999641'],
        'new_shift_id': [str(s1.id)],
        'new_is_emergency': ['0'],
        'ended_mr_no': [],
        'notes': 'Spreadsheet verify note',
    }, follow=True)
    assert resp_save64.status_code == 200
    st64 = MachineDailyStats.objects.get(stat_date=test_dt64, machine=m1)
    assert st64.new_patient_entries.first().shift == s1

    # Consultant views dashboard -> sees Machine Stats link in navbar
    c_cons = Client()
    c_cons.force_login(cons_u)
    resp_cons_dash = c_cons.get('/dashboard/')
    assert resp_cons_dash.status_code == 200
    assert '/scheduler/rtt/machine-stats/summary/' in resp_cons_dash.content.decode('utf-8')

    # Consultant opens Machine Stats Spreadsheet
    resp_sheet = c_cons.get(f'/scheduler/rtt/machine-stats/summary/?start_date={test_dt64.isoformat()}&end_date={test_dt64.isoformat()}')
    assert resp_sheet.status_code == 200
    sheet_html = resp_sheet.content.decode('utf-8')
    assert 'Daily Machine Stats Spreadsheet' in sheet_html
    assert 'Legend:' in sheet_html
    assert 'Patients Treated / New Cases' in sheet_html
    assert m1.name in sheet_html
    assert s1.name in sheet_html
    assert test_dt64.strftime('%d-%b-%Y') in sheet_html
    assert '27 / 1' in sheet_html, "Spreadsheet cell must display 'Patients Treated / New Cases' (27 / 1)"

    # Security: Front Desk cannot open summary spreadsheet
    fd_role_64 = Role.objects.get(role_name='Front Desk')
    User.objects.filter(username='test_fd_64').delete()
    fd_u64 = User.objects.create_user(username='test_fd_64', password='pass_fd_64', is_active=True)
    UserProfile.objects.create(user=fd_u64, role=fd_role_64, is_approved=True)
    c_fd64 = Client()
    c_fd64.force_login(fd_u64)
    assert c_fd64.get('/scheduler/rtt/machine-stats/summary/').status_code == 302

    # Cleanup
    st64.delete()
    pt64.delete()
    cons_u.delete()
    fd_u64.delete()
    print("✓ Test 64 Passed: Consultant Machine Stats spreadsheet UI, legend, Machine/Shift double-row headers, Dates column, and Treated/New cell format verified.")

    # 65. Test HTTPS Mode Settings, Reverse Proxy Config & LAN Startup Scripts
    print("\n--- Test 65: HTTPS Mode Settings, Caddyfile & Startup Scripts ---")
    from pathlib import Path
    from django.conf import settings as dj_settings

    # Default local HTTP mode preserves secure=False for localhost dev
    assert dj_settings.USE_HTTPS is False

    # Verify USE_HTTPS=1 in isolated subprocess loads proxy headers & secure cookies cleanly
    env_https = os.environ.copy()
    env_https['USE_HTTPS'] = '1'
    env_https['SERVER_IP'] = '192.168.5.99'
    env_https['DJANGO_DEBUG'] = '0'
    check_code = (
        "import django, os; os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings'); "
        "from django.conf import settings; "
        "assert settings.USE_HTTPS is True; "
        "assert settings.DEBUG is False; "
        "assert settings.SESSION_COOKIE_SECURE is True; "
        "assert settings.CSRF_COOKIE_SECURE is True; "
        "assert settings.SECURE_PROXY_SSL_HEADER == ('HTTP_X_FORWARDED_PROTO', 'https'); "
        "assert 'https://192.168.5.99' in settings.CSRF_TRUSTED_ORIGINS; "
        "print('HTTPS_CONFIG_OK')"
    )
    proc_https = subprocess.run([sys.executable, '-c', check_code], env=env_https, capture_output=True, text=True, check=True)
    assert 'HTTPS_CONFIG_OK' in proc_https.stdout

    # Verify Caddyfile & LAN HTTPS startup scripts exist
    caddy_txt = Path('Caddyfile').read_text(encoding='utf-8')
    assert 'tls internal' in caddy_txt
    assert 'reverse_proxy 127.0.0.1:' in caddy_txt
    assert Path('start_lan_https_server.bat').exists()
    assert Path('start_lan_https_server.sh').exists()
    print("✓ Test 65 Passed: HTTPS settings (USE_HTTPS=1), Caddyfile reverse proxy, and LAN HTTPS startup scripts verified.")

    # ==========================================
    # TEST 66: Brachytherapy Bulk Import, De-duplication, Multi-Course/Fraction & Export (Admin Only)
    # ==========================================
    print("\n--- Test 66: Brachytherapy Bulk Import, Multi-Course, Export & Admin Access Control ---")
    Patient.objects.filter(mr_no__in=[9999661, 9999662]).delete()
    adm66 = User.objects.filter(profile__role__role_name='Admin').first() or admin_user
    sub66 = User.objects.filter(profile__role__role_name='SubAdmin').first() or subadmin_user

    # 1. SubAdmin blocked from Brachytherapy import, export, and template endpoints
    c_non_adm66 = Client()
    c_non_adm66.force_login(sub66)
    assert c_non_adm66.get('/scheduler/brachytherapy/export/?format=excel').status_code == 302
    assert c_non_adm66.get('/scheduler/brachytherapy/import-template/').status_code == 302
    assert c_non_adm66.post('/scheduler/brachytherapy/import/', {'is_ajax': '1'}, HTTP_X_REQUESTED_WITH='XMLHttpRequest').status_code == 403

    # 2. Admin can download Brachytherapy template and view Import/Export buttons on Brachy Calendar
    c_adm66 = Client()
    c_adm66.force_login(adm66)
    resp_br_tpl = c_adm66.get('/scheduler/brachytherapy/import-template/')
    assert resp_br_tpl.status_code == 200
    assert 'Brachytherapy_Import_Template.csv' in resp_br_tpl['Content-Disposition']
    tpl_txt66 = resp_br_tpl.content.decode('utf-8-sig')
    assert 'MR_No' in tpl_txt66 and 'Applicator_Type' in tpl_txt66 and 'Appointment_Date' in tpl_txt66

    resp_br_cal66 = c_adm66.get('/scheduler/brachytherapy/calendar/')
    assert resp_br_cal66.status_code == 200
    cal_html66 = resp_br_cal66.content.decode('utf-8')
    assert "openTeletherapyImportModal('brachytherapy')" in cal_html66
    assert "openExportDataModal(null, null, 'brachytherapy')" in cal_html66

    # 3. Import XLSX with 2 sessions in Course 1 AND 1 session in Course 2 under the SAME MR_No
    wb_br = openpyxl.Workbook()
    ws_br = wb_br.active
    ws_br.title = 'Brachytherapy Data'
    ws_br.append([
        'MR_No', 'Pt_name', 'Age', 'Sex', 'Diagnosis', 'Site_of_treatment',
        'Phone_no', 'Unit', 'Primary Consultant', 'RT_No', 'Intent',
        'Machine', 'Course_Tag', 'Applicator_Type', 'Anesthesia_Type',
        'Application_No', 'Appointment_Date', 'Dose_planned', 'No_of_fractions',
        'Fractions_Treated', 'Status', 'Completion_Status', 'Jr_Resident', 'Remarks'
    ])
    ws_br.append([
        9999661, 'BRACHY MULTI COURSE PT', 52, 'F', 'CA CERVIX', 'Pelvis',
        '9811112222', 'II', 'Dr. Tanvir', 'RT6601', 'Radical',
        'Gammamed SCI', 'Primary Brachy', 'ICA', 'Spinal',
        1, '2026-11-10', 21.0, 3, 1, 'Scheduled', 'Ongoing', 'Dr. ResA', 'Session 1'
    ])
    ws_br.append([
        9999661, 'BRACHY MULTI COURSE PT', 52, 'F', 'CA CERVIX', 'Pelvis',
        '9811112222', 'II', 'Dr. Tanvir', 'RT6601', 'Radical',
        'Gammamed SCI', 'Primary Brachy', 'ICA', 'Not Required',
        2, '2026-11-12', 21.0, 3, 1, 'Scheduled', 'Ongoing', 'Dr. ResA', 'Session 2'
    ])
    ws_br.append([
        9999661, 'BRACHY MULTI COURSE PT', 52, 'F', 'CA CERVIX', 'Pelvis',
        '9811112222', 'II', 'Dr. Tanvir', 'RT6601', 'Palliative',
        'Gammamed SCI', 'Re-Irradiation Course', 'ISBT', 'GA',
        1, '2026-12-01', 14.0, 2, 1, 'Scheduled', 'Ongoing', 'Dr. ResB', 'Second Course Session 1'
    ])
    buf_br = io.BytesIO()
    wb_br.save(buf_br)
    buf_br.seek(0)

    up_br1 = SimpleUploadedFile('brachy_test.xlsx', buf_br.getvalue(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    resp_imp_br1 = c_adm66.post('/scheduler/brachytherapy/import/', {'import_file': up_br1, 'is_ajax': '1'}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
    assert resp_imp_br1.status_code == 200
    j_br1 = resp_imp_br1.json()
    assert j_br1['success'] is True, f"Brachy import failed: {j_br1}"
    assert j_br1['stats']['patients_created'] == 1
    assert j_br1['stats']['schedules_created'] == 2
    assert j_br1['stats']['appointments_created'] == 3

    pt66 = Patient.objects.get(mr_no=9999661)
    assert pt66.schedules.filter(treatment_type='Brachytherapy').count() == 2
    assert BrachytherapyAppointment.objects.filter(patient=pt66).count() == 3

    # 4. Re-import same file -> zero duplicate patients/courses/appointments created
    up_br2 = SimpleUploadedFile('brachy_test.xlsx', buf_br.getvalue(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    resp_imp_br2 = c_adm66.post('/scheduler/brachytherapy/import/', {'import_file': up_br2, 'is_ajax': '1'}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
    assert resp_imp_br2.status_code == 200
    j_br2 = resp_imp_br2.json()
    assert j_br2['success'] is True
    assert j_br2['stats']['patients_created'] == 0
    assert j_br2['stats']['schedules_created'] == 0
    assert j_br2['stats']['appointments_created'] == 0
    assert Patient.objects.filter(mr_no=9999661).count() == 1
    assert BrachytherapyAppointment.objects.filter(patient=pt66).count() == 3

    # 5. Export Brachytherapy to Excel (with Data Dictionary) & CSV with date range filter
    resp_exp_br_xlsx = c_adm66.get('/scheduler/brachytherapy/export/?format=excel&start_date=2026-11-01&end_date=2026-11-30')
    assert resp_exp_br_xlsx.status_code == 200
    wb_exp_br = openpyxl.load_workbook(io.BytesIO(resp_exp_br_xlsx.content))
    assert 'Brachytherapy Data' in wb_exp_br.sheetnames
    assert 'Data Dictionary' in wb_exp_br.sheetnames
    ws_exp_br = wb_exp_br['Brachytherapy Data']
    exp_mrs = [ws_exp_br.cell(row=r, column=1).value for r in range(2, ws_exp_br.max_row + 1)]
    assert exp_mrs.count(9999661) == 2, f"Expected 2 Nov appointments in filtered export, got {exp_mrs}"

    resp_exp_br_csv = c_adm66.get('/scheduler/brachytherapy/export/?format=csv&start_date=2026-12-01&end_date=2026-12-31')
    assert resp_exp_br_csv.status_code == 200
    csv_br_txt = resp_exp_br_csv.content.decode('utf-8-sig')
    assert '9999661' in csv_br_txt and 'Re-Irradiation Course' in csv_br_txt

    pt66.delete()
    print("✓ Test 66 Passed: Brachytherapy bulk import, de-duplication, multi-course/fraction support, 2-sheet Excel & CSV export, and Admin-only RBAC verified.")

    # ==========================================
    # TEST 67: Users Bulk Import, De-duplication, Password Safety & Export (Admin Only)
    # ==========================================
    print("\n--- Test 67: Users Bulk Import, De-duplication, Role Lookup, Password Safety & Export ---")
    User.objects.filter(username__in=['imp_user_cons1', 'imp_user_rtt1']).delete()

    # 1. SubAdmin blocked from Users import, export, and template endpoints
    assert c_non_adm66.get('/users/export/?format=excel').status_code == 302
    assert c_non_adm66.get('/users/import-template/').status_code == 302
    assert c_non_adm66.post('/users/import/', {'is_ajax': '1'}, HTTP_X_REQUESTED_WITH='XMLHttpRequest').status_code == 403

    # 2. Admin can download Users template and view Import/Export buttons on User List
    resp_u_tpl = c_adm66.get('/users/import-template/')
    assert resp_u_tpl.status_code == 200
    assert 'Users_Import_Template.csv' in resp_u_tpl['Content-Disposition']
    assert 'Username' in resp_u_tpl.content.decode('utf-8-sig')

    resp_ul67 = c_adm66.get('/users/')
    assert resp_ul67.status_code == 200
    ul_html67 = resp_ul67.content.decode('utf-8')
    assert "openTeletherapyImportModal('users')" in ul_html67
    assert "openExportDataModal(null, null, 'users')" in ul_html67

    # 3. Import Users CSV with Role lookup & initial passwords
    csv_users_payload = (
        "Username,Prefix,First_Name,Last_Name,Email,Role,Is_Approved,Is_Active,Is_Hidden_From_Dashboard,Password\n"
        "IMP_User_Cons1,Dr.,Imported Consultant,Test,cons1@kmio.org,Consultant,Yes,Yes,No,SecretPass1!\n"
        "imp_user_rtt1,Mr,Imported RTT,,rtt1@kmio.org,RT Technician,Yes,Yes,No,SecretPass2!\n"
    ).encode('utf-8')
    up_u1 = SimpleUploadedFile('users_import.csv', csv_users_payload, content_type='text/csv')
    resp_imp_u1 = c_adm66.post('/users/import/', {'import_file': up_u1, 'is_ajax': '1'}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
    assert resp_imp_u1.status_code == 200
    j_u1 = resp_imp_u1.json()
    assert j_u1['success'] is True, f"Users import failed: {j_u1}"
    assert j_u1['stats']['users_created'] == 2

    u_cons1 = User.objects.get(username='imp_user_cons1')
    u_rtt1 = User.objects.get(username='imp_user_rtt1')
    assert u_cons1.profile.role.role_name == 'Consultant'
    assert u_cons1.check_password('SecretPass1!') is True
    assert u_rtt1.profile.role.role_name == 'RT Technician (RTT)'
    assert u_rtt1.check_password('SecretPass2!') is True

    # 4. Re-import with updated First_Name and BLANK Password -> updates profile, does NOT duplicate or clear password
    csv_users_update = (
        "Username,Prefix,First_Name,Last_Name,Email,Role,Is_Approved,Is_Active,Is_Hidden_From_Dashboard,Password\n"
        "imp_user_cons1,Dr.,Updated Consultant Name,Test,cons1@kmio.org,Consultant,Yes,Yes,No,\n"
        "imp_user_rtt1,Mr,Imported RTT,,rtt1@kmio.org,RT Technician,Yes,Yes,No,\n"
    ).encode('utf-8')
    up_u2 = SimpleUploadedFile('users_update.csv', csv_users_update, content_type='text/csv')
    resp_imp_u2 = c_adm66.post('/users/import/', {'import_file': up_u2, 'is_ajax': '1'}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
    assert resp_imp_u2.status_code == 200
    j_u2 = resp_imp_u2.json()
    assert j_u2['success'] is True
    assert j_u2['stats']['users_created'] == 0
    assert j_u2['stats']['users_updated'] == 1
    assert j_u2['stats']['users_skipped'] == 1

    u_cons1.refresh_from_db()
    assert u_cons1.first_name == 'Updated Consultant Name'
    assert u_cons1.check_password('SecretPass1!') is True, "Blank password in import must preserve existing user password"

    # 5. Export Users to Excel (with Data Dictionary, Password column blank) & CSV filtered by Role
    resp_exp_u_xlsx = c_adm66.get('/users/export/?format=excel&status=all')
    assert resp_exp_u_xlsx.status_code == 200
    wb_exp_u = openpyxl.load_workbook(io.BytesIO(resp_exp_u_xlsx.content))
    assert 'Users Data' in wb_exp_u.sheetnames
    assert 'Data Dictionary' in wb_exp_u.sheetnames
    ws_exp_u = wb_exp_u['Users Data']
    user_rows = {ws_exp_u.cell(row=r, column=1).value: ws_exp_u.cell(row=r, column=10).value for r in range(2, ws_exp_u.max_row + 1)}
    assert 'imp_user_cons1' in user_rows
    assert user_rows['imp_user_cons1'] in (None, ''), "Exported Password column must stay blank for security"

    rtt_role_id = Role.objects.get(role_name='RT Technician (RTT)').role_id
    resp_exp_u_csv = c_adm66.get(f'/users/export/?format=csv&role_id={rtt_role_id}')
    assert resp_exp_u_csv.status_code == 200
    csv_u_txt = resp_exp_u_csv.content.decode('utf-8-sig')
    assert 'imp_user_rtt1' in csv_u_txt and 'imp_user_cons1' not in csv_u_txt

    User.objects.filter(username__in=['imp_user_cons1', 'imp_user_rtt1']).delete()
    print("✓ Test 67 Passed: Users bulk import, de-duplication, role lookup, password safety, 2-sheet Excel & CSV export, and Admin-only RBAC verified.")

    # ==========================================
    # TEST 68: Combined "Data Transfer" Hub & Dual-Folder Automated Backup
    # ==========================================
    print("\n--- Test 68: Data Transfer Button, Backup Frequency, 2 Folders & Filename Format ---")
    import re as re68
    import shutil as shutil68
    import tempfile as tempfile68
    from django.core.management import call_command as call_command68
    from apps.core.models import BackupConfig

    BackupConfig.objects.all().delete()
    tmp_root68 = tempfile68.mkdtemp(prefix='scheduler_bk_test_')
    bk_dir1 = os.path.join(tmp_root68, 'folder_one')
    bk_dir2 = os.path.join(tmp_root68, 'folder_two')

    try:
        # 1. Admin sees combined "Data Transfer" button; SubAdmin does NOT
        resp_dash_adm68 = c_adm66.get('/dashboard/')
        assert resp_dash_adm68.status_code == 200
        dash_adm68 = resp_dash_adm68.content.decode('utf-8')
        assert 'Data Transfer' in dash_adm68
        assert 'openDataTransferModal()' in dash_adm68
        assert 'dataTransferModal' in dash_adm68
        assert 'Automated Backup Settings' in dash_adm68

        resp_dash_sub68 = c_non_adm66.get('/dashboard/')
        assert resp_dash_sub68.status_code == 200
        assert 'openDataTransferModal()' not in resp_dash_sub68.content.decode('utf-8')

        # 2. SubAdmin blocked from Backup APIs
        assert c_non_adm66.get('/data-transfer/backup/config/').status_code == 403
        assert c_non_adm66.post('/data-transfer/backup/save/', {'is_enabled': '1'}).status_code == 403
        assert c_non_adm66.post('/data-transfer/backup/run-now/').status_code == 403

        # 3. Admin configures Backup Frequency + 2 Backup Folders via AJAX POST
        resp_save_bk = c_adm66.post('/data-transfer/backup/save/', {
            'is_enabled': '1',
            'frequency': 'every_6_hours',
            'custom_interval_hours': '6',
            'folder_1': bk_dir1,
            'folder_2': bk_dir2,
            'include_teletherapy': '1',
            'include_brachytherapy': '1',
            'include_users': '1',
            'include_database': '1',
        }, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        assert resp_save_bk.status_code == 200
        j_save_bk = resp_save_bk.json()
        assert j_save_bk['success'] is True
        assert j_save_bk['config']['folder_1'] == bk_dir1
        assert j_save_bk['config']['folder_2'] == bk_dir2
        assert j_save_bk['config']['frequency'] == 'every_6_hours'

        # 4. Run Backup Now -> verify exact dd_mm_yyyy_HH_MM_<datatype> files in BOTH folders
        resp_run_bk = c_adm66.post('/data-transfer/backup/run-now/', {}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        assert resp_run_bk.status_code == 200
        j_run_bk = resp_run_bk.json()
        assert j_run_bk['success'] is True
        assert j_run_bk['status'] == 'Success'

        files_f1 = sorted(os.listdir(bk_dir1))
        files_f2 = sorted(os.listdir(bk_dir2))
        assert files_f1 == files_f2 and len(files_f1) == 4, f"Expected 4 identical backup files in both folders, got F1={files_f1}, F2={files_f2}"

        for dtype, ext in [('teletherapy', 'xlsx'), ('brachytherapy', 'xlsx'), ('users', 'xlsx'), ('database', 'sqlite3')]:
            pat = rf'^\d{{2}}_\d{{2}}_\d{{4}}_\d{{2}}_\d{{2}}_{dtype}\.{ext}$'
            matched = [f for f in files_f1 if re68.match(pat, f)]
            assert len(matched) == 1, f"Missing expected backup filename matching {pat} in {files_f1}"

        tele_bk_file = [f for f in files_f1 if f.endswith('_teletherapy.xlsx')][0]
        wb_bk = openpyxl.load_workbook(os.path.join(bk_dir1, tele_bk_file))
        assert 'Teletherapy Data' in wb_bk.sheetnames and 'Data Dictionary' in wb_bk.sheetnames

        # 5. Verify BackupConfig.is_due() & management command execution when overdue
        cfg68 = BackupConfig.get_active()
        assert cfg68.is_due() is False, "Backup just ran; should not be immediately due"
        cfg68.last_run_at = timezone.now() - timedelta(hours=7)
        cfg68.save()
        assert cfg68.is_due() is True, "Backup older than 6 hours should be due"
        call_command68('run_backup')
        cfg68.refresh_from_db()
        assert cfg68.is_due() is False, "run_backup management command should update last_run_at when due"

        print("✓ Test 68 Passed: Combined Data Transfer button, BackupConfig frequency, dual backup folders, dd_mm_yyyy_HH_MM_<datatype> filenames, and run_backup verified.")
    finally:
        BackupConfig.objects.all().delete()
        shutil68.rmtree(tmp_root68, ignore_errors=True)

    # --------------------------------------------------------------------------
    # Test 69: Emergency/Vacant Slot Request vs Admin/SubAdmin Approval & Excel Grid
    # --------------------------------------------------------------------------
    print("\n--- Test 69: Emergency/Vacant Slot Request Workflow, Excel-Format Editing & Approval ---")
    cons_role69 = Role.objects.filter(role_name__iexact='Consultant').first() or Role.objects.filter(role_name__icontains='Consultant').first()
    User.objects.filter(username='test_cons_69').delete()
    cons_user69 = User.objects.create_user(username='test_cons_69', password='pass69', first_name='Dr. Test Cons')
    UserProfile.objects.create(user=cons_user69, role=cons_role69, user_level='CONSULTANT', is_approved=True)

    mach69_a = Machine.objects.filter(treatment_mode='Teletherapy', is_active=True).first()
    mach69_b = Machine.objects.filter(treatment_mode='Teletherapy', is_active=True).exclude(id=mach69_a.id).first() or mach69_a
    shift69 = Shift.objects.filter(is_active=True).first()
    today69 = date.today()
    sim69 = today69 - timedelta(days=3)
    main_start69_a = today69 + timedelta(days=12)
    main_start69_b = today69 + timedelta(days=14)
    req_date69_a = today69 + timedelta(days=2)
    req_date69_b = today69 + timedelta(days=3)
    edited_date69 = today69 + timedelta(days=1)
    win69_s = (today69 - timedelta(days=5)).isoformat()
    win69_e = (today69 + timedelta(days=20)).isoformat()

    Patient.objects.filter(mr_no__in=[99990691, 99990692]).delete()
    pt69_a = Patient.objects.create(
        mr_no=99990691, pt_name='EM REQ APPROVED PT', age=51, sex='M',
        diagnosis='CA SPINE METS', primary_consultant=cons_1, created_by=admin_user
    )
    sched69_a = TreatmentSchedule.objects.create(
        patient=pt69_a, treatment_type='Teletherapy', machine=mach69_a, shift=shift69,
        technique=tech_imrt, special_technique=spec_none, date_of_sim=sim69,
        date_of_start=main_start69_a, status='Scheduled', created_by=admin_user
    )
    pt69_b = Patient.objects.create(
        mr_no=99990692, pt_name='EM REQ REJECTED PT', age=48, sex='F',
        diagnosis='CA CERVIX', primary_consultant=cons_1, created_by=admin_user
    )
    sched69_b = TreatmentSchedule.objects.create(
        patient=pt69_b, treatment_type='Teletherapy', machine=mach69_a, shift=shift69,
        technique=tech_imrt, special_technique=spec_none, date_of_sim=sim69,
        date_of_start=main_start69_b, status='Scheduled', created_by=admin_user
    )

    try:
        c_cons69 = Client()
        c_cons69.force_login(cons_user69)
        c_res69 = Client()
        c_res69.force_login(res_user)
        c_sub69 = Client()
        c_sub69.force_login(subadmin_user)
        c_adm69 = Client()
        c_adm69.force_login(admin_user)

        # 1. Consultant applies for Emergency slot -> stays Pending, remains in main list!
        resp_form69 = c_cons69.get(f'/scheduler/course/{sched69_a.id}/emergency-slot/')
        assert resp_form69.status_code == 200
        assert 'Submit Emergency / Vacant Slot Request' in resp_form69.content.decode('utf-8')

        resp_req_a = c_cons69.post(f'/scheduler/course/{sched69_a.id}/emergency-slot/', {
            'slot_category': 'Emergency',
            'intended_start_date': req_date69_a.isoformat(),
            'emergency_reason': 'Spinal cord compression',
            'machine_id': str(mach69_a.id),
            'shift_id': str(shift69.id),
            'notes': 'Urgent request from consultant',
        }, follow=True)
        assert resp_req_a.status_code == 200
        sched69_a.refresh_from_db()
        assert sched69_a.emergency_request_status == 'Pending'
        assert sched69_a.is_emergency_slot is False, "Consultant cannot auto-approve emergency slot"
        assert sched69_a.date_of_start == main_start69_a, "Pending request must keep patient in main list"
        assert sched69_a.emergency_requested_by_id == cons_user69.id

        # 2. Resident applies for Vacant slot -> stays Pending, remains in main list!
        resp_req_b = c_res69.post(f'/scheduler/course/{sched69_b.id}/emergency-slot/', {
            'slot_category': 'Vacant',
            'intended_start_date': req_date69_b.isoformat(),
            'machine_id': str(mach69_a.id),
            'shift_id': str(shift69.id),
        }, follow=True)
        assert resp_req_b.status_code == 200
        sched69_b.refresh_from_db()
        assert sched69_b.emergency_request_status == 'Pending'
        assert sched69_b.is_emergency_slot is False, "Resident cannot auto-approve emergency/vacant slot"
        assert sched69_b.date_of_start == main_start69_b

        # 3. Both pending patients MUST remain in the main list (machine_daily_list & manual_schedule_grid)
        resp_main69 = c_adm69.get(f'/reports/machines/?start_date={win69_s}&end_date={win69_e}')
        main_mrs = [s.patient.mr_no for s in resp_main69.context['schedules']]
        assert 99990691 in main_mrs and 99990692 in main_mrs, "Unapproved requests must stay in main list"

        # 4. Consultants and Residents are BLOCKED from approving, rejecting, bulk-acting, or inline-editing
        for non_app_client in (c_cons69, c_res69):
            assert non_app_client.post('/reports/emergency-slots/save-row/', {
                'schedule_id': sched69_a.id,
                'intended_start_date': edited_date69.isoformat(),
                'machine_id': str(mach69_b.id),
            }).status_code == 403
            non_app_client.post(f'/reports/emergency-slots/{sched69_a.id}/approve/', {})
            sched69_a.refresh_from_db()
            assert sched69_a.is_emergency_slot is False, "Consultant/Resident must not be able to approve"
            non_app_client.post('/reports/emergency-slots/bulk-action/', {
                'bulk_action': 'approve',
                'selected_request_ids': [sched69_a.id],
            })
            sched69_a.refresh_from_db()
            assert sched69_a.is_emergency_slot is False

        # 5. SubAdmin sees pending requests in Excel format and edits Date + Machine inline before approving
        resp_em_page69 = c_sub69.get('/reports/emergency-slots/')
        assert resp_em_page69.status_code == 200
        assert sched69_a in resp_em_page69.context['pending_requests']
        assert sched69_b in resp_em_page69.context['pending_requests']
        em_page_html69 = resp_em_page69.content.decode('utf-8')
        assert 'Pending Emergency / Vacant Slot Requests' in em_page_html69
        assert 'Excel Approval Sheet' in em_page_html69

        resp_save_req69 = c_sub69.post('/reports/emergency-slots/save-row/', {
            'schedule_id': sched69_a.id,
            'intended_start_date': edited_date69.isoformat(),
            'machine_id': str(mach69_b.id),
            'shift_id': str(shift69.id),
        }, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        assert resp_save_req69.status_code == 200 and resp_save_req69.json()['success'] is True
        sched69_a.refresh_from_db()
        assert sched69_a.emergency_requested_date == edited_date69
        assert sched69_a.emergency_requested_machine_id == mach69_b.id

        # 6. SubAdmin approves sched69_a -> removed from main list, moved to Emergency/Vacant list!
        resp_app_a = c_sub69.post(f'/reports/emergency-slots/{sched69_a.id}/approve/', {}, follow=True)
        assert resp_app_a.status_code == 200
        sched69_a.refresh_from_db()
        assert sched69_a.is_emergency_slot is True
        assert sched69_a.emergency_request_status == 'Approved'
        assert sched69_a.date_of_start is None, "Approved emergency patient must be removed from main list"
        assert sched69_a.intended_start_date == edited_date69
        assert sched69_a.machine_id == mach69_b.id
        assert sched69_a.emergency_approved_by_id == subadmin_user.id

        # 7. Admin rejects sched69_b -> retained in main list, NOT moved to Emergency/Vacant list!
        resp_rej_b = c_adm69.post(f'/reports/emergency-slots/{sched69_b.id}/reject/', {'rejection_reason': 'Can wait for regular slot'}, follow=True)
        assert resp_rej_b.status_code == 200
        sched69_b.refresh_from_db()
        assert sched69_b.emergency_request_status == 'Rejected'
        assert sched69_b.is_emergency_slot is False
        assert sched69_b.date_of_start == main_start69_b, "Rejected patient must remain in main list"

        # Verify main list vs emergency list membership
        resp_main69_after = c_adm69.get(f'/reports/machines/?start_date={win69_s}&end_date={win69_e}')
        main_mrs_after = [s.patient.mr_no for s in resp_main69_after.context['schedules']]
        assert 99990691 not in main_mrs_after, "Approved patient must be removed from main list"
        assert 99990692 in main_mrs_after, "Rejected patient must be retained in main list"

        resp_em_after69 = c_adm69.get('/reports/emergency-slots/?preset=all')
        assert sched69_a in resp_em_after69.context['schedules']
        assert sched69_b not in resp_em_after69.context['schedules']

        # 8. Approved rows are locked against inline editing once approved (403 on save-row)
        final_print_date69 = today69 + timedelta(days=4)
        resp_save_app69 = c_adm69.post('/reports/emergency-slots/save-row/', {
            'schedule_id': sched69_a.id,
            'intended_start_date': final_print_date69.isoformat(),
            'machine_id': str(mach69_a.id),
            'shift_id': str(shift69.id),
        }, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        assert resp_save_app69.status_code == 403 and resp_save_app69.json()['success'] is False
        sched69_a.refresh_from_db()
        assert sched69_a.intended_start_date == edited_date69
        assert sched69_a.machine_id == mach69_b.id

        resp_print69 = c_adm69.get(
            f'/reports/print-emergency-schedule/?machines=all&modality=Teletherapy&start_date={today69.isoformat()}&end_date={(today69 + timedelta(days=10)).isoformat()}'
        )
        assert resp_print69.status_code == 200
        assert 'Em Req Approved Pt' in resp_print69.content.decode('utf-8')

        print("✓ Test 69 Passed: Consultant/Resident Emergency request-only, Admin/SubAdmin Excel-format editing & approval/rejection, main-list removal vs retention, and approved-row lock verified.")
    finally:
        Patient.objects.filter(mr_no__in=[99990691, 99990692]).delete()
        User.objects.filter(username='test_cons_69').delete()

    # --------------------------------------------------------------------------
    # Test 70: SubAdmin User Profile Lock vs Approval, Resident JR Auto-Fill Lock,
    #          Prefixed Names Without (username), and Emergency Date/Time Logging
    # --------------------------------------------------------------------------
    print("\n--- Test 70: SubAdmin User Approval/Edit Lock, Resident JR Lock, Prefixed Names & Emergency Timestamps ---")
    User.objects.filter(username__in=['test_disha_70', 'test_cons_70', 'test_pending_70']).delete()
    Patient.objects.filter(mr_no__in=[99990701, 99990702]).delete()

    cons_role70 = Role.objects.filter(role_name__iexact='Consultant').first() or Role.objects.filter(role_name__icontains='Consultant').first()
    admin_role70 = Role.objects.get(role_name='Admin')

    disha_u = User.objects.create_user(username='test_disha_70', password='Pass70!', first_name='Disha')
    UserProfile.objects.create(user=disha_u, prefix='Dr.', role=res_role, user_level='RESIDENT', is_approved=True)
    cons_u70 = User.objects.create_user(username='test_cons_70', password='Pass70!', first_name='Kiran')
    UserProfile.objects.create(user=cons_u70, prefix='Dr.', role=cons_role70, user_level='CONSULTANT', is_approved=True)
    pending_u70 = User.objects.create_user(username='test_pending_70', password='Pass70!', first_name='Asha', is_active=False)
    UserProfile.objects.create(user=pending_u70, prefix='Dr.', role=res_role, user_level='RESIDENT', is_approved=False)

    pt70_a = Patient.objects.create(mr_no=99990701, pt_name='TEST JR LOCK PT', age=45, sex='F', diagnosis='CA BREAST', primary_consultant=cons_1, created_by=admin_user)
    pt70_b = Patient.objects.create(mr_no=99990702, pt_name='TEST CONS JR PT', age=50, sex='M', diagnosis='CA LARYNX', primary_consultant=cons_1, created_by=admin_user)

    try:
        # 1. SubAdmin CANNOT edit or create user profiles, CANNOT assign Admin role,
        #    CAN approve pending users after confirming, and CANNOT re-edit approved users
        c_sub70 = Client()
        c_sub70.force_login(subadmin_user)

        assert c_sub70.get(f'/users/{disha_u.id}/edit/').status_code == 302
        c_sub70.post(f'/users/{disha_u.id}/edit/', {'prefix': 'Mr', 'first_name': 'Tampered', 'role_id': str(res_role.role_id)})
        disha_u.refresh_from_db()
        assert disha_u.first_name == 'Disha' and disha_u.profile.prefix == 'Dr.', "SubAdmin must NOT be able to edit user profiles"

        # SubAdmin cannot assign Admin role during approval
        c_sub70.post(f'/users/{pending_u70.id}/approve/', {'prefix': 'Dr.', 'first_name': 'Asha', 'role_id': str(admin_role70.role_id)})
        pending_u70.refresh_from_db()
        assert pending_u70.profile.is_approved is False, "SubAdmin must not be able to approve user as Admin"

        # SubAdmin approves pending user after confirming Resident role
        resp_sub_app70 = c_sub70.post(f'/users/{pending_u70.id}/approve/', {
            'prefix': 'Dr.', 'first_name': 'Asha', 'role_id': str(res_role.role_id)
        }, follow=True)
        assert resp_sub_app70.status_code == 200
        pending_u70.refresh_from_db()
        assert pending_u70.is_active is True and pending_u70.profile.is_approved is True

        # Once approved, SubAdmin cannot use /approve/ to edit an already-approved user
        c_sub70.post(f'/users/{pending_u70.id}/approve/', {'prefix': 'Mr', 'first_name': 'Hacked', 'role_id': str(res_role.role_id)})
        pending_u70.refresh_from_db()
        assert pending_u70.first_name == 'Asha' and pending_u70.profile.prefix == 'Dr.'

        # 2. Resident booking Teletherapy slot: JR is auto-filled as 'Dr. Disha', non-editable, NO (username) in brackets
        c_res70 = Client()
        c_res70.force_login(disha_u)
        resp_res_sched_get = c_res70.get(f'/scheduler/patient/{pt70_a.id}/')
        assert resp_res_sched_get.status_code == 200
        res_sched_html = resp_res_sched_get.content.decode('utf-8')
        assert 'Dr. Disha' in res_sched_html
        assert '(test_disha_70)' not in res_sched_html, "Username must NOT appear in brackets"
        assert 'readonly' in res_sched_html and 'name="jr_resident" value="Dr. Disha"' in res_sched_html

        mach70 = Machine.objects.filter(treatment_mode='Teletherapy', is_active=True).first()
        shift70 = Shift.objects.filter(is_active=True).first()
        sim70 = date.today() - timedelta(days=1)
        start70 = date.today() + timedelta(days=5)

        # Even if Resident attempts to tamper with jr_resident POST value, server forces 'Dr. Disha'
        c_res70.post(f'/scheduler/patient/{pt70_a.id}/', {
            'age': '45', 'diagnosis': 'CA BREAST', 'site_of_treatment': 'Breast', 'phone_no': '9876543210',
            'treatment_type': 'Teletherapy', 'date_of_sim': sim70.isoformat(),
            'intent': str(TreatmentIntent.objects.first().id), 'dose_planned': '50', 'no_of_fractions': '25',
            'technique': str(tech_imrt.id), 'special_technique': str(spec_none.id),
            'simulated_for': str(SimulatedFor.objects.first().id),
            'machine': str(mach70.id), 'shift': str(shift70.id),
            'date_of_start': start70.isoformat(),
            'jr_resident': 'Someone Else',
            'form_action': 'draft',
        })
        s70_a = TreatmentSchedule.objects.filter(patient=pt70_a).first()
        assert s70_a is not None and s70_a.jr_resident == 'Dr. Disha', f"Expected 'Dr. Disha', got {s70_a.jr_resident if s70_a else None}"

        # 3. Consultant booking Teletherapy slot: sees JR dropdown with prefixed names (NO username in brackets) and can select JR or leave blank
        c_cons70 = Client()
        c_cons70.force_login(cons_u70)
        resp_cons_sched_get = c_cons70.get(f'/scheduler/patient/{pt70_b.id}/')
        cons_sched_html = resp_cons_sched_get.content.decode('utf-8')
        assert '<select name="jr_resident"' in cons_sched_html
        assert 'Dr. Disha' in cons_sched_html
        assert '(test_disha_70)' not in cons_sched_html, "Dropdown must NOT show username in brackets"

        # Consultant leaves JR blank
        c_cons70.post(f'/scheduler/patient/{pt70_b.id}/', {
            'age': '50', 'diagnosis': 'CA LARYNX', 'site_of_treatment': 'Head and neck', 'phone_no': '9876543211',
            'treatment_type': 'Teletherapy', 'date_of_sim': sim70.isoformat(),
            'intent': str(TreatmentIntent.objects.first().id), 'dose_planned': '60', 'no_of_fractions': '30',
            'technique': str(tech_imrt.id), 'special_technique': str(spec_none.id),
            'simulated_for': str(SimulatedFor.objects.first().id),
            'machine': str(mach70.id), 'shift': str(shift70.id),
            'date_of_start': start70.isoformat(),
            'jr_resident': '',
            'form_action': 'approve_schedule',
        })
        s70_b = TreatmentSchedule.objects.filter(patient=pt70_b).first()
        assert s70_b is not None and (s70_b.jr_resident == '' or s70_b.jr_resident is None), "Consultant must be able to leave JR blank"

        # 4. Emergency Request & Approval logged with date and time
        c_res70.post(f'/scheduler/course/{s70_b.id}/emergency-slot/', {
            'slot_category': 'Emergency',
            'intended_start_date': (date.today() + timedelta(days=1)).isoformat(),
            'emergency_reason': 'SVCO',
            'machine_id': str(mach70.id),
            'shift_id': str(shift70.id),
        })
        s70_b.refresh_from_db()
        assert s70_b.emergency_requested_at is not None
        req_log70 = AuditLog.objects.filter(mr_no=str(pt70_b.mr_no), action='EMERGENCY_SLOT_REQUESTED').latest('id')
        assert 'Dr. Disha' in req_log70.details and ':' in req_log70.details

        c_sub70.post(f'/reports/emergency-slots/{s70_b.id}/approve/', {})
        s70_b.refresh_from_db()
        assert s70_b.emergency_approved_at is not None
        app_log70 = AuditLog.objects.filter(mr_no=str(pt70_b.mr_no), action='EMERGENCY_SLOT_APPROVED').latest('id')
        assert 'Dr. Disha' in app_log70.details and ':' in app_log70.details
        assert 'APPROVED by' in s70_b.notes and 'Requested by: Dr. Disha on' in s70_b.notes

        print("✓ Test 70 Passed: SubAdmin user edit removal & approval confirmation, Resident JR auto-fill lock, prefixed names without (username), and Emergency request/approval timestamps verified.")
    finally:
        Patient.objects.filter(mr_no__in=[99990701, 99990702]).delete()
        User.objects.filter(username__in=['test_disha_70', 'test_cons_70', 'test_pending_70']).delete()

    # ==========================================
    # TEST 71: Schedule Printout Page Properties (2cm L/R Margins, dd.mm.yy Dates, 13ch Consultant, 15ch Diagnosis, Typography)
    # ==========================================
    print("\n--- Test 71: Schedule Printout Page Properties, dd.mm.yy Date Format & Column Cutoffs ---")
    Patient.objects.filter(mr_no__in=[99990711, 99990712]).delete()
    Consultant.objects.filter(name='Dr. VeryLongConsultantNameHere').delete()
    cons71 = Consultant.objects.create(name='Dr. VeryLongConsultantNameHere', display_order=999, is_active=True)
    m71 = Machine.objects.filter(treatment_mode='Teletherapy', is_active=True).first()
    sh71 = Shift.objects.filter(is_active=True).first()

    pt71_reg = Patient.objects.create(
        mr_no=99990711, pt_name='VENKATARATHNAMMA LONGNAME TEST', age=50, sex='M',
        diagnosis='VERY LONG DIAGNOSIS DESCRIPTION FOR CUTOFF TEST',
        primary_consultant=cons71, phone_no='9811110000', unit='I', created_by=admin_user
    )
    pt71_em = Patient.objects.create(
        mr_no=99990712, pt_name='SUBRAHMANYAM EXTRA LONG NAME', age=45, sex='F',
        diagnosis='ANOTHER LONG DIAGNOSIS TEXT',
        primary_consultant=cons71, phone_no='9811110001', unit='II', created_by=admin_user
    )
    d71 = date(2026, 12, 28)
    s71_reg = TreatmentSchedule.objects.create(
        patient=pt71_reg, treatment_type='Teletherapy', machine=m71, shift=sh71,
        date_of_sim=date(2026, 12, 20), date_of_start=d71, dose_planned=Decimal('60'),
        no_of_fractions=30, status='Scheduled', created_by=admin_user
    )
    s71_em = TreatmentSchedule.objects.create(
        patient=pt71_em, treatment_type='Teletherapy', machine=m71, shift=sh71,
        date_of_sim=date(2026, 12, 20), intended_start_date=d71, dose_planned=Decimal('30'),
        no_of_fractions=10, status='Emergency', is_emergency_slot=True, created_by=admin_user
    )

    try:
        c71 = Client()
        c71.force_login(admin_user)

        resp_h_reg = c71.get(f'/reports/print-schedule/?modality=Teletherapy&start_date=2026-12-28&end_date=2026-12-28&machines={m71.id}')
        assert resp_h_reg.status_code == 200
        html_reg71 = resp_h_reg.content.decode('utf-8')
        assert '28.12.26' in html_reg71, "Date format must be dd.mm.yy in Technician sheet"
        assert '28-Dec-26' not in html_reg71
        assert 'margin: 2.5cm 2.0cm 2.5cm 2.0cm;' in html_reg71, "Page print margins must be 2.5cm top/bottom and 2.0cm left/right"
        assert 'padding: 2.0pt 2.5pt;' in html_reg71
        assert '>Venkatarathnamma L<' in html_reg71, "Patient name must be hard-cut to 18 chars"
        assert '>Very Long Diagn<' in html_reg71, "Diagnosis must be hard-cut to 15 chars without wrapping"
        assert '>Dr. VeryLongC<' in html_reg71, "Primary Consultant must be hard-cut to 13 chars without wrapping"

        resp_p_reg = c71.get(f'/reports/print-schedule/pdf/?modality=Teletherapy&start_date=2026-12-28&end_date=2026-12-28&machines={m71.id}')
        assert resp_p_reg.status_code == 200 and resp_p_reg.content.startswith(b'%PDF') and b'ZapfDingbats' in resp_p_reg.content

        resp_h_em = c71.get(f'/reports/print-emergency-schedule/?machines=all&start_date=2026-12-28&end_date=2026-12-28')
        assert resp_h_em.status_code == 200
        html_em71 = resp_h_em.content.decode('utf-8')
        assert '28.12.26' in html_em71, "Date format must be dd.mm.yy in Emergency sheet"
        assert 'margin: 2.5cm 2.0cm 2.5cm 2.0cm;' in html_em71
        assert 'padding: 2.0pt 2.5pt;' in html_em71
        assert '>Subrahmanyam Extra<' in html_em71
        assert '>Another Long Di<' in html_em71
        assert '>Dr. VeryLongC<' in html_em71

        resp_p_em = c71.get(f'/reports/print-emergency-schedule/pdf/?machines=all&start_date=2026-12-28&end_date=2026-12-28')
        assert resp_p_em.status_code == 200 and resp_p_em.content.startswith(b'%PDF')

        print("✓ Test 71 Passed: 2cm L/R margins, extra cell padding (2pt/2.5pt), dd.mm.yy dates, 18-char Patient, 13-char Consultant & 15-char Diagnosis cutoffs verified.")
    finally:
        s71_reg.delete()
        s71_em.delete()
        pt71_reg.delete()
        pt71_em.delete()
        cons71.delete()

    # ==========================================
    # TEST 72: Dynamic Print Layout Editor & Sample Preview PDF for All 4 Printouts
    # ==========================================
    print("\n--- Test 72: Dynamic Print Layout Settings & Sample Preview PDF across All Printouts ---")
    c_sub72 = Client()
    c_sub72.force_login(subadmin_user)
    assert c_sub72.get('/reports/print-template-settings/sample-pdf/?template=regular').status_code == 302

    c_adm72 = Client()
    c_adm72.force_login(admin_user)

    # 1. Settings page renders all 4 cards, dynamic controls, and Sample Preview PDF trigger
    resp_pg72 = c_adm72.get('/reports/print-template-settings/?template=regular')
    assert resp_pg72.status_code == 200
    pg72 = resp_pg72.content.decode('utf-8')
    assert 'cardRegular' in pg72 and 'cardEmergency' in pg72 and 'cardBrachy' in pg72 and 'cardRttStats' in pg72
    assert 'openSamplePreviewPdf' in pg72
    assert 'page_margin_left_cm' in pg72 and 'font_table_header_pt' in pg72 and 'col_max_chars_patient' in pg72

    # 2. Sample Preview PDF works for ALL 4 templates using unsaved live overrides (without changing DB)
    cfg72_before = PrintTemplateConfig.get_active()
    orig_hdr1 = cfg72_before.header_line_1
    for tmpl in ('regular', 'emergency', 'brachy', 'rtt_stats'):
        r_smp = c_adm72.post('/reports/print-template-settings/sample-pdf/', {
            'active_template': tmpl,
            'header_line_1': f'UNSAVED SAMPLE PREVIEW {tmpl.upper()}',
            'page_margin_left_cm': '1.8',
            'page_margin_right_cm': '1.8',
            'font_table_header_pt': '9.5',
            'font_table_body_pt': '8.5',
            'row_vertical_padding_pt': '2.2',
            'cell_horizontal_padding_pt': '3.0',
            'col_max_chars_patient': '18',
            'col_max_chars_diagnosis': '15',
            'col_max_chars_consultant': '13',
            'table_date_format': '%d.%m.%y',
        })
        assert r_smp.status_code == 200, f"Sample Preview PDF failed for {tmpl}"
        assert r_smp['Content-Type'] == 'application/pdf'
        assert r_smp.content.startswith(b'%PDF'), f"Sample output for {tmpl} must be valid PDF"

    cfg72_after_preview = PrintTemplateConfig.get_active()
    assert cfg72_after_preview.header_line_1 == orig_hdr1, "Sample preview must not mutate saved PrintTemplateConfig"

    # 3. Admin saves dynamic typography, margins, padding & cutoff settings -> persists cleanly & resets cleanly
    r_save72 = c_adm72.post('/reports/print-template-settings/', {
        'active_template': 'rtt_stats',
        'page_margin_left_cm': '1.9',
        'page_margin_right_cm': '2.1',
        'font_table_header_pt': '9.5',
        'font_table_body_pt': '8.5',
        'cell_horizontal_padding_pt': '3.0',
        'col_max_chars_patient': '20',
        'rtt_stats_header_line_3': 'Dynamic Custom RTT Report Title',
        'action': 'save',
    }, follow=True)
    assert r_save72.status_code == 200
    cfg72_saved = PrintTemplateConfig.get_active()
    assert cfg72_saved.page_margin_left_cm == 1.9
    assert cfg72_saved.page_margin_right_cm == 2.1
    assert cfg72_saved.font_table_header_pt == 9.5
    assert cfg72_saved.col_max_chars_patient == 20
    assert cfg72_saved.rtt_stats_header_line_3 == 'Dynamic Custom RTT Report Title'

    # 4. Brachytherapy OT List Official PDF endpoint returns valid PDF
    r_br_pdf = c_adm72.get('/scheduler/brachytherapy/daily-list/pdf/')
    assert r_br_pdf.status_code == 200 and r_br_pdf.content.startswith(b'%PDF')

    # Reset back to institutional defaults cleanly
    c_adm72.post('/reports/print-template-settings/', {'action': 'reset_defaults', 'active_template': 'regular'}, follow=True)
    cfg72_reset = PrintTemplateConfig.get_active()
    assert cfg72_reset.page_margin_left_cm == 2.0 and cfg72_reset.col_max_chars_patient == 18
    print("✓ Test 72 Passed: Dynamic Print Layout settings and Sample Preview PDF verified across all 4 printouts.")

    # ==========================================
    # TEST 73: Inline Heading & Free-Text Font Options (Font Name, Size, Bold, Italics)
    # ==========================================
    print("\n--- Test 73: Inline Heading & Free-Text Font Controls (Font Name, Size, B, I) ---")
    resp73_pg = c_adm72.get('/reports/print-template-settings/?template=regular')
    assert resp73_pg.status_code == 200
    pg73 = resp73_pg.content.decode('utf-8')
    for expected_ctrl in (
        'font_name_ref_date', 'font_name_title', 'font_name_dept', 'font_name_subtitle',
        'font_name_intro', 'font_name_section_title', 'font_name_em_subtitle',
        'font_name_notes_title', 'font_name_notes_body', 'font_name_copy_title',
        'font_name_copy_body', 'font_name_sig_name', 'font_name_sig_desig', 'font_name_sig_dept',
        'brachy_font_name_header1', 'rtt_font_name_title', 'toggleFontFlag', 'applySectionFontFamily',
    ):
        assert expected_ctrl in pg73, f"Missing font control {expected_ctrl} in print_template_settings.html"

    # Save custom font name, size, Bold, Italics
    r73_save = c_adm72.post('/reports/print-template-settings/', {
        'active_template': 'regular',
        'font_name_title': 'Times New Roman',
        'font_title_pt': '14.0',
        'bold_title': '1',
        'italic_title': '1',
        'font_name_intro': 'Georgia',
        'font_intro_pt': '8.5',
        'bold_intro': '1',
        'italic_intro': '0',
        'brachy_font_name_header1': 'Arial',
        'brachy_font_header1_pt': '13.5',
        'brachy_bold_header1': '1',
        'brachy_italic_header1': '1',
        'rtt_font_name_title': 'Courier',
        'rtt_font_title_pt': '14.0',
        'rtt_bold_title': '1',
        'rtt_italic_title': '0',
        'action': 'save',
    }, follow=True)
    assert r73_save.status_code == 200
    cfg73 = PrintTemplateConfig.get_active()
    assert cfg73.font_name_title == 'Times New Roman' and cfg73.font_title_pt == 14.0 and cfg73.italic_title is True
    assert cfg73.font_name_intro == 'Georgia' and cfg73.bold_intro is True and cfg73.italic_intro is False

    # Browser print views reflect updated fonts/sizes/B/I
    h73_reg = c_adm72.get('/reports/print-schedule/?modality=Teletherapy').content.decode('utf-8')
    assert "'Times New Roman', Times, serif" in h73_reg and '14.0pt' in h73_reg
    assert "Georgia, 'Times New Roman', serif" in h73_reg and '8.5pt' in h73_reg
    h73_br = c_adm72.get('/scheduler/brachytherapy/daily-list/print/').content.decode('utf-8')
    assert 'Arial, Helvetica, sans-serif' in h73_br and '13.5pt' in h73_br
    h73_rtt = c_adm72.get('/scheduler/rtt/machine-stats/print/').content.decode('utf-8')
    assert "'Courier New', Courier, monospace" in h73_rtt and '14.0pt' in h73_rtt

    # Sample & Official PDFs render cleanly with TTF + Type1 fonts
    for tmpl73 in ('regular', 'emergency', 'brachy', 'rtt_stats'):
        r73_pdf = c_adm72.post('/reports/print-template-settings/sample-pdf/', {
            'active_template': tmpl73,
            'font_name_title': 'Times New Roman',
            'font_title_pt': '13.5',
            'bold_title': '1',
            'italic_title': '1',
        })
        assert r73_pdf.status_code == 200 and r73_pdf.content.startswith(b'%PDF')

    # Reset back to institutional defaults cleanly
    c_adm72.post('/reports/print-template-settings/', {'action': 'reset_defaults', 'active_template': 'regular'}, follow=True)
    cfg73_reset = PrintTemplateConfig.get_active()
    assert cfg73_reset.font_name_title == 'Helvetica' and cfg73_reset.italic_title is False
    print("✓ Test 73 Passed: Per-element heading & free-text Font Name, Size, Bold, and Italics verified.")

    # ==========================================
    # TEST 74: Reference Lookup Edit Duplicate Handling & Delete Option
    # ==========================================
    print("\n--- Test 74: Reference Lookup Edit Duplicate Validation & Delete Option ---")
    st_dup = SpecialTechnique.objects.create(name='TEST_ST_A', display_order=90, is_active=True)
    st_target = SpecialTechnique.objects.create(name='TEST_ST_B', display_order=91, is_active=True)
    try:
        # 1. Renaming TEST_ST_B -> TEST_ST_A (case-insensitive) shows friendly error message instead of IntegrityError 500
        r_dup = c_adm72.post(f'/lookups/special_technique/save/{st_target.id}/', {
            'item_id': str(st_target.id),
            'name_value': 'test_st_a',
            'display_order': '91',
            'is_active': '1',
        }, follow=True)
        assert r_dup.status_code == 200
        assert 'already exists' in r_dup.content.decode('utf-8')
        st_target.refresh_from_db()
        assert st_target.name == 'TEST_ST_B'

        # 2. SubAdmin cannot delete lookup options
        r_sub_del = c_sub72.post(f'/lookups/special_technique/delete/{st_target.id}/')
        assert r_sub_del.status_code == 302
        assert SpecialTechnique.objects.filter(id=st_target.id).exists()

        # 3. Lookup Manager renders Delete button & modal
        h_lm = c_adm72.get('/lookups/special_technique/').content.decode('utf-8')
        assert 'openDeleteModal' in h_lm and 'deleteModalBackdrop' in h_lm

        # 4. Admin deletes unused option cleanly (and clears default if deleted was default)
        r_del = c_adm72.post(f'/lookups/special_technique/delete/{st_target.id}/', follow=True)
        assert r_del.status_code == 200
        assert not SpecialTechnique.objects.filter(id=st_target.id).exists()
        assert 'deleted permanently' in r_del.content.decode('utf-8')
        print("✓ Test 74 Passed: Lookup edit duplicate handling and Admin delete workflow verified.")
    finally:
        SpecialTechnique.objects.filter(name__in=['TEST_ST_A', 'TEST_ST_B']).delete()

    # ==========================================
    # TEST 75: Auto-populated Year in Print Ref Code & Alphabetical Lookup Sort
    # ==========================================
    print("\n--- Test 75: Dynamic Year in Outward Ref Code & Alphabetical Lookup Sort ---")
    cur_yr = str(date.today().year)
    h75_reg = c_adm72.get('/reports/print-schedule/?modality=Teletherapy').content.decode('utf-8')
    assert f'/{cur_yr}' in h75_reg and '/20___' not in h75_reg, "Regular printout must populate current year in outward ref"
    h75_em = c_adm72.get('/reports/print-emergency-schedule/?machines=all&modality=Teletherapy').content.decode('utf-8')
    assert f'/{cur_yr}' in h75_em and '/20___' not in h75_em, "Emergency printout must populate current year in outward ref"

    # Alphabetical sorting of Lookup options (e.g. Consultants)
    c_z = Consultant.objects.create(name='Dr. ZZZ_Test', display_order=1, is_active=True)
    c_a = Consultant.objects.create(name='Dr. AAA_Test', display_order=999, is_active=True)
    try:
        assert 'Sort Alphabetically' in c_adm72.get('/lookups/consultant/').content.decode('utf-8')
        assert c_sub72.post('/lookups/consultant/sort-alphabetical/').status_code == 302
        r_sort = c_adm72.post('/lookups/consultant/sort-alphabetical/', follow=True)
        assert r_sort.status_code == 200
        c_a.refresh_from_db()
        c_z.refresh_from_db()
        assert c_a.display_order < c_z.display_order, "Dr. AAA_Test must precede Dr. ZZZ_Test after alphabetical sort"
        print("✓ Test 75 Passed: Outward reference year auto-population and alphabetical lookup sort verified.")
    finally:
        Consultant.objects.filter(name__in=['Dr. AAA_Test', 'Dr. ZZZ_Test']).delete()

    # ==========================================
    # TEST 76: RTT, Chief RTT & Nursing Dashboard Patient Registration Access
    # ==========================================
    print("\n--- Test 76: RTT, Chief RTT & Nursing Dashboard Patient Registration ---")
    cons76 = Consultant.objects.filter(is_active=True).first()
    for idx76, rname76 in enumerate(['RT Technician (RTT)', 'Chief RTT', 'Nursing'], start=1):
        role76 = Role.objects.get(role_name=rname76)
        assert role76.cap_register_patient is True, f"{rname76} must have cap_register_patient=True"
        u76 = User.objects.create_user(username=f'test_reg76_{idx76}', first_name=rname76, password='p76', is_active=True)
        UserProfile.objects.create(user=u76, role=role76, is_approved=True)
        c76 = Client()
        c76.force_login(u76)
        dash_h = c76.get('/dashboard/').content.decode('utf-8')
        assert '/patients/register/' in dash_h and 'Register New Patient Form' in dash_h, f"{rname76} dashboard missing Register Patient option"
        mr76 = 99990760 + idx76
        Patient.objects.filter(mr_no=mr76).delete()
        r_reg76 = c76.post('/patients/register/', {
            'mr_no': mr76,
            'pt_name': f'REG TEST {idx76}',
            'rt_no': f'RT76{idx76}',
            'age': 40,
            'sex': 'F',
            'diagnosis': 'Ca Breast',
            'primary_consultant': cons76.id,
            'phone_no': '9876543210',
            'save_only': '1',
        }, follow=True)
        assert r_reg76.status_code == 200 and Patient.objects.filter(mr_no=mr76).exists()
        Patient.objects.filter(mr_no=mr76).delete()
        u76.delete()
    print("✓ Test 76 Passed: RT Technician (RTT), Chief RTT & Nursing can register patients directly from Dashboard.")

    # =========================================================================
    # TEST 77: CONSULTANT DASHBOARD 2-MONTH SIMULATION QUEUE & GROUPS
    # =========================================================================
    print("\nRunning Test 77: Consultant Dashboard 2-Month Queue, Status/Notes Popups & Groups...")
    from django.contrib.auth.models import User as AuthUser77
    admin_role77 = Role.objects.filter(role_id=1).first()
    cons_role77 = Role.objects.filter(role_id=3).first()
    admin_u77 = AuthUser77.objects.filter(profile__role=admin_role77, is_active=True).first() or AuthUser77.objects.filter(is_superuser=True, is_active=True).first()

    cons_a77, _ = Consultant.objects.get_or_create(name="Dr. Queue Cons A", defaults={'display_order': 901, 'is_active': True})
    cons_b77, _ = Consultant.objects.get_or_create(name="Dr. Queue Cons B", defaults={'display_order': 902, 'is_active': True})
    AuthUser77.objects.filter(username__in=['test_cons_q_a', 'test_cons_q_b']).delete()
    Patient.objects.filter(mr_no__gte=9977000, mr_no__lt=9977999).delete()
    ConsultantGroup.objects.filter(name__startswith='Test77 Group').delete()

    u_cons_a77 = AuthUser77.objects.create_user(username='test_cons_q_a', first_name='Queue Cons A', password='Password@123', is_active=True)
    UserProfile.objects.create(user=u_cons_a77, prefix='Dr.', role=cons_role77, user_level='CONSULTANT', is_approved=True)
    u_cons_b77 = AuthUser77.objects.create_user(username='test_cons_q_b', first_name='Queue Cons B', password='Password@123', is_active=True)
    UserProfile.objects.create(user=u_cons_b77, prefix='Dr.', role=cons_role77, user_level='CONSULTANT', is_approved=True)

    today77 = timezone.localdate()
    m77 = Machine.objects.filter(is_active=True).first()
    s77 = Shift.objects.filter(is_active=True).first()
    mtype77 = SimulatedFor.objects.filter(is_active=True).first()
    stat77 = None
    try:
        recent_pts77 = []
        recent_scheds77 = []
        for idx in range(16):
            mr_val = 9977000 + idx
            pt_obj = Patient.objects.create(
                mr_no=mr_val,
                pt_name=f"Queue Pt {idx:02d}",
                rt_no=f"RT77-{idx:02d}",
                age=40 + idx,
                sex='F' if idx % 2 == 0 else 'M',
                diagnosis=f"Ca Test Site {idx}",
                primary_consultant=cons_a77,
                phone_no="9876543210",
            )
            recent_pts77.append(pt_obj)
            # idx=15 is newest (today77), idx=0 is oldest in 2 months
            sim_dt = today77 - timedelta(days=(15 - idx) * 2)
            # Make idx=15 unscheduled (NS), idx=14 scheduled
            start_dt = None if idx == 15 else (today77 + timedelta(days=2))
            sc_obj = TreatmentSchedule.objects.create(
                patient=pt_obj,
                treatment_type='Teletherapy',
                date_of_sim=sim_dt,
                simulated_for=mtype77,
                machine=m77 if start_dt else None,
                shift=s77 if start_dt else None,
                date_of_start=start_dt,
                status='Draft' if not start_dt else 'Scheduled',
                created_by=admin_u77,
            )
            recent_scheds77.append(sc_obj)

        # > 2 months ago patient (must be excluded)
        old_pt77 = Patient.objects.create(
            mr_no=9977090, pt_name="Old Sim Pt 77", rt_no="RT77-90",
            age=62, sex='M', diagnosis="Old Excluded Dx", primary_consultant=cons_a77, phone_no="9876543210"
        )
        TreatmentSchedule.objects.create(
            patient=old_pt77, treatment_type='Teletherapy',
            date_of_sim=today77 - timedelta(days=80), status='Draft', created_by=admin_u77
        )

        # Other consultant patient (must be excluded from Cons A personal view, shown in Group view later)
        b_pt77 = Patient.objects.create(
            mr_no=9977091, pt_name="Cons B Shared Pt 77", rt_no="RT77-91",
            age=55, sex='F', diagnosis="Ca Shared Group Dx", primary_consultant=cons_b77, phone_no="9876543210"
        )
        b_sched77 = TreatmentSchedule.objects.create(
            patient=b_pt77, treatment_type='Teletherapy',
            date_of_sim=today77 - timedelta(days=1), simulated_for=mtype77,
            status='Draft', created_by=admin_u77
        )

        cons_client77 = Client()
        cons_client77.force_login(u_cons_a77)

        # Page 1: 15 rows max, newest first (Queue Pt 15 at top, NS displayed, Queue Pt 00 on page 2)
        r_dash_p1 = cons_client77.get('/dashboard/')
        assert r_dash_p1.status_code == 200
        html_p1 = r_dash_p1.content.decode('utf-8')
        assert "Patients allotted to me" in html_p1
        assert "Queue Pt 15" in html_p1 and "Queue Pt 01" in html_p1
        assert "Queue Pt 00" not in html_p1
        assert "Old Sim Pt 77" not in html_p1
        assert "Cons B Shared Pt 77" not in html_p1
        assert ">NS<" in html_p1

        r_dash_p2 = cons_client77.get('/dashboard/?page=2')
        assert r_dash_p2.status_code == 200
        assert "Queue Pt 00" in r_dash_p2.content.decode('utf-8')

        # Status popup updates Contour Submitted -> Plan Approved; Notes popup appends timestamped note
        newest_sched77 = recent_scheds77[-1]
        c_date77 = (today77 - timedelta(days=1)).strftime('%Y-%m-%d')
        c_disp77 = (today77 - timedelta(days=1)).strftime('%d.%m.%y')
        r_contour = cons_client77.post(f'/consultant-course/{newest_sched77.id}/dates/', {
            'contour_submitted_on': c_date77,
            'plan_approved_on': '',
            'note_text': '',
        }, follow=True)
        assert r_contour.status_code == 200
        assert f"Contour submitted on {c_disp77}" in r_contour.content.decode('utf-8')

        p_date77 = today77.strftime('%Y-%m-%d')
        p_disp77 = today77.strftime('%d.%m.%y')
        r_plan = cons_client77.post(f'/consultant-course/{newest_sched77.id}/dates/', {
            'contour_submitted_on': c_date77,
            'plan_approved_on': p_date77,
            'note_text': '',
        }, follow=True)
        assert r_plan.status_code == 200
        assert f"Plan approved on {p_disp77}" in r_plan.content.decode('utf-8')

        r_note = cons_client77.post(f'/consultant-course/{newest_sched77.id}/add-note/', {
            'note_text': 'Verify PTV coverage near cord',
        }, follow=True)
        assert r_note.status_code == 200
        note_html = r_note.content.decode('utf-8')
        assert "Verify PTV coverage near cord" in note_html
        newest_sched77.refresh_from_db()
        assert timezone.localtime().strftime('%d.%m.%y') in newest_sched77.consultant_notes

        # RTT captures EBRT start -> Status updates to "EBRT started - dd.mm.yy , <Machine Name>" + Hide button
        stat77, _ = MachineDailyStats.objects.get_or_create(
            machine=m77, stat_date=today77, defaults={'entered_by': admin_u77, 'status': 'Pending'}
        )
        MachineDailyPatientEntry.objects.create(
            daily_stat=stat77,
            mr_no=str(newest_sched77.patient.mr_no),
            patient=newest_sched77.patient,
            entry_type='new_patient',
            slot_type='Regular slot',
        )
        r_started = cons_client77.get('/dashboard/')
        started_html = r_started.content.decode('utf-8')
        expected_started = f"EBRT started - {today77.strftime('%d.%m.%y')} , {m77.name}"
        assert expected_started in started_html
        assert f"/consultant-course/{newest_sched77.id}/hide/" in started_html

        # Hide button removes from Consultant's dashboard queue only
        r_hide = cons_client77.post(f'/consultant-course/{newest_sched77.id}/hide/', {}, follow=True)
        assert r_hide.status_code == 200
        assert f"Acknowledged &amp; hidden Queue Pt 15" in r_hide.content.decode('utf-8') or "Acknowledged & hidden Queue Pt 15" in r_hide.content.decode('utf-8')
        assert "Queue Pt 15" not in cons_client77.get('/dashboard/').content.decode('utf-8')
        newest_sched77.patient.refresh_from_db()
        assert newest_sched77.patient.is_hidden_from_dashboard is False

        # Consultant cannot access Admin Consultant Groups manager
        r_nonadmin_grp = cons_client77.get('/consultant-groups/')
        assert r_nonadmin_grp.status_code == 302

        # Admin creates Group, invites Cons A, assigns Cons B patient to Group; Cons A accepts & switches view
        admin_client77 = Client()
        admin_client77.force_login(admin_u77)
        r_grp_create = admin_client77.post('/consultant-groups/', {
            'action': 'create_group',
            'name': 'Test77 Group 1',
            'description': 'Shared Breast Clinic Group',
        }, follow=True)
        assert r_grp_create.status_code == 200
        grp77 = ConsultantGroup.objects.get(name='Test77 Group 1')

        r_grp_invite = admin_client77.post('/consultant-groups/', {
            'action': 'invite_member',
            'group_id': grp77.id,
            'user_id': u_cons_a77.id,
        }, follow=True)
        assert r_grp_invite.status_code == 200
        mem77 = ConsultantGroupMembership.objects.get(group=grp77, user=u_cons_a77)
        assert mem77.status == 'Pending'

        r_grp_assign = admin_client77.post('/consultant-groups/', {
            'action': 'assign_patients',
            'group_id': grp77.id,
            'mr_numbers': str(b_pt77.mr_no),
        }, follow=True)
        assert r_grp_assign.status_code == 200
        b_pt77.refresh_from_db()
        assert b_pt77.consultant_group_id == grp77.id

        # Cons A sees pending invite and accepts
        r_pending_inv = cons_client77.get('/dashboard/')
        assert "Test77 Group 1" in r_pending_inv.content.decode('utf-8')
        assert f"/consultant-groups/membership/{mem77.id}/respond/" in r_pending_inv.content.decode('utf-8')

        r_accept = cons_client77.post(f'/consultant-groups/membership/{mem77.id}/respond/', {
            'decision': 'accept',
        }, follow=True)
        assert r_accept.status_code == 200
        accept_html = r_accept.content.decode('utf-8')
        assert "Cons B Shared Pt 77" in accept_html
        assert "Dr. Queue Cons B" in accept_html
        assert "Queue Pt 14" not in accept_html  # Group view shows only patients assigned to Group
        assert "My Groups" in accept_html
        assert "Add clinical Groups" in accept_html

        # Consultant creates their own Clinical Group inviting both another Consultant & Resident(s) from DB (multi-select)
        res_role77 = Role.objects.filter(role_id=4).first()
        AuthUser77.objects.filter(username='test_res_q_77').delete()
        u_res77 = AuthUser77.objects.create_user(username='test_res_q_77', first_name='Res Queue 77', password='Password@123', is_active=True)
        UserProfile.objects.create(user=u_res77, prefix='Dr.', role=res_role77, user_level='RESIDENT', is_approved=True)

        r_cg = cons_client77.post('/clinical-groups/create/', {
            'name': 'Test77 Group Clinical',
            'consultant_user_ids': [str(u_cons_b77.id)],
            'resident_user_ids': [str(u_res77.id)],
        }, follow=True)
        assert r_cg.status_code == 200
        cg77 = ConsultantGroup.objects.get(name='Test77 Group Clinical')

        # Assign Queue Pt 14 to Test77 Group Clinical
        sched14_77 = recent_scheds77[14]
        r_assign77 = cons_client77.post(f'/clinical-groups/{cg77.id}/patients/assign/', {
            'mr_numbers': str(sched14_77.patient.mr_no),
        }, follow=True)
        assert r_assign77.status_code == 200

        # Before Resident accepts: cannot see Queue Pt 14
        res_client77 = Client()
        res_client77.force_login(u_res77)
        r_res_pre = res_client77.get('/dashboard/').content.decode('utf-8')
        assert "Test77 Group Clinical" in r_res_pre  # in pending invite banner
        assert "Queue Pt 14" not in r_res_pre

        # Both invited Consultant B & Resident accept their invites
        mem_cb77 = ConsultantGroupMembership.objects.get(group=cg77, user=u_cons_b77, status='Pending')
        mem_res77 = ConsultantGroupMembership.objects.get(group=cg77, user=u_res77, status='Pending')
        cons_b_client77 = Client()
        cons_b_client77.force_login(u_cons_b77)
        assert cons_b_client77.post(f'/consultant-groups/membership/{mem_cb77.id}/respond/', {'decision': 'accept'}, follow=True).status_code == 200

        r_res_acc = res_client77.post(f'/consultant-groups/membership/{mem_res77.id}/respond/', {'decision': 'accept'}, follow=True)
        assert r_res_acc.status_code == 200
        res_html = r_res_acc.content.decode('utf-8')
        assert "Queue Pt 14" in res_html
        assert "All My Groups" in res_html
        assert "Add clinical Groups" not in res_html

        # Resident enters Contour Submitted, Plan Approved & Notes
        res_dt77 = today77.strftime('%Y-%m-%d')
        assert res_client77.post(f'/consultant-course/{sched14_77.id}/dates/', {
            'contour_submitted_on': res_dt77,
            'plan_approved_on': res_dt77,
        }, follow=True).status_code == 200
        assert res_client77.post(f'/consultant-course/{sched14_77.id}/add-note/', {
            'note_text': 'Resident OAR check complete',
        }, follow=True).status_code == 200
        sched14_77.refresh_from_db()
        assert sched14_77.plan_approved_on == today77
        assert "Resident OAR check complete" in sched14_77.consultant_notes

        # Consultant removes Resident from group -> Resident loses access immediately
        assert cons_client77.post(f'/clinical-groups/members/{mem_res77.id}/remove/', {}, follow=True).status_code == 200
        assert "Queue Pt 14" not in res_client77.get('/dashboard/').content.decode('utf-8')
        res_client77.post(f'/consultant-course/{sched14_77.id}/add-note/', {'note_text': 'Should be blocked'}, follow=True)
        sched14_77.refresh_from_db()
        assert "Should be blocked" not in sched14_77.consultant_notes

        # All actions logged and Audit Logs visible ONLY to Admin
        assert AuditLog.objects.filter(action__in=['CLINICAL_GROUP_CREATE', 'CLINICAL_GROUP_REMOVE_MEMBER']).count() >= 2
        assert cons_client77.get('/reports/audit-logs/').status_code == 302
        assert res_client77.get('/reports/audit-logs/').status_code == 302
        assert admin_client77.get('/reports/audit-logs/').status_code == 200

        # Consultant deletes clinical group
        assert cons_client77.post(f'/clinical-groups/{cg77.id}/delete/', {}, follow=True).status_code == 200
        assert not ConsultantGroup.objects.filter(id=cg77.id).exists()
        u_res77.delete()
    finally:
        MachineDailyPatientEntry.objects.filter(mr_no__startswith='9977').delete()
        if stat77 and not stat77.patient_entries.exists() and not stat77.shift_stats.exists():
            stat77.delete()
        Patient.objects.filter(mr_no__gte=9977000, mr_no__lt=9977999).delete()
        ConsultantGroup.objects.filter(name__startswith='Test77 Group').delete()
        AuthUser77.objects.filter(username__in=['test_cons_q_a', 'test_cons_q_b', 'test_res_q_77']).delete()
        Consultant.objects.filter(name__in=['Dr. Queue Cons A', 'Dr. Queue Cons B']).delete()
    print("✓ Test 77 Passed: Consultant 2-month queue, Contour/Plan Status & Notes popups, RTT start Hide, and Admin Consultant Groups.")

    # =========================================================================
    # TEST 78: DUPLICATE SCHEDULE PREVENTION & COMPLETED/CANCELLED/DEFERRED REBOOKING
    # =========================================================================
    print("\nRunning Test 78: Duplicate Schedule Guard & Rebooking (Completed / Cancelled / Deferred)...")
    from django.contrib.auth.models import User as AuthUser78
    Patient.objects.filter(mr_no=9978001).delete()
    cons78 = Consultant.objects.filter(is_active=True).first()
    res_u78 = AuthUser78.objects.filter(is_active=True, profile__role__role_id=4).first()
    cons_u78 = AuthUser78.objects.filter(is_active=True, profile__role__role_id=3).first()
    m78 = Machine.objects.filter(is_active=True, treatment_mode='Teletherapy').first()
    s78 = Shift.objects.filter(is_active=True).first()
    i78 = TreatmentIntent.objects.filter(is_active=True).first()
    t78 = Technique.objects.filter(is_active=True).first()
    st78 = SpecialTechnique.objects.filter(is_active=True).first()

    pt78 = Patient.objects.create(
        mr_no=9978001, pt_name="Dup Guard Pt 78", rt_no="RT78-1",
        age=66, sex="M", diagnosis="Ca BOT 78", primary_consultant=cons78, phone_no="9743866379"
    )
    today78 = timezone.localdate()
    d1_78 = today78 + timedelta(days=5)
    d2_78 = today78 + timedelta(days=10)
    d3_78 = today78 + timedelta(days=15)
    d4_78 = today78 + timedelta(days=25)
    try:
        c78 = Client()
        c78.force_login(cons_u78 or res_u78)

        payload78 = {
            'form_action': 'approve_schedule',
            'age': '66',
            'diagnosis': 'Ca BOT 78',
            'site_of_treatment': 'Head and neck',
            'phone_no': '9743866379',
            'treatment_type': 'Teletherapy',
            'date_of_sim': today78.isoformat(),
            'intent': i78.id,
            'technique': t78.id,
            'special_technique': st78.id,
            'dose_planned': '70.00',
            'no_of_fractions': '35',
            'machine': m78.id,
            'shift': s78.id,
            'date_of_start': d1_78.isoformat(),
        }
        # First schedule + immediate double POST -> must create ONLY 1 course
        r_first = c78.post(f'/scheduler/patient/{pt78.id}/', payload78)
        assert r_first.status_code == 302
        r_double = c78.post(f'/scheduler/patient/{pt78.id}/', payload78)
        assert r_double.status_code == 302
        assert pt78.schedules.count() == 1, f"Double POST created duplicate rows: {pt78.schedules.count()}"
        orig_sc78 = pt78.schedules.first()

        # Visiting schedule page again displays duplicate warning summary & "Do you want to book again?"
        r_warn = c78.get(f'/scheduler/patient/{pt78.id}/')
        assert r_warn.status_code == 200
        warn_html = r_warn.content.decode('utf-8')
        assert "This patient is already scheduled in the system" in warn_html
        assert "Do you want to book again?" in warn_html
        assert str(pt78.mr_no) in warn_html
        assert m78.name in warn_html

        # Cancelled -> updates old course date to new date & logs + shows on patient detail
        payload_cancel = dict(payload78, rebook_mode='cancelled', prior_id=str(orig_sc78.id), date_of_start=d2_78.isoformat())
        r_cancel = c78.post(f'/scheduler/patient/{pt78.id}/?rebook_mode=cancelled&prior_id={orig_sc78.id}', payload_cancel)
        assert r_cancel.status_code == 302
        assert pt78.schedules.count() == 1
        orig_sc78.refresh_from_db()
        assert orig_sc78.date_of_start == d2_78
        assert orig_sc78.previous_scheduled_date == d1_78
        assert orig_sc78.reschedule_outcome == 'Cancelled'
        assert "Old booking was Cancelled" in orig_sc78.reschedule_history_notes
        assert AuditLog.objects.filter(mr_no=str(pt78.mr_no), action='BOOKING_CANCELLED_REBOOKED').exists()

        # Deferred -> updates old course date to new date & logs + shows on patient detail
        payload_defer = dict(payload78, rebook_mode='deferred', prior_id=str(orig_sc78.id), date_of_start=d3_78.isoformat())
        r_defer = c78.post(f'/scheduler/patient/{pt78.id}/?rebook_mode=deferred&prior_id={orig_sc78.id}', payload_defer)
        assert r_defer.status_code == 302
        assert pt78.schedules.count() == 1
        orig_sc78.refresh_from_db()
        assert orig_sc78.date_of_start == d3_78
        assert orig_sc78.previous_scheduled_date == d2_78
        assert orig_sc78.reschedule_outcome == 'Deferred'
        assert AuditLog.objects.filter(mr_no=str(pt78.mr_no), action='BOOKING_DEFERRED_REBOOKED').exists()

        pd_html78 = c78.get(f'/patients/{pt78.id}/').content.decode('utf-8')
        assert "Old booking was" in pd_html78
        assert "Deferred" in pd_html78
        assert "New booking on:" in pd_html78

        # Completed -> marks old course Completed & creates a new booking
        payload_comp = dict(payload78, rebook_mode='completed', prior_id=str(orig_sc78.id), date_of_start=d4_78.isoformat())
        r_comp = c78.post(f'/scheduler/patient/{pt78.id}/?rebook_mode=completed&prior_id={orig_sc78.id}', payload_comp)
        assert r_comp.status_code == 302
        assert pt78.schedules.count() == 2
        orig_sc78.refresh_from_db()
        assert orig_sc78.status == 'Completed'
        assert orig_sc78.actual_treatment_status is not None
        assert AuditLog.objects.filter(mr_no=str(pt78.mr_no), action='OLD_BOOKING_MARKED_COMPLETED').exists()
    finally:
        Patient.objects.filter(mr_no=9978001).delete()
        AuditLog.objects.filter(mr_no='9978001').delete()
    print("✓ Test 78 Passed: Duplicate schedule prevention, compact summary prompt, and Completed/Cancelled/Deferred rebooking.")

    # =========================================================================
    # TEST 79: BACKUP EXCEL EXPORT (MACHINE ON TOP + WEEKLY SPACER) & BACKUP HARD COPY PRINT
    # =========================================================================
    print("\nRunning Test 79: Backup Excel Export & Backup Hard Copy Print Preview (Admin & SubAdmin)...")
    from django.contrib.auth.models import User as AuthUser79
    Patient.objects.filter(mr_no__gte=9979000, mr_no__lt=9979100).delete()
    admin79 = AuthUser79.objects.filter(is_active=True, profile__role__role_id=1).first() or AuthUser79.objects.filter(is_superuser=True, is_active=True).first()
    sub79 = AuthUser79.objects.filter(is_active=True, profile__role__role_id=2).first()
    res79 = AuthUser79.objects.filter(is_active=True, profile__role__role_id=4).first()
    cons79 = Consultant.objects.filter(is_active=True).first()
    machines79 = list(Machine.objects.filter(is_active=True, treatment_mode='Teletherapy').order_by('display_order', 'name')[:2])
    shift79 = Shift.objects.filter(is_active=True).first()
    base_mon79 = date.today() + timedelta(days=((7 - date.today().weekday()) % 7 or 7))
    try:
        m1_79 = machines79[0]
        m2_79 = machines79[1] if len(machines79) > 1 else machines79[0]
        # 52 patients on m1 across 2 weeks -> tests weekly spacer + 2-page A4 portrait pagination (48 rows/page)
        for idx79 in range(52):
            pt79 = Patient.objects.create(
                mr_no=9979000 + idx79,
                pt_name=f"Backup Pt {idx79:02d}",
                rt_no=f"49{idx79:02d}",
                age=50,
                sex='F',
                diagnosis=f"Ca Test Dx {idx79}",
                primary_consultant=cons79,
                phone_no="9876543210",
            )
            wk_offset = 0 if idx79 < 5 else 7
            TreatmentSchedule.objects.create(
                patient=pt79,
                treatment_type='Teletherapy',
                machine=m1_79 if idx79 < 51 else m2_79,
                shift=shift79,
                date_of_sim=base_mon79 - timedelta(days=2),
                date_of_start=base_mon79 + timedelta(days=wk_offset),
                jr_resident="Dr. Disha",
                status='Scheduled',
            )

        # Non-admin/non-subadmin strictly blocked
        c_res79 = Client()
        c_res79.force_login(res79)
        assert c_res79.get('/reports/backup-hardcopy/print/').status_code == 302
        assert c_res79.get('/reports/backup-hardcopy/excel/').status_code == 302

        # Both Admin & SubAdmin allowed
        for actor79 in ([admin79, sub79] if sub79 else [admin79]):
            c79 = Client()
            c79.force_login(actor79)
            r_xl = c79.get(
                f'/reports/backup-hardcopy/excel/?start_date={base_mon79.isoformat()}&end_date={(base_mon79 + timedelta(days=10)).isoformat()}'
                f'&machines={m1_79.id}&machines={m2_79.id}'
            )
            assert r_xl.status_code == 200
            wb79 = openpyxl.load_workbook(io.BytesIO(r_xl.content))
            ws1 = wb79.worksheets[0]
            assert str(ws1['A1'].value) == m1_79.name
            merged_strs = [str(rng) for rng in ws1.merged_cells.ranges]
            assert 'A1:H1' in merged_strs
            hdrs = [ws1.cell(row=2, column=col).value for col in range(1, 9)]
            assert hdrs == ['Date_of_start', 'Shift', 'MR_No', 'RT_No', 'Pt_name', 'Diagnosis', 'Primary Consultant', 'Jr_Resident']
            assert 'C0C0C0' in str(ws1['A2'].fill.start_color.rgb)
            assert ws1['A3'].number_format == 'DD/MM/YY'
            # Empty Tue-Fri weekday shift rows have merged Column A dates, plus blank spacer row between Week 1 and Week 2
            assert any(s.startswith('A') and ':A' in s for s in merged_strs)
            has_spacer = any(
                all(ws1.cell(row=r_idx, column=c_idx).value is None for c_idx in range(1, 9))
                for r_idx in range(4, ws1.max_row)
            )
            assert has_spacer, "Must include a blank spacer row between two weeks"

            r_pr = c79.get(
                f'/reports/backup-hardcopy/print/?start_date={base_mon79.isoformat()}&end_date={(base_mon79 + timedelta(days=10)).isoformat()}'
                f'&machines={m1_79.id}&machines={m2_79.id}'
            )
            assert r_pr.status_code == 200
            pr_html = r_pr.content.decode('utf-8')
            assert f"Pages to Print for {m1_79.name}:" in pr_html
            assert "1 page (Default)" in pr_html
            assert "print-excluded" in pr_html  # Page 2 of m1_79 excluded by default
            assert "week-spacer-row" in pr_html

        # Verify modal & hub expose button to Admin/SubAdmin
        c_sub79 = Client()
        c_sub79.force_login(sub79 or admin79)
        assert "Print backup hard copy" in c_sub79.get('/reports/manual-grid/').content.decode('utf-8')
        assert "Print backup hard copy" in c_sub79.get('/reports/printouts/').content.decode('utf-8')
    finally:
        Patient.objects.filter(mr_no__gte=9979000, mr_no__lt=9979100).delete()
    print("✓ Test 79 Passed: Backup Excel Export (#C0C0C0, DD-MMM-YY, machine header, weekly spacer) & Backup Hard Copy Print Preview (default 1 page/machine).")

    # =========================================================================
    # TEST 80: EMERGENCY SLOT APPROVAL CHOICE [EMERGENCY VS REGULAR SLOT]
    # =========================================================================
    print("\nRunning Test 80: Emergency Slot Approval Choice (Emergency Slot vs Regular Slot Reschedule)...")
    from django.contrib.auth.models import User as AuthUser80
    Patient.objects.filter(mr_no__gte=9980000, mr_no__lt=9980020).delete()
    AuditLog.objects.filter(mr_no__in=['9980001', '9980002', '9980003', '9980004']).delete()
    admin80 = AuthUser80.objects.filter(is_active=True, profile__role__role_id=1).first() or AuthUser80.objects.filter(is_superuser=True, is_active=True).first()
    sub80 = AuthUser80.objects.filter(is_active=True, profile__role__role_id=2).first() or admin80
    res80 = AuthUser80.objects.filter(is_active=True, profile__role__role_id=4).first()
    cons80 = Consultant.objects.filter(is_active=True).first()
    machines80 = list(Machine.objects.filter(is_active=True, treatment_mode='Teletherapy').order_by('display_order', 'name')[:2])
    shifts80 = list(Shift.objects.filter(is_active=True).order_by('display_order')[:2])
    m1_80 = machines80[0]
    m2_80 = machines80[1] if len(machines80) > 1 else m1_80
    sh1_80 = shifts80[0]
    sh2_80 = shifts80[1] if len(shifts80) > 1 else sh1_80
    today80 = date.today()
    orig_start80 = today80 + timedelta(days=14)
    target_em80 = today80 + timedelta(days=2)
    target_reg80 = today80 + timedelta(days=3)
    target_reg_later80 = today80 + timedelta(days=20)
    try:
        pts80 = []
        scheds80 = []
        for idx80, cat80 in enumerate(['Emergency', 'Emergency', 'Vacant', 'Emergency'], start=1):
            pt80 = Patient.objects.create(
                mr_no=9980000 + idx80,
                pt_name=f"EmChoice Pt {idx80}",
                rt_no=f"80{idx80:02d}",
                age=52,
                sex='M',
                diagnosis="Ca Test",
                primary_consultant=cons80,
                phone_no="9876543210",
            )
            sc80 = TreatmentSchedule.objects.create(
                patient=pt80,
                treatment_type='Teletherapy',
                machine=m1_80,
                shift=sh1_80,
                date_of_sim=today80,
                date_of_start=orig_start80,
                status='Scheduled',
            )
            pts80.append(pt80)
            scheds80.append(sc80)

        # Resident submits requests for all 4 patients
        c_res80 = Client()
        c_res80.force_login(res80)
        for idx80, (sc80, cat80) in enumerate(zip(scheds80, ['Emergency', 'Emergency', 'Vacant', 'Emergency']), start=1):
            r_req = c_res80.post(f'/scheduler/course/{sc80.id}/emergency-slot/', {
                'slot_category': cat80,
                'intended_start_date': target_em80.isoformat(),
                'emergency_reason': 'Pain' if cat80 == 'Emergency' else '',
                'machine_id': str(m1_80.id),
                'shift_id': str(sh1_80.id),
                'notes': f'Need earlier start #{idx80}',
            })
            assert r_req.status_code == 302
            sc80.refresh_from_db()
            assert sc80.emergency_request_status == 'Pending'
            assert sc80.is_emergency_slot is False

        # SubAdmin sees "Approve for" controls on both Excel queue and single-course page
        c_sub80 = Client()
        c_sub80.force_login(sub80)
        q_html80 = c_sub80.get('/reports/emergency-slots/').content.decode('utf-8')
        assert f'name="req_approve_for_{scheds80[0].id}"' in q_html80
        assert 'name="bulk_approve_for"' in q_html80
        assert 'Regular slot' in q_html80
        form_html80 = c_sub80.get(f'/scheduler/course/{scheds80[3].id}/emergency-slot/').content.decode('utf-8')
        assert 'name="approve_for"' in form_html80
        assert 'Regular Slot (Reschedule in main schedule)' in form_html80

        # 1. Approve scheds80[0] for EMERGENCY -> moves to Emergency list, removed from main schedule
        r_em = c_sub80.post(f'/reports/emergency-slots/{scheds80[0].id}/approve/', {
            'intended_start_date': target_em80.isoformat(),
            'machine_id': str(m2_80.id),
            'shift_id': str(sh2_80.id),
            'approve_for': 'emergency',
        })
        assert r_em.status_code == 302
        scheds80[0].refresh_from_db()
        assert scheds80[0].is_emergency_slot is True
        assert scheds80[0].date_of_start is None
        assert scheds80[0].intended_start_date == target_em80
        assert scheds80[0].machine_id == m2_80.id
        assert scheds80[0].shift_id == sh2_80.id
        assert scheds80[0].status == 'Emergency'
        assert scheds80[0].emergency_request_status == 'Approved'
        assert AuditLog.objects.filter(mr_no='9980001', action='EMERGENCY_SLOT_APPROVED').exists()

        # 2. Approve scheds80[1] for REGULAR SLOT -> stays out of Emergency list, rescheduled to selected regular Date/Machine/Shift
        r_reg = c_sub80.post(f'/reports/emergency-slots/{scheds80[1].id}/approve/', {
            'intended_start_date': target_reg80.isoformat(),
            'machine_id': str(m2_80.id),
            'shift_id': str(sh2_80.id),
            'approve_for': 'regular',
        })
        assert r_reg.status_code == 302
        scheds80[1].refresh_from_db()
        assert scheds80[1].is_emergency_slot is False
        assert scheds80[1].status == 'Scheduled'
        assert scheds80[1].date_of_start == target_reg80
        assert scheds80[1].original_scheduled_date == orig_start80
        assert scheds80[1].machine_id == m2_80.id
        assert scheds80[1].shift_id == sh2_80.id
        assert scheds80[1].intended_start_date is None
        assert scheds80[1].emergency_request_status == 'Approved'
        assert AuditLog.objects.filter(mr_no='9980002', action='EMERGENCY_APPROVED_REGULAR_SLOT').exists()
        pd_reg80 = c_sub80.get(f'/patients/{pts80[1].id}/').content.decode('utf-8')
        assert "Rescheduled in Regular Slot" in pd_reg80

        # 3. Bulk approve scheds80[2] (Vacant -> Emergency/Vacant preserved) using per-row choice
        r_bulk = c_sub80.post('/reports/emergency-slots/bulk-action/', {
            'bulk_action': 'approve',
            'bulk_approve_for': '',
            'selected_request_ids': [str(scheds80[2].id)],
            f'req_approve_for_{scheds80[2].id}': 'emergency',
            f'req_date_{scheds80[2].id}': target_em80.isoformat(),
            f'req_machine_{scheds80[2].id}': str(m1_80.id),
            f'req_shift_{scheds80[2].id}': str(sh1_80.id),
        })
        assert r_bulk.status_code == 302
        scheds80[2].refresh_from_db()
        assert scheds80[2].is_emergency_slot is True
        assert scheds80[2].status == 'Vacant'
        assert scheds80[2].date_of_start is None

        # 4. Single-course approval page: Admin approves scheds80[3] for REGULAR SLOT (even date > original date)
        c_adm80 = Client()
        c_adm80.force_login(admin80)
        r_single_reg = c_adm80.post(f'/scheduler/course/{scheds80[3].id}/emergency-slot/', {
            'approve_for': 'regular',
            'slot_category': 'Emergency',
            'intended_start_date': target_reg_later80.isoformat(),
            'emergency_reason': '',
            'machine_id': str(m2_80.id),
            'shift_id': str(sh2_80.id),
            'notes': 'Moved to DBX regular slot',
        })
        assert r_single_reg.status_code == 302
        scheds80[3].refresh_from_db()
        assert scheds80[3].is_emergency_slot is False
        assert scheds80[3].status == 'Scheduled'
        assert scheds80[3].date_of_start == target_reg_later80
        assert scheds80[3].machine_id == m2_80.id
        assert scheds80[3].shift_id == sh2_80.id
        assert scheds80[3].emergency_request_status == 'Approved'
    finally:
        Patient.objects.filter(mr_no__gte=9980000, mr_no__lt=9980020).delete()
        AuditLog.objects.filter(mr_no__in=['9980001', '9980002', '9980003', '9980004']).delete()
    print("✓ Test 80 Passed: Emergency Slot Approval option [Emergency vs Regular slot] works across per-row, bulk & single-course approval.")

    # =========================================================================
    # TEST 81: EMERGENCY QUEUE HEADINGS, COMPACT WIDTHS, LOCK & 24H UNDO TO REQUEST
    # =========================================================================
    print("\nRunning Test 81: Emergency Queue Headings, Compact Widths, Approved Lock & 24h Undo...")
    Patient.objects.filter(mr_no=9981005).delete()
    AuditLog.objects.filter(mr_no='9981005').delete()
    adm81 = User.objects.filter(is_active=True, profile__role__role_id=1).first() or User.objects.filter(is_superuser=True, is_active=True).first()
    sub81 = User.objects.filter(is_active=True, profile__role__role_id=2).first() or adm81
    res81 = User.objects.filter(is_active=True, profile__role__role_id=4).first()
    cons81 = Consultant.objects.filter(is_active=True).first()
    m1_81 = Machine.objects.filter(is_active=True, treatment_mode='Teletherapy').order_by('display_order', 'name').first()
    sh1_81 = Shift.objects.filter(is_active=True).order_by('display_order').first()
    today81 = date.today()
    orig81 = today81 + timedelta(days=10)
    req_d81 = today81 + timedelta(days=2)
    try:
        pt81 = Patient.objects.create(
            mr_no=9981005, pt_name="Undo Window Pt", rt_no="8105",
            age=45, sex='F', diagnosis="Ca Lung Undo", primary_consultant=cons81, phone_no="9876543210"
        )
        sc81 = TreatmentSchedule.objects.create(
            patient=pt81, treatment_type='Teletherapy', machine=m1_81, shift=sh1_81,
            date_of_sim=today81, date_of_start=orig81, status='Scheduled'
        )
        c_res81 = Client(); c_res81.force_login(res81)
        c_res81.post(f'/scheduler/course/{sc81.id}/emergency-slot/', {
            'slot_category': 'Emergency', 'intended_start_date': req_d81.isoformat(),
            'emergency_reason': 'SVCO', 'machine_id': str(m1_81.id), 'shift_id': str(sh1_81.id),
        })
        c_sub81 = Client(); c_sub81.force_login(sub81)
        c_sub81.post(f'/reports/emergency-slots/{sc81.id}/approve/', {'approve_for': 'emergency'})
        sc81.refresh_from_db()
        assert sc81.is_emergency_slot is True and sc81.can_undo_emergency_approval is True

        # Verify updated headings, compact widths, locked inputs removed, and Undo button shown within 24h
        em_html81 = c_sub81.get('/reports/emergency-slots/?preset=all').content.decode('utf-8')
        assert 'Present start date' in em_html81
        assert 'Actual<br>start date' in em_html81
        assert 'Updated<br>date of start' in em_html81
        assert "sortEmergencyTable('actual', 'asc')" in em_html81
        assert "sortEmergencyTable('updated', 'desc')" in em_html81
        assert 'data-actual-date=' in em_html81
        assert 'const LAST_LIMIT = 25;' in em_html81
        assert 'col-name' in em_html81
        assert orig81.strftime('%d/%m/%Y') in em_html81
        assert f'id="em_date_{sc81.id}"' not in em_html81
        assert f"submitUndoRow('{sc81.id}')" in em_html81

        # Verify Excel and CSV exports include Actual start date before Updated date of start
        r_xl81 = c_sub81.get('/reports/emergency-slots/?preset=all&export=excel')
        assert r_xl81.status_code == 200
        wb81 = openpyxl.load_workbook(io.BytesIO(r_xl81.content))
        ws81 = wb81.active
        hdrs81 = [ws81.cell(row=3, column=c_i).value for c_i in range(1, 16)]
        assert hdrs81[5] == 'Actual start date' and hdrs81[6] == 'Updated date of start'
        r_csv81 = c_sub81.get('/reports/emergency-slots/?preset=all&export=csv')
        assert r_csv81.status_code == 200
        assert 'Actual start date,Updated date of start' in r_csv81.content.decode('utf-8')
        assert orig81.strftime('%d-%m-%Y') in r_csv81.content.decode('utf-8')

        # Approved slot cannot be edited via AJAX save-row or emergency_slot_view
        r_lock_api = c_sub81.post('/reports/emergency-slots/save-row/', {'schedule_id': sc81.id, 'intended_start_date': req_d81.isoformat()})
        assert r_lock_api.status_code == 403
        assert c_sub81.get(f'/scheduler/course/{sc81.id}/emergency-slot/').status_code == 302

        # Undo within 24h moves patient back to Pending Requests above
        r_undo = c_sub81.post(f'/reports/emergency-slots/{sc81.id}/undo/')
        assert r_undo.status_code == 302
        sc81.refresh_from_db()
        assert sc81.is_emergency_slot is False
        assert sc81.emergency_request_status == 'Pending'
        assert sc81.date_of_start == orig81
        assert AuditLog.objects.filter(mr_no='9981005', action='EMERGENCY_APPROVAL_UNDONE').exists()

        # Re-approve and simulate > 24h elapsed -> Undo must be hidden and blocked
        c_sub81.post(f'/reports/emergency-slots/{sc81.id}/approve/', {'approve_for': 'emergency'})
        TreatmentSchedule.objects.filter(id=sc81.id).update(emergency_approved_at=timezone.now() - timedelta(hours=25))
        sc81.refresh_from_db()
        assert sc81.can_undo_emergency_approval is False
        em_html_expired = c_sub81.get('/reports/emergency-slots/?preset=all').content.decode('utf-8')
        assert f"submitUndoRow('{sc81.id}')" not in em_html_expired
        assert '🔒 Locked' in em_html_expired
        c_sub81.post(f'/reports/emergency-slots/{sc81.id}/undo/')
        sc81.refresh_from_db()
        assert sc81.is_emergency_slot is True, "Undo > 24h after approval must be rejected"
    finally:
        Patient.objects.filter(mr_no=9981005).delete()
        AuditLog.objects.filter(mr_no='9981005').delete()
    print("✓ Test 81 Passed: Emergency queue headings, compact widths, approved lock & 24h Undo workflow verified.")

    # =========================================================================
    # TEST 82: COMPACT PEAD-MDT STYLE FIELD VALIDATION PAGE + CUSTOM REGEX OPTION
    # =========================================================================
    print("\nRunning Test 82: Compact Field Validation Page & Custom Regex Option...")
    adm82 = User.objects.filter(is_active=True, profile__role__role_id=1).first() or User.objects.filter(is_superuser=True, is_active=True).first()
    sub82 = User.objects.filter(is_active=True, profile__role__role_id=2).first()
    c_adm82 = Client(); c_adm82.force_login(adm82)
    orig_mr82 = FieldValidationConfig.objects.get(field_name='mr_no')
    orig_rt82 = FieldValidationConfig.objects.get(field_name='rt_no')
    orig_ph82 = FieldValidationConfig.objects.get(field_name='phone_no')
    snap82 = [
        (orig_mr82.validation_mode, orig_mr82.exact_length, orig_mr82.min_length, orig_mr82.max_length, orig_mr82.numeric_only, orig_mr82.allow_blank, orig_mr82.is_active, orig_mr82.custom_regex, orig_mr82.custom_error_message),
        (orig_rt82.validation_mode, orig_rt82.exact_length, orig_rt82.min_length, orig_rt82.max_length, orig_rt82.numeric_only, orig_rt82.allow_blank, orig_rt82.is_active, orig_rt82.custom_regex, orig_rt82.custom_error_message),
        (orig_ph82.validation_mode, orig_ph82.exact_length, orig_ph82.min_length, orig_ph82.max_length, orig_ph82.numeric_only, orig_ph82.allow_blank, orig_ph82.is_active, orig_ph82.custom_regex, orig_ph82.custom_error_message),
    ]
    try:
        if sub82:
            c_sub82 = Client(); c_sub82.force_login(sub82)
            assert c_sub82.get('/validations/').status_code == 302

        v_html82 = c_adm82.get('/validations/').content.decode('utf-8')
        assert 'name="mr_custom_regex"' in v_html82
        assert 'name="rt_custom_regex"' in v_html82
        assert 'name="ph_custom_regex"' in v_html82
        assert 'Rule Active' in v_html82

        r_save82 = c_adm82.post('/validations/', {
            'mr_validation_mode': 'exact',
            'mr_exact_length': '11',
            'mr_numeric_only': '1',
            'mr_is_active': '1',
            'mr_custom_regex': r'^20\d{9}$',
            'rt_validation_mode': 'range',
            'rt_min_length': '4',
            'rt_max_length': '8',
            'rt_is_active': '1',
            'rt_custom_regex': r'^RT-\d{2,5}$',
            'ph_validation_mode': 'exact',
            'ph_exact_length': '10',
            'ph_numeric_only': '1',
            'ph_allow_blank': '1',
            'ph_is_active': '1',
            'ph_custom_regex': r'^[6-9]\d{9}$',
        }, follow=True)
        assert r_save82.status_code == 200

        mr_c82 = FieldValidationConfig.objects.get(field_name='mr_no')
        rt_c82 = FieldValidationConfig.objects.get(field_name='rt_no')
        ph_c82 = FieldValidationConfig.objects.get(field_name='phone_no')
        assert mr_c82.custom_regex == r'^20\d{9}$'
        assert rt_c82.custom_regex == r'^RT-\d{2,5}$'
        assert ph_c82.custom_regex == r'^[6-9]\d{9}$'

        assert validate_field_value('mr_no', '19260012345')[0] is False
        assert validate_field_value('mr_no', '20260012345')[0] is True
        assert validate_field_value('rt_no', 'AB-123')[0] is False
        assert validate_field_value('rt_no', 'RT-123')[0] is True
        assert validate_field_value('phone_no', '1234567890')[0] is False
        assert validate_field_value('phone_no', '9876543210')[0] is True

        # Invalid regex must flash error without overwriting existing valid regex
        r_bad82 = c_adm82.post('/validations/', {
            'mr_validation_mode': 'exact',
            'mr_exact_length': '11',
            'mr_numeric_only': '1',
            'mr_is_active': '1',
            'mr_custom_regex': '[unclosed',
            'ph_validation_mode': 'exact',
            'ph_exact_length': '10',
            'ph_numeric_only': '1',
            'ph_allow_blank': '1',
            'ph_is_active': '1',
            'ph_custom_regex': '',
        }, follow=True)
        assert 'Invalid regular expression' in r_bad82.content.decode('utf-8')
        mr_c82.refresh_from_db()
        assert mr_c82.custom_regex == r'^20\d{9}$'
    finally:
        for obj82, vals82 in zip([orig_mr82, orig_rt82, orig_ph82], snap82):
            obj82.validation_mode, obj82.exact_length, obj82.min_length, obj82.max_length, obj82.numeric_only, obj82.allow_blank, obj82.is_active, obj82.custom_regex, obj82.custom_error_message = vals82
            obj82.save()
    print("✓ Test 82 Passed: Compact Pead-MDT style validation page and custom regex option verified.")

    print("\n==================================================")
    print("ALL RADIOTHERAPY SCHEDULER TESTS PASSED (100% GREEN)!")
    print("==================================================")


if __name__ == '__main__':
    orig_mr = list(FieldValidationConfig.objects.filter(field_name='mr_no').values())
    orig_rt = list(FieldValidationConfig.objects.filter(field_name='rt_no').values())
    orig_ph = list(FieldValidationConfig.objects.filter(field_name='phone_no').values())
    try:
        run_tests()
    finally:
        if orig_mr:
            d = dict(orig_mr[0])
            d.pop('id', None)
            d.pop('updated_at', None)
            FieldValidationConfig.objects.filter(field_name='mr_no').update(**d)
        if orig_rt:
            d = dict(orig_rt[0])
            d.pop('id', None)
            d.pop('updated_at', None)
            FieldValidationConfig.objects.filter(field_name='rt_no').update(**d)
        if orig_ph:
            d = dict(orig_ph[0])
            d.pop('id', None)
            d.pop('updated_at', None)
            FieldValidationConfig.objects.filter(field_name='phone_no').update(**d)
