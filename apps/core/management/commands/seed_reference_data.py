from django.core.management import call_command
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = (
        "Seeds all Reference Lookup options, RBAC Roles, Machine Mappings, "
        "Field Validations, Lookup Defaults, and Print Template Settings from "
        "apps/core/fixtures/reference_lookups_and_roles.json."
    )

    def handle(self, *args, **options):
        self.stdout.write("Loading reference lookups, roles, and clinical configuration...")
        call_command("loaddata", "reference_lookups_and_roles.json", stdout=self.stdout, stderr=self.stderr)
        self.stdout.write(self.style.SUCCESS("Successfully seeded all reference lookups and roles!"))
