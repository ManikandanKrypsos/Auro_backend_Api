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


class AssignedTherapistTests(TestCase):
    def setUp(self):
        import datetime
        from django.utils import timezone
        from rest_framework.test import APIClient
        from tenants.models import Clinic
        from users.models import User
        self.clinic = Clinic.objects.create(name='Assign clinic', status='active',
                                            trial_end=timezone.now() + datetime.timedelta(days=30))
        mk = lambda name, role: User.objects.create_user(username=name, email=f'{name}@example.test',
                                                         password='Unused-test-pw-123', role=role, clinic=self.clinic)
        self.admin, self.tara, self.theo = mk('aboss', 'admin'), mk('tara', 'therapist'), mk('theo', 'therapist')
        self.client = APIClient()

    def _as(self, user):
        self.client.force_authenticate(user)
        return self.client

    def _ids(self, r):
        rows = r.data['results'] if isinstance(r.data, dict) else r.data
        return {p['id'] for p in rows}

    def test_therapist_created_patient_is_assigned_and_listed(self):
        r = self._as(self.tara).post('/api/patients/', {'name': 'Walk In', 'phone': '555'}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual((r.data['assigned_therapist_id'], r.data['assigned_therapist_name']), (self.tara.id, 'tara'))
        pid = r.data['id']
        self.assertIn(pid, self._ids(self._as(self.tara).get('/api/therapist/patients/')))
        self.assertIn(pid, self._ids(self._as(self.tara).get('/api/patients/')))
        self.assertNotIn(pid, self._ids(self._as(self.theo).get('/api/therapist/patients/')))
        # a therapist can't hand the patient to someone else
        r = self._as(self.tara).patch(f'/api/patients/{pid}/', {'assigned_therapist_id': self.theo.id}, format='json')
        self.assertEqual(r.status_code, 400)

    def test_admin_creates_unassigned_or_assigns(self):
        r = self._as(self.admin).post('/api/patients/', {'name': 'Front Desk', 'phone': '1'}, format='json')
        self.assertIsNone(r.data['assigned_therapist_id'])
        pid = r.data['id']
        self.assertNotIn(pid, self._ids(self._as(self.theo).get('/api/therapist/patients/')))

        r = self._as(self.admin).patch(f'/api/patients/{pid}/', {'assigned_therapist_id': self.theo.id}, format='json')
        self.assertEqual((r.status_code, r.data['assigned_therapist_id']), (200, self.theo.id))
        self.assertIn(pid, self._ids(self._as(self.theo).get('/api/therapist/patients/')))
        self.assertEqual(self._as(self.theo).get(f'/api/patients/{pid}/').status_code, 200)
        self.assertEqual(self._ids(self._as(self.admin).get(f'/api/patients/?assigned_therapist_id={self.theo.id}')),
                         {pid})
        self.assertEqual(self._as(self.admin).get(f'/api/patients/?assigned_therapist_id=none').status_code, 200)

        r = self._as(self.admin).post('/api/patients/', {'name': 'Pre', 'phone': '2', 'assigned_therapist_id': self.tara.id},
                                      format='json')
        self.assertEqual(r.data['assigned_therapist_id'], self.tara.id)
        bad = self._as(self.admin).post('/api/patients/', {'name': 'X', 'phone': '3', 'assigned_therapist_id': self.admin.id},
                                        format='json')
        self.assertEqual(bad.status_code, 400)
        self.theo.is_active = False
        self.theo.save()
        r = self._as(self.admin).patch(f'/api/patients/{r.data["id"]}/', {'assigned_therapist_id': self.theo.id}, format='json')
        self.assertEqual(r.status_code, 400)

    def test_backfill_assigns_therapist_creators(self):
        import importlib
        from django.apps import apps
        mig = importlib.import_module('patients.migrations.0009_patient_assigned_therapist')
        mine = Patient.objects.create(name='Old walk-in', phone='9', created_by=self.tara, clinic=self.clinic)
        desk = Patient.objects.create(name='Old desk', phone='8', created_by=self.admin, clinic=self.clinic)
        mig.backfill(apps, None)
        mine.refresh_from_db()
        desk.refresh_from_db()
        self.assertEqual((mine.assigned_therapist_id, desk.assigned_therapist_id), (self.tara.id, None))
