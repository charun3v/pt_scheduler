from django.db import models
from django.contrib.auth.models import User
from django.utils import timezone


class Role(models.Model):
    """Role-Based Access Control (RBAC) Role definition."""
    role_id = models.IntegerField(primary_key=True)
    role_name = models.CharField(max_length=100, unique=True)
    role_description = models.CharField(max_length=255, blank=True, null=True)
    display_order = models.IntegerField(default=1)
    is_active = models.BooleanField(default=True)

    # Granular Capability Flags
    cap_login = models.BooleanField(default=True)
    cap_view_patients = models.BooleanField(default=True)
    cap_view_pending_queue = models.BooleanField(default=True, help_text="Can view pending non-scheduled patients queue on dashboard")
    cap_register_patient = models.BooleanField(default=True)
    cap_schedule_patient = models.BooleanField(default=True)
    cap_edit_patient = models.BooleanField(default=True, help_text="Can edit patient demographic details")
    cap_edit_locked_identity = models.BooleanField(default=False, help_text="Can edit locked MR No and Patient Name")
    cap_manual_schedule = models.BooleanField(default=False, help_text="Can use Excel spreadsheet manual treatment grid editor")
    cap_manage_mappings = models.BooleanField(default=False, help_text="Can configure machine-shift-technique mappings")
    cap_manage_lookups = models.BooleanField(default=False, help_text="Can edit dropdown options")
    cap_manage_users = models.BooleanField(default=False, help_text="Can add/edit user accounts")
    cap_manage_roles = models.BooleanField(default=False, help_text="Can modify role permissions")
    cap_delete_records = models.BooleanField(default=False, help_text="Can delete patient records")
    cap_export_data = models.BooleanField(default=True, help_text="Can export reports to Excel/PDF")
    cap_view_reports = models.BooleanField(default=True, help_text="Can view clinical & machine start reports")
    cap_enter_machine_stats = models.BooleanField(default=False, help_text="Can enter daily machine treatment stats and patient lists")
    cap_approve_machine_stats = models.BooleanField(default=False, help_text="Can approve daily machine stats (including bulk) and take printouts")

    class Meta:
        ordering = ['display_order', 'role_name']

    def __str__(self):
        return self.role_name


PREFIX_CHOICES = [
    ('Dr.', 'Dr.'),
    ('Mr', 'Mr'),
    ('Mrs', 'Mrs'),
    ('Miss', 'Miss'),
]


def format_user_display_name(user) -> str:
    """
    Formats a User's display name with their registered prefix (e.g. 'Dr. Disha'),
    avoiding duplicate prefixes and never appending username in brackets.
    """
    if not user:
        return ''
    profile = getattr(user, 'profile', None)
    prefix_str = (profile.prefix or '').strip() if profile else ''
    full_name = (user.get_full_name() or user.first_name or '').strip()
    if not full_name:
        return f"{prefix_str} {user.username}".strip() if prefix_str else user.username
    if prefix_str:
        p_clean = prefix_str.rstrip('.').lower()
        f_lower = full_name.lower()
        if (
            f_lower.startswith(prefix_str.lower() + ' ')
            or f_lower.startswith(p_clean + '. ')
            or f_lower.startswith(p_clean + ' ')
        ):
            return full_name
        return f"{prefix_str} {full_name}".strip()
    return full_name


class UserProfile(models.Model):
    """Extends Django auth.User with role and security tracking."""
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='profile')
    prefix = models.CharField(max_length=20, choices=PREFIX_CHOICES, default='Dr.', blank=True, null=True, verbose_name="Prefix")
    role = models.ForeignKey(Role, on_delete=models.SET_NULL, null=True, blank=True, related_name='users')
    user_level = models.CharField(max_length=50, blank=True, null=True)
    failed_login_count = models.IntegerField(default=0)
    locked_until = models.DateTimeField(null=True, blank=True)
    last_failed_login = models.DateTimeField(null=True, blank=True)

    # Admin Approval & Dashboard Visibility Tracking
    is_approved = models.BooleanField(default=True, db_index=True, verbose_name="Approved by Admin")
    approved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='approved_user_profiles', verbose_name="Approved By")
    approved_at = models.DateTimeField(null=True, blank=True, verbose_name="Approved At")

    is_hidden_from_dashboard = models.BooleanField(default=False, db_index=True, verbose_name="Hide from Dashboard")
    hidden_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='hidden_user_profiles', verbose_name="Hidden By")
    hidden_at = models.DateTimeField(null=True, blank=True, verbose_name="Hidden At")

    def __str__(self):
        return f"{self.display_name} ({self.role.role_name if self.role else 'No Role'})"

    @property
    def display_name(self):
        return format_user_display_name(self.user)


class Consultant(models.Model):
    """Radiation Oncology Primary Consultants / Faculty."""
    name = models.CharField(max_length=150, unique=True)
    display_order = models.IntegerField(default=1)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['display_order', 'name']

    def __str__(self):
        return self.name


class Designation(models.Model):
    """Staff / Faculty Designations for Official Reports and Sign-offs."""
    name = models.CharField(max_length=150, unique=True)
    display_order = models.IntegerField(default=1)
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = 'tblDesignation'
        ordering = ['display_order', 'name']

    def __str__(self):
        return self.name


class PrintTemplateConfig(models.Model):
    """
    Admin-configurable header text, body paragraphs, and layout parameters
    for official Radiotherapy Technician Information Sheets and reports.
    """
    ref_code_prefix = models.CharField(max_length=100, default='KMIO/DRO/        /20___', verbose_name="Outward Reference Prefix")
    header_line_1 = models.CharField(max_length=255, default='KIDWAI MEMORIAL INSTITUTE OF ONCOLOGY', verbose_name="Institute Name (Header 1)")
    header_line_2 = models.CharField(max_length=255, default='Department of Radiation Oncology', verbose_name="Department (Header 2)")
    header_line_3 = models.CharField(max_length=255, default='Radiation Therapy Technician information sheet', verbose_name="Document Title (Header 3)")
    emergency_header_line_3 = models.CharField(
        max_length=255,
        default='Radiation Therapy Technician information sheet',
        verbose_name="Emergency Document Title (Header 3)"
    )
    
    intro_paragraph = models.TextField(
        default=(
            "The scheduled patient lists are handed over to Chief Radiotherapy Technologist RTTs posted in the "
            "respective machines to start radiotherapy for the new patients as scheduled in the table below. "
            "The following are the list of the new patients for whom radiotherapy is to be started on the respective "
            "dates. RTTs are required to perf the necessary procedures as per instructions on the RT chart, "
            "including setup and verification"
        ),
        verbose_name="Introductory Instructions / Notice"
    )
    
    table_section_title = models.CharField(
        max_length=255,
        default="New Patient starts from {start_date} to {end_date}",
        help_text="Variables {start_date} and {end_date} will be dynamically inserted.",
        verbose_name="Section Title Format"
    )
    
    emergency_intro_paragraph = models.TextField(
        default=(
            "The scheduled patient lists are handed over to Chief Radiotherapy Technologists and RTTs posted in the "
            "respective machines to start radiotherapy for the new patients as scheduled in the table below. "
            "The following are the list of the patients for whom radiotherapy is to be started on an emergency basis on the respective "
            "dates. RTTs are required to perofrm the necessary procedures as per instructions on the RT chart, "
            "including setup and verification"
        ),
        verbose_name="Emergency Introductory Instructions / Notice"
    )
    
    emergency_table_title = models.CharField(
        max_length=255,
        default="Emergency/Vacant Slot list",
        verbose_name="Emergency Section Title Format"
    )
    
    note_paragraph_1 = models.TextField(
        default=(
            "Both the Consultant Radiation oncologist and the Radiation Physicist should have signed and dated the "
            "RT Chart and ensure that informed written consent should be signed by the patient and his/her attendant."
        ),
        verbose_name="Important Note 1"
    )
    
    note_paragraph_2 = models.TextField(
        default=(
            "The Radiation Oncologist and Physicist are requested to attend to new patients setup as per schedule in each shift. "
            "Time allocation for starting of new patients on RT to be utilised efficiently without disruption to ongoing treatments in the respective machines"
        ),
        verbose_name="Important Note 2"
    )
    
    copy_to_recipients = models.TextField(
        default=(
            "1. HOD Physics/Faculty concerned for setup verification\n"
            "2. HOU RT I/II/III/ Faculty concerned for setup inspection and verification\n"
            "3. Chief Radiotherapy technologist\n"
            "4. RTT of concerned shift to start the RT for patients mentioned in the above list\n"
            "5. Machine Notice board"
        ),
        help_text="One recipient per line.",
        verbose_name="Copy To Recipients"
    )
    
    default_signing_authority = models.CharField(
        max_length=150,
        default="Dr. Naveen T",
        verbose_name="Default Signing Authority Name"
    )
    
    default_designation = models.CharField(
        max_length=150,
        default="Professor and Head of the Department",
        verbose_name="Default Designation"
    )
    
    department_signature_line = models.CharField(
        max_length=150,
        default="Department of Radiation Oncology",
        verbose_name="Department Line (Fixed in Signature Block)"
    )

    # Brachytherapy OT List Template Fields
    brachy_ot_header_line_1 = models.CharField(
        max_length=255,
        default='KIDWAI MEMORIAL INSTITUTE OF ONCOLOGY, BANGALORE.',
        verbose_name="Brachy OT Header Line 1"
    )
    brachy_ot_header_line_2 = models.CharField(
        max_length=255,
        default='DEPARTMENT OF RADIATION ONCOLOGY UNIT-III',
        verbose_name="Brachy OT Header Line 2"
    )
    brachy_ot_header_line_3 = models.CharField(
        max_length=255,
        default='OT LIST AS ON {date}',
        verbose_name="Brachy OT Header Line 3"
    )
    brachy_ot_copy_to = models.TextField(
        default=(
            "1-The Prof. & HOD., Radiation Physics,\n"
            "2. THE PROF & HOD RADIATION PHYSICS\n"
            "3.S/N. Brachytherapy,\n"
            "4.Office copy"
        ),
        verbose_name="Brachy OT Copy To Recipients"
    )
    brachy_ot_default_signing_authority = models.CharField(
        max_length=150,
        default="DR. NAVEEN T",
        verbose_name="Brachy OT Default Signing Authority"
    )
    brachy_ot_default_designation = models.CharField(
        max_length=150,
        default="HOD & HOU RT III",
        verbose_name="Brachy OT Default Designation"
    )
    brachy_ot_department_line = models.CharField(
        max_length=150,
        default="Department of Radiation Oncology",
        blank=True,
        verbose_name="Brachy OT Department Line"
    )

    page_margin_cm = models.FloatField(default=2.5, help_text="Page margin in centimeters (A4 paper)")
    row_vertical_padding_pt = models.FloatField(default=1.6, help_text="Cell vertical padding points (compact)")

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Printout Template Configuration"
        verbose_name_plural = "Printout Template Configurations"

    def __str__(self):
        return f"Printout Template Configuration ({self.header_line_1})"

    @classmethod
    def get_active(cls):
        obj = cls.objects.first()
        if not obj:
            obj = cls.objects.create()
        return obj


class AuditLog(models.Model):
    """Clinical compliance and user action audit trail."""
    log_datetime = models.DateTimeField(default=timezone.now)
    user = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL)
    action = models.CharField(max_length=100)
    mr_no = models.CharField(max_length=50, blank=True, null=True)
    details = models.TextField(blank=True, null=True)
    ip_address = models.CharField(max_length=50, blank=True, null=True)

    class Meta:
        ordering = ['-log_datetime']

    def __str__(self):
        return f"{self.log_datetime.strftime('%Y-%m-%d %H:%M')} | {self.user} | {self.action}"


class FieldValidationConfig(models.Model):
    """
    Admin-configurable validation rules for patient registration and clinical entry fields.
    Restricted to Administrator role.
    """
    VALIDATION_MODE_CHOICES = [
        ('exact', 'Exact character length (e.g. exactly 7 characters)'),
        ('range', 'Length range (minimum and maximum characters)'),
        ('any', 'Any length (no character count restriction)'),
    ]

    field_name = models.CharField(max_length=50, unique=True, help_text="Field identifier (e.g. 'mr_no', 'phone_no')")
    field_label = models.CharField(max_length=100)
    validation_mode = models.CharField(max_length=20, choices=VALIDATION_MODE_CHOICES, default='range')
    exact_length = models.PositiveIntegerField(null=True, blank=True, help_text="Required length when mode is 'exact'")
    min_length = models.PositiveIntegerField(null=True, blank=True, default=4, help_text="Minimum length when mode is 'range'")
    max_length = models.PositiveIntegerField(null=True, blank=True, default=15, help_text="Maximum length when mode is 'range'")
    numeric_only = models.BooleanField(default=True, help_text="If True, only digits (0-9) are allowed")
    allow_blank = models.BooleanField(default=False, help_text="Whether this field can be left empty")
    custom_regex = models.CharField(max_length=255, blank=True, null=True, help_text="Optional custom regular expression")
    custom_error_message = models.CharField(max_length=255, blank=True, null=True, help_text="Custom failure message shown to users")
    is_active = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['field_name']

    def __str__(self):
        return f"Validation: {self.field_label} ({self.validation_mode})"


class LookupDefault(models.Model):
    """Stores the active default selection ID for each lookup dropdown category."""
    category = models.CharField(max_length=50, unique=True)
    default_id = models.CharField(max_length=50)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.category} -> {self.default_id}"


class BackupConfig(models.Model):
    """
    Admin-configurable automated backup configuration (Data Transfer & Backup Hub).
    Stores backup frequency, up to 2 destination folder paths, included datasets,
    and last execution status.
    """
    FREQUENCY_CHOICES = [
        ('every_30_min', 'Every 30 Minutes'),
        ('hourly', 'Every 1 Hour'),
        ('every_6_hours', 'Every 6 Hours'),
        ('every_12_hours', 'Every 12 Hours'),
        ('daily', 'Daily (Every 24 Hours)'),
        ('weekly', 'Weekly (Every 7 Days)'),
        ('custom_hours', 'Custom Interval (Hours)'),
    ]

    is_enabled = models.BooleanField(default=False, verbose_name="Enable Automated Backup")
    frequency = models.CharField(max_length=30, choices=FREQUENCY_CHOICES, default='daily', verbose_name="Backup Frequency")
    schedule_time = models.TimeField(default='17:00', verbose_name="Scheduled Export Time (Local)")
    custom_interval_hours = models.PositiveIntegerField(default=24, verbose_name="Custom Interval (Hours)")
    folder_1 = models.CharField(max_length=500, blank=True, default='', verbose_name="Backup Folder 1 (Primary)")
    folder_2 = models.CharField(max_length=500, blank=True, default='', verbose_name="Backup Folder 2 (Secondary)")
    include_teletherapy = models.BooleanField(default=True, verbose_name="Include Teletherapy Data (.xlsx)")
    include_brachytherapy = models.BooleanField(default=True, verbose_name="Include Brachytherapy Data (.xlsx)")
    include_users = models.BooleanField(default=True, verbose_name="Include Users Data (.xlsx)")
    include_database = models.BooleanField(default=True, verbose_name="Include Full SQLite Database (.sqlite3)")
    last_run_at = models.DateTimeField(null=True, blank=True, verbose_name="Last Backup Timestamp")
    last_status = models.CharField(max_length=30, default='Never', verbose_name="Last Backup Status")
    last_message = models.TextField(blank=True, default='', verbose_name="Last Backup Details")
    updated_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='backup_config_updates')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Automated Backup Configuration"
        verbose_name_plural = "Automated Backup Configurations"

    def __str__(self):
        time_info = ""
        if self.frequency in ('daily', 'weekly') and self.schedule_time:
            time_info = f" at {self.schedule_time.strftime('%H:%M')} hrs"
        return f"Backup Config ({'Active' if self.is_enabled else 'Paused'} — {self.get_frequency_display()}{time_info})"

    def get_interval_timedelta(self):
        from datetime import timedelta
        mapping = {
            'every_30_min': timedelta(minutes=30),
            'hourly': timedelta(hours=1),
            'every_6_hours': timedelta(hours=6),
            'every_12_hours': timedelta(hours=12),
            'daily': timedelta(days=1),
            'weekly': timedelta(days=7),
        }
        if self.frequency in mapping:
            return mapping[self.frequency]
        hrs = max(1, int(self.custom_interval_hours or 24))
        return timedelta(hours=hrs)

    def _next_clock_slot(self, now=None):
        """Returns the next scheduled datetime for daily/weekly schedules in local timezone."""
        from datetime import datetime, time as dt_time, timedelta

        local_now = timezone.localtime(now or timezone.now())
        target_t = self.schedule_time or dt_time(17, 0)
        if isinstance(target_t, str):
            hh, mm = [int(p) for p in target_t.split(':')[:2]]
            target_t = dt_time(hh, mm)
        today_slot = local_now.replace(
            hour=target_t.hour, minute=target_t.minute, second=0, microsecond=0
        )

        if not self.last_run_at:
            if local_now <= today_slot + timedelta(minutes=1):
                return today_slot
            return today_slot + timedelta(days=1)

        last_local = timezone.localtime(self.last_run_at)
        if self.frequency == 'daily':
            if last_local < today_slot:
                return today_slot
            return today_slot + timedelta(days=1)

        # Weekly: 7 days after last run's calendar date at preferred export time
        next_date = last_local.date() + timedelta(days=7)
        target_naive = datetime.combine(next_date, target_t)
        return timezone.make_aware(target_naive, local_now.tzinfo)

    def get_next_run_at(self, now=None):
        if not self.is_enabled:
            return None
        current = now or timezone.now()
        if self.frequency in ('daily', 'weekly'):
            return self._next_clock_slot(now=current)
        if not self.last_run_at:
            return current
        return self.last_run_at + self.get_interval_timedelta()

    def is_due(self, now=None):
        if not self.is_enabled:
            return False
        current = now or timezone.now()
        if self.frequency in ('daily', 'weekly'):
            return timezone.localtime(current) >= self._next_clock_slot(now=current)
        if not self.last_run_at:
            return True
        return (current - self.last_run_at) >= self.get_interval_timedelta()

    @property
    def next_run_at(self):
        return self.get_next_run_at()

    @classmethod
    def get_active(cls):
        from django.conf import settings
        import os
        obj = cls.objects.first()
        if not obj:
            default_f1 = os.path.join(str(settings.BASE_DIR), 'backups', 'primary')
            default_f2 = os.path.join(str(settings.BASE_DIR), 'backups', 'secondary')
            obj = cls.objects.create(folder_1=default_f1, folder_2=default_f2)
        return obj
