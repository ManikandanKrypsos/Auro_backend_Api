import datetime

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from appointments.models import Appointment
from patients.models import Patient
from tenants.models import Clinic
from treatments.models import Treatment
from users.models import User
from .models import PlannedSession, TreatmentCourse


class PlanGenerateModeTests(TestCase):
    def setUp(self):
        clinic = Clinic.objects.create(name='Plan clinic', status='active',
                                       trial_end=timezone.now() + datetime.timedelta(days=30))
        self.admin = User.objects.create_user(username='padmin', email='padmin@example.test',
                                              password='Unused-test-pw-123', role='admin', clinic=clinic)
        self.patient = Patient.objects.create(name='Pat', phone='1', clinic=clinic)
        self.treatment = Treatment.objects.create(name='Peel', duration=30, clinic=clinic)
        self.course = TreatmentCourse.objects.create(patient=self.patient, treatment=self.treatment, status='active')
        self.client = APIClient()
        self.client.force_authenticate(self.admin)
        self.url = f'/api/courses/{self.course.id}/plan/generate/'
        self.start = timezone.localdate() + datetime.timedelta(days=7)

    def _gen(self, **body):
        body = {'every_value': 1, 'every_unit': 'weeks', **body}
        return self.client.post(self.url, body, format='json')

    def _plan(self):
        return list(PlannedSession.objects.filter(course=self.course).order_by('session_number')
                    .values_list('session_number', 'planned_date', 'appointment_id'))

    def test_regenerate_replaces_instead_of_stacking(self):
        r = self._gen(start_date=str(self.start), count=5)
        self.assertEqual(r.status_code, 201, r.data)
        r = self._gen(start_date=str(self.start), count=4)
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data['plan_change'], {'mode': 'replace', 'removed': 5, 'added': 4})
        self.assertEqual([n for n, _, _ in self._plan()], [1, 2, 3, 4])

    def test_regenerate_keeps_booked_and_completed_sessions(self):
        self._gen(start_date=str(self.start), count=4)
        when = timezone.now() - datetime.timedelta(days=1)
        done = Appointment.objects.create(patient=self.patient, treatment=self.treatment, staff=self.admin,
                                          date_time=when, status='completed', clinic=self.patient.clinic)
        booked = Appointment.objects.create(patient=self.patient, treatment=self.treatment, staff=self.admin,
                                            date_time=when + datetime.timedelta(days=20), status='upcoming',
                                            clinic=self.patient.clinic)
        PlannedSession.objects.filter(course=self.course, session_number=1).update(appointment=done)
        PlannedSession.objects.filter(course=self.course, session_number=3).update(appointment=booked)

        later = self.start + datetime.timedelta(days=30)
        r = self._gen(start_date=str(later), count=3)
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data['plan_change']['removed'], 2)          # sessions 2 and 4 (unbooked)
        plan = self._plan()
        self.assertEqual([n for n, _, _ in plan], [1, 2, 3, 4, 5])     # 1 and 3 kept, 2/4/5 new
        kept = {n: a for n, _, a in plan if a}
        self.assertEqual(kept, {1: done.id, 3: booked.id})
        self.assertEqual({n: d for n, d, a in plan if not a}[2], later)

    def test_append_adds_after_last(self):
        self._gen(start_date=str(self.start), count=3)
        r = self._gen(mode='append', count=2)
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data['plan_change'], {'mode': 'append', 'removed': 0, 'added': 2})
        plan = self._plan()
        self.assertEqual([n for n, _, _ in plan], [1, 2, 3, 4, 5])
        self.assertEqual(plan[3][1], self.start + datetime.timedelta(weeks=3))   # one interval after the last

    def test_validation(self):
        self.assertEqual(self._gen(mode='stack', start_date=str(self.start), count=2).status_code, 400)
        self.assertEqual(self._gen(count=2).status_code, 400)                     # replace needs start_date
        self.assertEqual(self._gen(start_date=str(self.start)).status_code, 400)  # no package → count required
