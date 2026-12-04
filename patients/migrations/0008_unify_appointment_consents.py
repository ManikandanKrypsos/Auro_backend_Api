"""
Data fix: one consent document per appointment, and the appointment's consent fields mirror it.

Before, PATCH /api/appointments/<id>/consent/ kept the file on the appointment and, when signed,
created a second consent document with no appointment link, leaving the pending one made at booking
behind. For each appointment this:
  1. links the unlinked copy (same patient, same file as the appointment) back to the appointment;
  2. if a linked consent now has a file, deletes the empty placeholders made at booking
     (pending, no file, no sign-off, no notes);
  3. otherwise, if only the appointment has a file, moves it onto the placeholder (signed if the
     appointment said signed);
  4. copies the chosen consent's status / file back onto the appointment.
Appointments with no consent document at all are left as they are.
"""
from django.db import migrations


def _has_file(r):
    return bool((r.file_url or '').strip())


def forwards(apps, schema_editor):
    ConsentRecord = apps.get_model('patients', 'ConsentRecord')
    Appointment = apps.get_model('appointments', 'Appointment')
    consents = ConsentRecord._base_manager.filter(type='consent')

    ids = set(Appointment._base_manager.exclude(consent_form_url='').values_list('id', flat=True))
    ids |= set(consents.exclude(appointment_id=None).values_list('appointment_id', flat=True))

    for appt in Appointment._base_manager.filter(id__in=ids).iterator():
        url = (appt.consent_form_url or '').strip()
        if url and appt.patient_id:
            consents.filter(appointment_id=None, patient_id=appt.patient_id, file_url=url) \
                    .update(appointment_id=appt.id)

        linked = list(consents.filter(appointment_id=appt.id).order_by('-created_at', '-id'))
        with_file = [r for r in linked if _has_file(r)]
        placeholders = [r for r in linked if not _has_file(r) and r.status == 'pending'
                        and not r.patient_signed and not r.therapist_signed and not (r.notes or '').strip()]
        if with_file:
            for r in placeholders:
                r.delete()
            linked = [r for r in linked if r not in placeholders]
        elif url and placeholders:
            r = placeholders[0]
            r.file_url = url
            r.file_name = r.file_name or f'consent_{appt.id}.pdf'
            if appt.consent_status == 'signed':
                r.status = 'signed'
                r.signed_date = r.signed_date or (appt.date_time.date() if appt.date_time else None)
            r.save()

        if not linked:
            continue
        # same choice as patients.models.appointment_consent_record
        linked.sort(key=lambda r: (0 if _has_file(r) and r.status == 'signed' else 1 if _has_file(r) else 2))
        rec = linked[0]
        rec_url = (rec.file_url or '').strip()
        status = 'signed' if rec.status == 'signed' and rec_url else 'pending'
        Appointment._base_manager.filter(pk=appt.id).update(
            consent_status=status, consent_form_url=rec_url if len(rec_url) <= 500 else '')


class Migration(migrations.Migration):

    dependencies = [
        ('patients', '0007_unsigned_consents_without_file'),
        ('appointments', '0006_consent_form_url_length'),
    ]

    operations = [
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]
