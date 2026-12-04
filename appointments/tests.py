import datetime
import importlib
import shutil
import tempfile

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from patients.models import ConsentRecord, Patient
from treatments.models import Treatment
from .models import Appointment

PDF = b'%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n'


class AppointmentConsentUnifiedTests(APITestCase):
    """PATCH /api/appointments/<id>/consent/ edits the patient's consent document for that appointment."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._media = tempfile.mkdtemp()
        cls._override = override_settings(MEDIA_ROOT=cls._media)
        cls._override.enable()

    @classmethod
    def tearDownClass(cls):
        cls._override.disable()
        shutil.rmtree(cls._media, ignore_errors=True)
        super().tearDownClass()

    def setUp(self):
        User = get_user_model()
        self.reception = User.objects.create_user(username='rec', email='rec@example.test',
                                                  password='unused-test-pw', role='reception')
        self.therapist = User.objects.create_user(username='th', email='th@example.test',
                                                  password='unused-test-pw', role='therapist')
        self.other_therapist = User.objects.create_user(username='th2', email='th2@example.test',
                                                        password='unused-test-pw', role='therapist')
        self.patient = Patient.objects.create(name='Pat', phone='123')
        treatment = Treatment.objects.create(name='Peel', duration=30)
        self.appt = Appointment.objects.create(patient=self.patient, staff=self.therapist, treatment=treatment,
                                               date_time=timezone.now() + datetime.timedelta(days=1))
        # what booking creates
        self.placeholder = ConsentRecord.objects.create(patient=self.patient, appointment=self.appt,
                                                        title='Consent — Peel', status='pending')
        self.url = f'/api/appointments/{self.appt.id}/consent/'
        self.client.force_authenticate(self.reception)

    def _upload(self, **fields):
        f = SimpleUploadedFile('signed.pdf', PDF, content_type='application/pdf')
        return self.client.patch(self.url, {'file': f, **fields}, format='multipart')

    def _consents(self):
        return ConsentRecord.objects.filter(patient=self.patient, type='consent')

    def test_upload_updates_booking_record_without_signing(self):
        r = self._upload()
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['id'], self.placeholder.id)
        self.assertEqual(r.data['status'], 'pending')
        self.assertTrue(r.data['file_url'])
        self.assertEqual(self._consents().count(), 1)
        self.appt.refresh_from_db()
        self.assertEqual(self.appt.consent_status, 'pending')
        self.assertTrue(self.appt.consent_form_url)

    def test_mark_signed_after_upload(self):
        self._upload()
        r = self.client.patch(self.url, {'patient_signed': True, 'therapist_signed': True, 'status': 'signed'},
                              format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual((r.data['status'], r.data['patient_signed'], r.data['therapist_signed']),
                         ('signed', True, True))
        self.assertEqual(r.data['consent_status'], 'signed')
        self.assertIsNotNone(r.data['signed_date'])
        self.assertEqual(self._consents().count(), 1)

    def test_legacy_upload_with_consent_status_signed(self):
        f = SimpleUploadedFile('c.pdf', PDF, content_type='application/pdf')
        r = self.client.patch(self.url, {'consent_file': f, 'consent_status': 'signed'}, format='multipart')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['status'], 'signed')
        self.assertEqual(self._consents().count(), 1)

    def test_signed_without_file_stays_pending(self):
        r = self.client.patch(self.url, {'status': 'signed', 'patient_signed': True}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['status'], 'pending')
        self.assertTrue(r.data['patient_signed'])
        self.assertEqual(r.data['consent_status'], 'pending')

    def test_creates_record_when_missing(self):
        self.placeholder.delete()
        r = self._upload()
        self.assertEqual(r.status_code, 200, r.data)
        self.assertIsNotNone(r.data['id'])
        self.assertEqual(r.data['appointment_id'], self.appt.id)

    def test_documents_change_updates_appointment(self):
        self._upload(status='signed')
        self.appt.refresh_from_db()
        self.assertEqual(self.appt.consent_status, 'signed')
        r = self.client.patch(f'/api/documents/{self.placeholder.id}/', {'status': 'pending'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.appt.refresh_from_db()
        self.assertEqual(self.appt.consent_status, 'pending')

    def test_deleting_document_resets_appointment(self):
        self._upload(status='signed')
        self.client.delete(f'/api/documents/{self.placeholder.id}/')
        self.appt.refresh_from_db()
        self.assertEqual((self.appt.consent_status, self.appt.consent_form_url), ('pending', ''))

    def test_get(self):
        r = self.client.get(self.url)
        self.assertEqual((r.status_code, r.data['id']), (200, self.placeholder.id))
        self.placeholder.delete()
        r = self.client.get(self.url)
        self.assertEqual((r.status_code, r.data['id'], r.data['status']), (200, None, 'pending'))

    def test_therapist_access(self):
        self.client.force_authenticate(self.therapist)
        self.assertEqual(self.client.get(self.url).status_code, 200)
        self.assertEqual(self.client.patch(self.url, {'status': 'signed'}, format='json').status_code, 403)
        self.client.force_authenticate(self.other_therapist)
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_documents_flow_for_appointment(self):
        # the app's flow: find the appointment's consent via /api/documents/, upload, mark signed
        r = self.client.get(f'/api/documents/?appointment_id={self.appt.id}&type=consent')
        self.assertEqual([d['id'] for d in r.data], [self.placeholder.id])
        f = SimpleUploadedFile('c.pdf', PDF, content_type='application/pdf')
        r = self.client.patch(f'/api/documents/{self.placeholder.id}/', {'file': f}, format='multipart')
        self.assertEqual((r.status_code, r.data['status']), (200, 'pending'))
        r = self.client.patch(f'/api/documents/{self.placeholder.id}/', {'status': 'signed'}, format='json')
        self.assertEqual(r.data['status'], 'signed')
        self.appt.refresh_from_db()
        self.assertEqual(self.appt.consent_status, 'signed')

    def test_documents_post_creates_when_none(self):
        self.placeholder.delete()
        f = SimpleUploadedFile('c.pdf', PDF, content_type='application/pdf')
        r = self.client.post('/api/documents/', {'file': f, 'type': 'consent', 'patient_id': self.patient.id,
                                                 'appointment_id': self.appt.id}, format='multipart')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data['appointment_id'], self.appt.id)
        self.appt.refresh_from_db()
        self.assertTrue(self.appt.consent_form_url)

    def test_second_consent_for_appointment_rejected(self):
        r = self.client.post('/api/documents/', {'type': 'consent', 'patient_id': self.patient.id,
                                                 'appointment_id': self.appt.id}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertIn(str(self.placeholder.id), str(r.data))
        other = ConsentRecord.objects.create(patient=self.patient, title='loose', status='pending')
        r = self.client.patch(f'/api/documents/{other.id}/', {'appointment_id': self.appt.id}, format='json')
        self.assertEqual(r.status_code, 400)
        # non-consent documents can still be attached to the appointment
        f = SimpleUploadedFile('lab.pdf', PDF, content_type='application/pdf')
        r = self.client.post('/api/documents/', {'file': f, 'type': 'lab_result', 'patient_id': self.patient.id,
                                                 'appointment_id': self.appt.id}, format='multipart')
        self.assertEqual(r.status_code, 201, r.data)

    def test_bad_status(self):
        r = self.client.patch(self.url, {'status': 'done'}, format='json')
        self.assertEqual(r.status_code, 400)


class UnifyConsentMigrationTests(APITestCase):
    def test_merges_legacy_duplicate(self):
        mig = importlib.import_module('patients.migrations.0008_unify_appointment_consents')
        User = get_user_model()
        staff = User.objects.create_user(username='s', email='s@example.test', password='unused-test-pw',
                                         role='therapist')
        patient = Patient.objects.create(name='P', phone='1')
        appt = Appointment.objects.create(patient=patient, staff=staff,
                                          treatment=Treatment.objects.create(name='T', duration=30),
                                          date_time=timezone.now())
        placeholder = ConsentRecord.objects.create(patient=patient, appointment=appt, title='c', status='pending')
        orphan = ConsentRecord.objects.create(patient=patient, title='c', status='signed',
                                              file_url='https://example.test/c.pdf', patient_signed=True)
        # legacy state: appointment fields set directly, orphan unlinked (bypass the sync)
        ConsentRecord.objects.filter(pk=orphan.pk).update(appointment=None)
        Appointment.objects.filter(pk=appt.pk).update(consent_status='signed',
                                                      consent_form_url='https://example.test/c.pdf')
        Appointment.objects.filter(pk=appt.pk)  # noqa
        mig.forwards(apps, None)
        self.assertFalse(ConsentRecord.objects.filter(pk=placeholder.pk).exists())
        orphan.refresh_from_db(); appt.refresh_from_db()
        self.assertEqual(orphan.appointment_id, appt.id)
        self.assertEqual((appt.consent_status, appt.consent_form_url), ('signed', 'https://example.test/c.pdf'))

    def test_moves_appointment_only_file_onto_placeholder(self):
        mig = importlib.import_module('patients.migrations.0008_unify_appointment_consents')
        User = get_user_model()
        staff = User.objects.create_user(username='s2', email='s2@example.test', password='unused-test-pw',
                                         role='therapist')
        patient = Patient.objects.create(name='P2', phone='2')
        appt = Appointment.objects.create(patient=patient, staff=staff,
                                          treatment=Treatment.objects.create(name='T2', duration=30),
                                          date_time=timezone.now())
        placeholder = ConsentRecord.objects.create(patient=patient, appointment=appt, title='c', status='pending')
        Appointment.objects.filter(pk=appt.pk).update(consent_status='pending',
                                                      consent_form_url='https://example.test/only-appt.pdf')
        mig.forwards(apps, None)
        placeholder.refresh_from_db(); appt.refresh_from_db()
        self.assertEqual(placeholder.file_url, 'https://example.test/only-appt.pdf')
        self.assertEqual((placeholder.status, appt.consent_status), ('pending', 'pending'))
