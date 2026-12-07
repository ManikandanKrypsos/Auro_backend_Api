"""Adds Patient.assigned_therapist and sets it on patients a therapist created."""
from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


def backfill(apps, schema_editor):
    Patient = apps.get_model('patients', 'Patient')
    (Patient._base_manager.filter(assigned_therapist__isnull=True, created_by__role='therapist')
     .update(assigned_therapist=models.F('created_by')))


class Migration(migrations.Migration):

    dependencies = [
        ('patients', '0008_unify_appointment_consents'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name='patient',
            name='assigned_therapist',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                                    related_name='assigned_patients', to=settings.AUTH_USER_MODEL),
        ),
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
