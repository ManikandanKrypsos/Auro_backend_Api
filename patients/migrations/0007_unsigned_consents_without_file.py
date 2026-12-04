"""
Data fix: consents marked "signed" with no file attached go back to "pending" (and lose their
signed_date). The sign-off flags are left as they are. From now on ConsentRecord.save() keeps it
that way.
"""
from django.db import migrations
from django.db.models import Q


def forwards(apps, schema_editor):
    ConsentRecord = apps.get_model('patients', 'ConsentRecord')
    ConsentRecord._base_manager.filter(type='consent', status='signed').filter(
        Q(file_url='') | Q(file_url__isnull=True) | Q(file_url__regex=r'^\s+$')
    ).update(status='pending', signed_date=None)


class Migration(migrations.Migration):

    dependencies = [
        ("patients", "0006_documents"),
    ]

    operations = [
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]
