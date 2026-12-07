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
from .models import StaffLeave, User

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


class LeaveConflictPreflightTests(APITestCase):
    def setUp(self):
        self.clinic = Clinic.objects.create(name='Leave clinic', status='active',
                                            trial_end=timezone.now() + datetime.timedelta(days=30))
        mk = lambda name, role: User.objects.create_user(username=name, email=f'{name}@example.test', password=PW,
                                                         role=role, clinic=self.clinic)
        self.admin = mk('lboss', 'admin')
        self.therapist = mk('lena', 'therapist')
        patient = Patient.objects.create(name='Pat', phone='1', clinic=self.clinic)
        treatment = Treatment.objects.create(name='Peel', duration=30, clinic=self.clinic)
        self.day = timezone.localdate() + datetime.timedelta(days=10)
        when = timezone.make_aware(datetime.datetime.combine(self.day, datetime.time(11, 0)))
        self.appt = Appointment.objects.create(patient=patient, staff=self.therapist, treatment=treatment,
                                               date_time=when, status='upcoming', clinic=self.clinic)
        self.client.force_authenticate(self.admin)
        self.url = f'/api/users/staff/{self.therapist.id}/leaves/'

    def test_create_no_conflict_commits_in_one_call(self):
        free = self.day + datetime.timedelta(days=5)
        r = self.client.post(self.url, {'from_date': str(free), 'to_date': str(free)}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertFalse(r.data['needs_confirmation'])
        self.assertEqual(r.data['status'], 'approved')

    def test_create_with_conflict_needs_confirmation(self):
        body = {'from_date': str(self.day), 'to_date': str(self.day)}
        r = self.client.post(self.url, body, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertTrue(r.data['needs_confirmation'])
        self.assertEqual([a['appointment_id'] for a in r.data['appointments_during_leave']], [self.appt.id])
        self.assertIsNone(r.data['leave'])
        self.assertFalse(StaffLeave.objects.exists())

        r = self.client.post(self.url, {**body, 'confirm_despite_conflicts': True}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertFalse(r.data['needs_confirmation'])
        self.assertEqual(len(r.data['appointments_during_leave']), 1)
        self.assertEqual(StaffLeave.objects.count(), 1)
        self.assertEqual(self.client.post(self.url, {**body, 'confirm_despite_conflicts': 'maybe'},
                                          format='json').status_code, 400)

    def test_pending_create_is_not_gated(self):
        r = self.client.post(self.url, {'from_date': str(self.day), 'to_date': str(self.day), 'status': 'pending'},
                             format='json')
        self.assertEqual(r.status_code, 201, r.data)

    def test_approve_and_date_move_are_gated(self):
        leave = StaffLeave.objects.create(staff=self.therapist, from_date=self.day, to_date=self.day,
                                          status='pending', created_by=self.therapist)
        url = f'{self.url}{leave.id}/'
        r = self.client.patch(url, {'status': 'approved'}, format='json')
        self.assertTrue(r.data['needs_confirmation'], r.data)
        self.assertEqual(r.data['leave']['status'], 'pending')
        leave.refresh_from_db()
        self.assertEqual(leave.status, 'pending')

        r = self.client.patch(url, {'status': 'approved', 'confirm_despite_conflicts': 'true'}, format='json')
        self.assertEqual((r.status_code, r.data['status'], r.data['needs_confirmation']), (200, 'approved', False))

        # editing only the reason of an approved leave isn't held up
        r = self.client.patch(url, {'reason': 'Family'}, format='json')
        self.assertFalse(r.data['needs_confirmation'], r.data)

        # moving it away, then back onto the appointment
        away = self.day + datetime.timedelta(days=3)
        r = self.client.patch(url, {'from_date': str(away), 'to_date': str(away)}, format='json')
        self.assertFalse(r.data['needs_confirmation'], r.data)
        r = self.client.patch(url, {'from_date': str(self.day)}, format='json')
        self.assertTrue(r.data['needs_confirmation'], r.data)
        self.assertEqual(r.data['leave']['from_date'], str(away))
        leave.refresh_from_db()
        self.assertEqual(leave.from_date, away)


class LeaveChangeNotificationTests(APITestCase):
    def setUp(self):
        self.clinic = Clinic.objects.create(name='Notify clinic', status='active',
                                            trial_end=timezone.now() + datetime.timedelta(days=30))
        mk = lambda name, role: User.objects.create_user(username=name, email=f'{name}@example.test', password=PW,
                                                         role=role, clinic=self.clinic)
        self.admin = mk('nboss', 'admin')
        self.therapist = mk('nina', 'therapist')
        self.start = timezone.localdate() + datetime.timedelta(days=20)
        self.leave = StaffLeave.objects.create(staff=self.therapist, from_date=self.start,
                                               to_date=self.start + datetime.timedelta(days=2), status='approved')
        self.url = f'/api/users/staff/{self.therapist.id}/leaves/{self.leave.id}/'
        self.client.force_authenticate(self.admin)

    def _sent(self):
        from notifications.models import Notification
        return [(n.recipient_id, n.type, n.ref, n.message) for n in Notification.objects.order_by('id')]

    def test_dates_change_on_approved_notifies_updated_reason_only_does_not(self):
        self.client.patch(self.url, {'reason': 'Trip'}, format='json')
        self.assertEqual(self._sent(), [])
        new_to = self.start + datetime.timedelta(days=5)
        r = self.client.patch(self.url, {'to_date': str(new_to)}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        [(who, type_, ref, msg)] = self._sent()
        self.assertEqual((who, type_), (self.therapist.id, 'leave_updated'))
        self.assertEqual(ref, {'leave_id': self.leave.id, 'staff_id': self.therapist.id})
        self.assertIn(new_to.strftime('%d %b %Y'), msg)

    def test_delete_approved_notifies_cancelled(self):
        r = self.client.delete(self.url)
        self.assertEqual(r.status_code, 200)
        [(who, type_, ref, msg)] = self._sent()
        self.assertEqual((who, type_, ref['leave_id']), (self.therapist.id, 'leave_cancelled', self.leave.id))
        self.assertIn('was cancelled', msg)

    def test_reject_or_unapprove_approved_notifies_cancelled(self):
        self.client.patch(self.url, {'status': 'rejected', 'review_note': 'Short-staffed'}, format='json')
        self.client.patch(self.url, {'status': 'approved', 'confirm_despite_conflicts': True}, format='json')
        self.client.patch(self.url, {'status': 'pending'}, format='json')
        sent = self._sent()
        self.assertEqual([t for _, t, _, _ in sent], ['leave_cancelled', 'leave_approved', 'leave_cancelled'])
        self.assertIn('Short-staffed', sent[0][3])
        self.assertIn('moved back to pending', sent[2][3])

    def test_pending_leave_changes_and_delete_are_silent(self):
        self.leave.status = 'pending'
        self.leave.save()
        self.client.patch(self.url, {'to_date': str(self.start + datetime.timedelta(days=4))}, format='json')
        self.client.delete(self.url)
        self.assertEqual(self._sent(), [])
