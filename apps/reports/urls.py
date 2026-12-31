from django.urls import path, re_path
from . import views
from . import backup_hardcopy

urlpatterns = [
    path('machines/', views.machine_daily_list_view, name='machine_daily_list'),
    path('pending-starts/', views.pending_starts_report_view, name='pending_starts_report'),
    path('consultant-stats/', views.consultant_monthly_stats_view, name='consultant_stats'),
    path('unit-stats/', views.unit_monthly_stats_view, name='unit_stats'),
    path('simulations/', views.simulation_report_view, name='simulation_report'),
    path('emergency-slots/', views.emergency_slots_report_view, name='emergency_slots_report'),
    path('emergency-slots/save-row/', views.emergency_slot_save_row_api, name='emergency_slot_save_row'),
    path('emergency-slots/<int:schedule_id>/approve/', views.approve_emergency_slot_view, name='approve_emergency_slot'),
    path('emergency-slots/<int:schedule_id>/undo/', views.undo_emergency_slot_view, name='undo_emergency_slot'),
    path('emergency-slots/<int:schedule_id>/reject/', views.reject_emergency_slot_view, name='reject_emergency_slot'),
    path('emergency-slots/bulk-action/', views.bulk_emergency_slot_action_view, name='bulk_emergency_slot_action'),
    path('manual-grid/', views.manual_schedule_grid_view, name='manual_schedule_grid'),
    re_path(r'^manual-grid/&(.*)$', views.manual_grid_ampersand_redirect, name='manual_grid_ampersand_redirect'),
    path('manual-grid/save-row/', views.manual_schedule_save_row_api, name='manual_schedule_save_row'),
    path('print-schedule/', views.print_treatment_schedule_view, name='print_treatment_schedule'),
    path('print-schedule/pdf/', views.print_treatment_schedule_pdf_view, name='print_treatment_schedule_pdf'),
    path('backup-hardcopy/print/', backup_hardcopy.backup_hardcopy_print_view, name='backup_hardcopy_print'),
    path('backup-hardcopy/pdf/', backup_hardcopy.backup_hardcopy_pdf_view, name='backup_hardcopy_pdf'),
    path('backup-hardcopy/excel/', backup_hardcopy.backup_query_excel_export_view, name='backup_query_excel_export'),
    path('print-emergency-schedule/', views.print_emergency_schedule_view, name='print_emergency_schedule'),
    path('print-emergency-schedule/pdf/', views.print_emergency_schedule_pdf_view, name='print_emergency_schedule_pdf'),
    path('print-template-settings/', views.print_template_settings_view, name='print_template_settings'),
    path('print-template-settings/sample-pdf/', views.print_template_sample_pdf_view, name='print_template_sample_pdf'),
    path('printouts/', views.printouts_hub_view, name='printouts_hub'),
    path('new-cases-started/', views.printouts_hub_view, name='new_cases_started_report'),
    path('audit-logs/', views.audit_log_report_view, name='audit_log_report'),
]
