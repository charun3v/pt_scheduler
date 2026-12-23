from django.core.management.base import BaseCommand

from apps.core.backup_service import execute_backup
from apps.core.models import BackupConfig


class Command(BaseCommand):
    help = "Runs automated Scheduler database & clinical Excel backups according to BackupConfig."

    def add_arguments(self, parser):
        parser.add_argument(
            '--force',
            action='store_true',
            help='Run backup immediately even if auto-backup is disabled or not yet due.',
        )

    def handle(self, *args, **options):
        cfg = BackupConfig.get_active()
        force = options.get('force', False)

        if not force and not cfg.is_enabled:
            self.stdout.write(self.style.WARNING("Automated backup is currently disabled in BackupConfig. Use --force to run manually."))
            return

        if not force and not cfg.is_due():
            self.stdout.write("Backup is not yet due according to configured frequency.")
            return

        result = execute_backup(cfg=cfg, triggered_by=None, is_auto=not force)
        if result['success']:
            self.stdout.write(self.style.SUCCESS(f"Backup [{result['status']}]: {result['message']}"))
        else:
            self.stderr.write(self.style.ERROR(f"Backup Failed: {result['message']}"))
