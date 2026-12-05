import datetime

from django.utils import timezone
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from appointments.models import Appointment
from notifications.models import DeviceToken
from packages.models import PlannedSession, TreatmentCourse
from patients.models import Patient
from tenants.models import Clinic
from treatments.models import Treatment
from .models import User

PW = 'Unused-test-pw-123'


class StaffDeactivationTests(APITestCase):
    def setUp(self):
        self.clinic = Clinic.objects.create(name='Test clinic', status='active',
                                            trial_end=timezone.now() + datetime.timedelta(days=30))
        mk = lambda name, role: User.objects.create_user(username=name, email=f'{name}@example.test', password=PW,
                                                         role=role, clinic=self.clinic)
        self.admin = mk('boss', 'admin')
        self.therapist = mk('tina', 'therapist')
        self.other = mk('omar', 'therapist')
        self.patient = Patient.objects.create(name='Pat', phone='1', clinic=self.clinic)
        self.treatment = Treatment.objects.create(name='Peel', duration=30, clinic=self.clinic)
        now = timezone.now()
        appt = lambda when, status: Appointment.objects.create(
            patient=self.patient, staff=self.therapist, treatment=self.treatment, date_time=when, status=status,
            clinic=self.clinic)
        self.future = appt(now + datetime.timedelta(days=2), 'upcoming')
        self.in_session = appt(now - datetime.timedelta(minutes=10), 'in_session')
        self.past = appt(now - datetime.timedelta(days=5), 'completed')
        course = TreatmentCourse.objects.create(patient=self.patient, treatment=self.treatment, status='active')
        PlannedSession.objects.create(course=course, session_number=3, staff=self.therapist,
                                      planned_date=timezone.localdate() + datetime.timedelta(days=14))
        DeviceToken.objects.create(user=self.therapist, token='tina-phone', platform='android')
        self.client.force_authenticate(self.admin)
        self.base = f'/api/users/staff/{self.therapist.id}/'

    def _login(self, user):
        self.client.force_authenticate(None)
        return self.client.post('/api/users/login/', {'email': user.email, 'password': PW}, format='json')

    def test_upcoming_work_preview_and_deactivate(self):
        r = self.client.get(self.base + 'upcoming-work/')
        self.assertEqual(r.status_code, 200)
        self.assertEqual((r.data['upcoming_appointments_count'], r.data['in_session_appointments_count'],
                          r.data['planned_course_sessions_count']), (1, 1, 1))
        self.assertTrue(r.data['is_active'])

        r = self.client.post(self.base + 'deactivate/')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertFalse(r.data['is_active'])
        self.assertEqual(r.data['upcoming_appointments_count'], 1)
        self.assertEqual(r.data['upcoming_appointments'][0]['appointment_id'], self.future.id)
        self.therapist.refresh_from_db()
        self.assertFalse(self.therapist.is_active)
        self.assertFalse(DeviceToken.objects.get(token='tina-phone').is_active)
        # nothing was cancelled or reassigned
        self.future.refresh_from_db()
        self.assertEqual((self.future.status, self.future.staff_id), ('upcoming', self.therapist.id))
        # idempotent
        r = self.client.post(self.base + 'deactivate/')
        self.assertIn('already', r.data['message'])

    def test_login_and_tokens_blocked_then_reactivate(self):
        r = self._login(self.therapist)
        self.assertEqual(r.status_code, 200, r.data)
        access = str(RefreshToken.for_user(self.therapist).access_token)
        self.client.force_authenticate(self.admin)
        self.client.post(self.base + 'deactivate/')

        self.assertEqual(self._login(self.therapist).status_code, 403)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {access}')
        self.assertEqual(self.client.get('/api/users/me/').status_code, 401)
        self.client.credentials()

        self.client.force_authenticate(self.admin)
        r = self.client.post(self.base + 'reactivate/')
        self.assertTrue(r.data['is_active'])
        self.assertEqual(self._login(self.therapist).status_code, 200)

    def test_patch_and_delete(self):
        r = self.client.patch(self.base, {'is_active': False}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertFalse(r.data['is_active'])
        self.assertIn('upcoming_appointments_count', r.data)
        r = self.client.patch(self.base, {'is_active': 'maybe'}, format='json')
        self.assertEqual(r.status_code, 400)
        self.client.patch(self.base, {'is_active': True}, format='json')
        r = self.client.delete(self.base)
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.data['is_active'])
        self.assertTrue(User.objects.filter(pk=self.therapist.pk).exists())   # never a hard delete

    def test_staff_list_status_filter(self):
        self.client.post(self.base + 'deactivate/')
        ids = lambda r: {u['id'] for u in r.data}
        self.assertEqual(ids(self.client.get('/api/users/staff/')), {self.other.id})
        self.assertEqual(ids(self.client.get('/api/users/staff/?status=inactive')), {self.therapist.id})
        r = self.client.get('/api/users/staff/?status=all')
        self.assertEqual({(u['id'], u['is_active']) for u in r.data},
                         {(self.therapist.id, False), (self.other.id, True)})
        self.assertEqual(self.client.get('/api/users/staff/?status=gone').status_code, 400)

    def test_cannot_book_but_existing_appointments_still_work(self):
        self.client.post(self.base + 'deactivate/')
        r = self.client.patch(f'/api/appointments/{self.in_session.id}/status/', {'status': 'completed'},
                              format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.in_session.refresh_from_db()
        self.assertEqual(self.in_session.status, 'completed')

        from appointments.serializers import AppointmentWriteSerializer
        s = AppointmentWriteSerializer(data={'staff_id': self.therapist.id})
        s.is_valid()
        self.assertIn('staff_id', s.errors)
        s = AppointmentWriteSerializer(self.future, data={'staff_id': self.therapist.id, 'notes': 'x'}, partial=True)
        s.is_valid()
        self.assertNotIn('staff_id', s.errors)

        r = self.client.get(f'/api/appointments/available-slots/?staff_id={self.therapist.id}'
                            f'&service_id={self.treatment.id}&month={timezone.localdate():%Y-%m}')
        self.assertEqual((r.status_code, r.data.get('code')), (400, 'staff_inactive'))

    def test_schedule_keeps_deactivated_therapist_with_appointments(self):
        self.client.post(self.base + 'deactivate/')
        day = timezone.localtime(self.future.date_time).date()
        r = self.client.get(f'/api/schedule/day/?date={day}')
        self.assertEqual(r.status_code, 200, r.data)
        cols = {c['staff_id']: c for c in r.data['staff']}
        self.assertIn(self.therapist.id, cols)
        self.assertEqual((cols[self.therapist.id]['is_active'], cols[self.therapist.id]['unavailable_reason']),
                         (False, 'staff_inactive'))
        other_day = day + datetime.timedelta(days=1)
        r = self.client.get(f'/api/schedule/day/?date={other_day}')
        self.assertNotIn(self.therapist.id, {c['staff_id'] for c in r.data['staff']})
