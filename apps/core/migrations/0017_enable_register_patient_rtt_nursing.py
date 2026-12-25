from django.db import migrations


def enable_register_patient_for_rtt_and_nursing(apps, schema_editor):
    Role = apps.get_model('core', 'Role')
    target_names = ('Nursing', 'RT Technician (RTT)', 'Chief RTT')
    Role.objects.filter(role_name__in=target_names).update(cap_register_patient=True)


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0016_printtemplateconfig_bold_copy_body_and_more'),
    ]

    operations = [
        migrations.RunPython(enable_register_patient_for_rtt_and_nursing, migrations.RunPython.noop),
    ]
