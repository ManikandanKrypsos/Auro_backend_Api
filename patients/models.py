from django.db import models

from tenants.managers import TenantManager
from django.conf import settings

MARKETING_SOURCE_CHOICES = (
    (1, 'Instagram'),
    (2, 'Website'),
    (3, 'Walk-in'),
    (4, 'Referral'),
    (5, 'WhatsApp'),
    (6, 'Other'),
)

class Patient(models.Model):
    clinic = models.ForeignKey('tenants.Clinic', on_delete=models.PROTECT, null=True, blank=True,
                               related_name='patients')   # set automatically from the logged-in user
    objects = TenantManager()                 # every query is scoped to the current clinic

    CATEGORY_CHOICES = (
        ('New', 'New'),
        ('Returning', 'Returning'),
        ('VIP', 'VIP'),
        ('Lead', 'Lead'),
    )
    GENDER_CHOICES = (
        ('Female', 'Female'),
        ('Male', 'Male'),
        ('Other', 'Other'),
    )
    SKIN_TYPE_CHOICES = (
        ('Normal', 'Normal'),
        ('Dry', 'Dry'),
        ('Oily', 'Oily'),
        ('Combination', 'Combination'),
        ('Sensitive', 'Sensitive'),
    )
    BLOOD_TYPE_CHOICES = (
        ('A+', 'A+'), ('A-', 'A-'),
        ('B+', 'B+'), ('B-', 'B-'),
        ('AB+', 'AB+'), ('AB-', 'AB-'),
        ('O+', 'O+'), ('O-', 'O-'),
    )

    # Custom patient ID
    patient_id        = models.CharField(max_length=20, unique=True, blank=True)

    # Basic info
    name              = models.CharField(max_length=100)
    phone             = models.CharField(max_length=15)
    email             = models.EmailField(blank=True, null=True)
    image             = models.TextField(blank=True)  # stores URL or uploaded file path

    # Address
    city              = models.CharField(max_length=100, blank=True)
    country           = models.CharField(max_length=100, blank=True)

    # Basic info
    gender            = models.CharField(max_length=20, choices=GENDER_CHOICES, blank=True)
    dob               = models.DateField(null=True, blank=True)

    # Medical
    blood_type        = models.CharField(max_length=10, choices=BLOOD_TYPE_CHOICES, blank=True)
    allergies         = models.TextField(blank=True)
    skin_type         = models.CharField(max_length=50, choices=SKIN_TYPE_CHOICES, blank=True)
    contraindications = models.TextField(blank=True)
    notes             = models.TextField(blank=True)

    # CRM
    category          = models.CharField(max_length=20, choices=CATEGORY_CHOICES, default='New')
    marketing_source  = models.IntegerField(
                            choices=MARKETING_SOURCE_CHOICES,
                            null=True, blank=True, default=None
                        )
    tags              = models.CharField(max_length=100, blank=True)
    created_by        = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                          related_name='created_patients')   # set automatically on create
    # The patient's treating therapist: a therapist who creates the patient is set automatically;
    # admin / reception may set or change it. They see the patient in "my patients" without a booking.
    assigned_therapist = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
                                           blank=True, related_name='assigned_patients')
    created_at        = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        if not self.patient_id:
            super().save(*args, **kwargs)
            self.patient_id = f'Aura{self.id}'
            Patient.objects.filter(id=self.id).update(patient_id=self.patient_id)
        else:
            super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.patient_id} — {self.name}'


# ── Session Notes ─────────────────────────────────────────────────────────────

class SessionNote(models.Model):
    objects = TenantManager.via('patient__clinic_id')()   # scoped to the current clinic via its parent

    patient                = models.ForeignKey(Patient, on_delete=models.CASCADE, related_name='session_notes')
    appointment            = models.OneToOneField(
                                'appointments.Appointment',
                                on_delete=models.SET_NULL,
                                null=True, blank=True,
                                related_name='session_note'
                             )
    therapist              = models.ForeignKey(
                                settings.AUTH_USER_MODEL,
                                on_delete=models.SET_NULL,
                                null=True,
                                related_name='session_notes'
                             )
    treatment_name         = models.CharField(max_length=150, blank=True)
    skin_observation       = models.TextField(blank=True)
    session_notes          = models.JSONField(default=list, blank=True)  # [{title, description}]
    products_used          = models.JSONField(default=list, blank=True)
    recommended_to_patient = models.JSONField(default=list, blank=True)
    next_treatment         = models.CharField(max_length=255, blank=True)
    before_photo           = models.TextField(blank=True)
    after_photo            = models.TextField(blank=True)
    created_at             = models.DateTimeField(auto_now_add=True)
    updated_at             = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.patient.name} — {self.treatment_name}"


# ── Consent Records ───────────────────────────────────────────────────────────

class ConsentRecord(models.Model):
    """
    A patient document. Started as consent forms only; `type` now also covers ID copies, referral
    letters, lab results and other files (see GET /api/documents/). Signing (status pending/signed,
    patient_signed, therapist_signed, signed_date) only applies to consents — other types are
    'not_required'.

    A consent linked to an appointment is THE consent for that appointment: PATCH
    /api/appointments/<id>/consent/ edits it, and Appointment.consent_status / consent_form_url are
    kept as a read-only mirror of it (see sync_appointment_consent).
    """
    objects = TenantManager.via('patient__clinic_id')()   # scoped to the current clinic via its parent

    STATUS_CHOICES = (
        ('signed',       'Signed'),
        ('pending',      'Pending'),
        ('not_required', 'No signature needed'),
    )
    TYPE_CHOICES = (
        ('consent',     'Consent form'),
        ('id_document', 'ID document'),
        ('referral',    'Referral letter'),
        ('lab_result',  'Lab result'),
        ('other',       'Other'),
    )

    patient           = models.ForeignKey(Patient, on_delete=models.CASCADE, related_name='consent_records')
    appointment       = models.ForeignKey('appointments.Appointment', on_delete=models.SET_NULL, null=True, blank=True, related_name='consent_records')
    type              = models.CharField(max_length=20, choices=TYPE_CHOICES, default='consent', db_index=True)
    title             = models.CharField(max_length=150)
    file_name         = models.CharField(max_length=255, blank=True)
    file_url          = models.TextField(blank=True)
    notes             = models.TextField(blank=True)
    status            = models.CharField(max_length=12, choices=STATUS_CHOICES, default='pending')
    patient_signed    = models.BooleanField(default=False)
    therapist_signed  = models.BooleanField(default=False)
    signed_date       = models.DateField(null=True, blank=True)
    uploaded_by       = models.ForeignKey('users.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at        = models.DateTimeField(auto_now_add=True)
    updated_at        = models.DateTimeField(auto_now=True, null=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.patient.name} — {self.title} ({self.status})"

    @property
    def has_file(self):
        return bool((self.file_url or '').strip())

    def save(self, *args, **kwargs):
        # A consent with no file attached is never "signed", whatever the sign-off flags or the
        # requested status say: it stays pending until a file exists. Enforced here so every writer
        # (/api/documents/, /api/patients/<id>/consent/, appointment consent upload) gets it.
        if self.type == 'consent' and self.status == 'signed' and not self.has_file:
            self.status = 'pending'
            self.signed_date = None
            if kwargs.get('update_fields') is not None:
                kwargs['update_fields'] = set(kwargs['update_fields']) | {'status', 'signed_date'}
        old_appointment_id = None
        if self.pk:
            old_appointment_id = (ConsentRecord._base_manager.filter(pk=self.pk)
                                  .values_list('appointment_id', flat=True).first())
        super().save(*args, **kwargs)
        # The appointment's consent_status / consent_form_url mirror its consent document.
        for appointment_id in {old_appointment_id, self.appointment_id} - {None}:
            sync_appointment_consent(appointment_id)


def appointment_consent_record(appointment_id):
    """
    The consent document for an appointment: the one the appointment consent endpoint edits and the
    appointment's consent fields mirror. Signed with a file first, then any with a file, then newest.
    """
    from django.db.models import Case, IntegerField, Q, Value, When
    has_file = Q(file_url__gt='')
    return (ConsentRecord._base_manager.filter(appointment_id=appointment_id, type='consent')
            .annotate(_rank=Case(When(has_file & Q(status='signed'), then=Value(0)),
                                 When(has_file, then=Value(1)), default=Value(2),
                                 output_field=IntegerField()))
            .order_by('_rank', '-created_at', '-id').first())


def sync_appointment_consent(appointment_id):
    """Copy the appointment's consent document state onto Appointment.consent_status / consent_form_url."""
    from django.apps import apps
    Appointment = apps.get_model('appointments', 'Appointment')
    rec = appointment_consent_record(appointment_id)
    status = 'signed' if rec is not None and rec.status == 'signed' else 'pending'
    url = (rec.file_url or '') if rec is not None else ''
    if len(url) > 500:          # Appointment.consent_form_url max_length; the document keeps the full URL
        url = ''
    Appointment._base_manager.filter(pk=appointment_id).update(consent_status=status, consent_form_url=url)


def _consent_deleted(sender, instance, **kwargs):
    if instance.type == 'consent' and instance.appointment_id:
        sync_appointment_consent(instance.appointment_id)


models.signals.post_delete.connect(_consent_deleted, sender=ConsentRecord, dispatch_uid='consent-appointment-sync')