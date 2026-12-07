"""
A therapist's patients: those they have (or had) appointments with, added themselves, or are the
assigned (treating) therapist of. Admin / reception see every patient.
"""
from django.db.models import Q


def therapist_patients_q(user, prefix=''):
    """Q for "this therapist's patients". prefix: the path to the patient, e.g. 'patient__'."""
    from appointments.models import Appointment
    treated = Appointment.objects.filter(staff_id=user.pk).values('patient_id')
    return (Q(**{f'{prefix}id__in': treated}) | Q(**{f'{prefix}created_by_id': user.pk})
            | Q(**{f'{prefix}assigned_therapist_id': user.pk}))


def can_access_patient(user, patient):
    if getattr(user, 'role', '') != 'therapist':
        return True
    if user.pk in (patient.created_by_id, patient.assigned_therapist_id):
        return True
    from appointments.models import Appointment
    return Appointment.objects.filter(staff_id=user.pk, patient=patient).exists()
