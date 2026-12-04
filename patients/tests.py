from django.test import TestCase

from .models import ConsentRecord, Patient


class ConsentSignedNeedsFileTests(TestCase):
    """A consent is only 'signed' once a file is attached, whatever the sign-off flags say."""

    def setUp(self):
        self.patient = Patient.objects.create(name='Test Patient', phone='0000000000')

    def _consent(self, **kw):
        base = dict(patient=self.patient, title='Consent', type='consent',
                    patient_signed=True, therapist_signed=True)
        base.update(kw)
        return ConsentRecord.objects.create(**base)

    def test_signed_without_file_stays_pending(self):
        d = self._consent(status='signed', file_url='')
        d.refresh_from_db()
        self.assertEqual(d.status, 'pending')
        self.assertIsNone(d.signed_date)
        self.assertTrue(d.patient_signed and d.therapist_signed)   # flags kept

    def test_signed_with_file_is_signed(self):
        d = self._consent(status='signed', file_url='https://example.test/c.pdf')
        d.refresh_from_db()
        self.assertEqual(d.status, 'signed')

    def test_removing_file_reverts_to_pending(self):
        d = self._consent(status='signed', file_url='https://example.test/c.pdf')
        d.file_url = ''
        d.save(update_fields=['file_url'])
        d.refresh_from_db()
        self.assertEqual(d.status, 'pending')

    def test_non_consent_untouched(self):
        d = self._consent(type='lab_result', status='not_required', file_url='',
                          patient_signed=False, therapist_signed=False)
        d.refresh_from_db()
        self.assertEqual(d.status, 'not_required')


class DataFixMigrationTests(TestCase):
    def test_migration_demotes_signed_without_file(self):
        import importlib
        from django.apps import apps
        mig = importlib.import_module('patients.migrations.0007_unsigned_consents_without_file')
        p = Patient.objects.create(name='P', phone='1')
        bad = ConsentRecord.objects.create(patient=p, title='a', type='consent', status='pending', file_url='')
        ok = ConsentRecord.objects.create(patient=p, title='b', type='consent', status='signed', file_url='x.pdf')
        ConsentRecord.objects.filter(pk=bad.pk).update(status='signed')   # legacy row, bypasses save()
        mig.forwards(apps, None)
        bad.refresh_from_db(); ok.refresh_from_db()
        self.assertEqual((bad.status, ok.status), ('pending', 'signed'))
