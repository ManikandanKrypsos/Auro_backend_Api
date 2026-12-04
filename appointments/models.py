from django.db import models

from tenants.managers import TenantManager
from users.models import User
from patients.models import Patient
from treatments.models import Treatment, PricePlan
from rooms.models import Room


class Appointment(models.Model):
    clinic = models.ForeignKey('tenants.Clinic', on_delete=models.PROTECT, null=True, blank=True,
                               related_name='appointments')   # set automatically from the logged-in user
    objects = TenantManager()                 # every query is scoped to the current clinic

    STATUS_CHOICES = (
        ('upcoming',   'Upcoming'),
        ('in_session', 'In Session'),
        ('completed',  'Completed'),
        ('cancelled',  'Cancelled'),
        ('no_show',    'No-show'),
    )

    PAYMENT_STATUS_CHOICES = (
        ('pending',  'Pending'),
        ('paid',     'Paid'),
        ('refunded', 'Refunded'),
    )

    PAYMENT_TYPE_CHOICES = (
        ('online', 'Online Payment'),
        ('cash',   'Cash'),
    )

    CONSENT_STATUS_CHOICES = (
        ('pending',  'Pending'),
        ('signed',   'Signed'),
    )

    # Core
    patient         = models.ForeignKey(Patient, on_delete=models.CASCADE, related_name='appointments')
    staff           = models.ForeignKey(User, on_delete=models.CASCADE, related_name='appointments')
    treatment       = models.ForeignKey(Treatment, on_delete=models.CASCADE, related_name='appointments')
    room_fk         = models.ForeignKey(Room, on_delete=models.SET_NULL, null=True, blank=True, related_name='appointments', db_column='room_fk_id')
    price_plan      = models.ForeignKey(PricePlan, on_delete=models.SET_NULL, null=True, blank=True)

    # Scheduling
    date_time       = models.DateTimeField()
    duration        = models.PositiveIntegerField(help_text="Duration in minutes", default=60)

    # Session tracking (for packages)
    session_number  = models.PositiveIntegerField(default=1)
    total_sessions  = models.PositiveIntegerField(default=1)

    # Status
    status          = models.CharField(max_length=20, choices=STATUS_CHOICES, default='upcoming')
    patient_arrived = models.BooleanField(default=False)

    # Confirmation with the patient (courtesy call / SMS) — separate from status.
    # New bookings start unconfirmed; moving the appointment to another date / time un-confirms it.
    is_confirmed    = models.BooleanField(default=False, db_index=True)
    confirmed_at    = models.DateTimeField(null=True, blank=True)
    confirmed_by    = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')

    # Consent
    consent_status  = models.CharField(max_length=20, choices=CONSENT_STATUS_CHOICES, default='pending')
    consent_form_url = models.URLField(max_length=500, blank=True)   # mirror of the appointment's consent document

    # Payment
    payment_amount  = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    payment_status  = models.CharField(max_length=20, choices=PAYMENT_STATUS_CHOICES, default='pending')
    payment_type    = models.CharField(max_length=20, choices=PAYMENT_TYPE_CHOICES, default='cash')

    # Notes
    package         = models.ForeignKey(
                        'packages.PatientPackage',
                        on_delete=models.SET_NULL,
                        null=True, blank=True,
                        related_name='appointments'
                    )
    notes           = models.TextField(blank=True)

    updated_at      = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['date_time']
        indexes = [models.Index(fields=['clinic', 'date_time'], name='appt_clinic_datetime')]   # date-range lists

    def save(self, *args, **kwargs):
        if self.pk and self.is_confirmed:
            old = type(self)._base_manager.filter(pk=self.pk).values_list('date_time', flat=True).first()
            if old is not None and old != self.date_time:          # rescheduled → confirm again
                self.is_confirmed, self.confirmed_at, self.confirmed_by = False, None, None
                if kwargs.get('update_fields') is not None:
                    kwargs['update_fields'] = set(kwargs['update_fields']) | {'is_confirmed', 'confirmed_at', 'confirmed_by'}
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.patient.name} — {self.treatment.name} @ {self.date_time}"