from django.utils import timezone
from rest_framework import serializers
from .models import Appointment
from users.models import User
from patients.models import Patient
from treatments.models import Treatment, PricePlan
from rooms.models import Room
import datetime

STATUS_MAP = {
    1: 'upcoming',
    2: 'in_session',
    3: 'completed',
    4: 'cancelled',
    5: 'no_show',
}
PAYMENT_STATUS_MAP = {
    1: 'pending',
    2: 'paid',
    3: 'refunded',
}
PAYMENT_TYPE_MAP = {
    1: 'online',
    2: 'cash',
}
CONSENT_STATUS_MAP = {
    1: 'pending',
    2: 'signed',
}



def last_visits_for(patient_ids):
    """
    {patient_id: [(appointment_id, date, treatment_name), ...]} — each patient's two most
    recent completed appointments, in ONE query (two so a row can skip itself).
    """
    from django.db.models import F, Window
    from django.db.models.functions import RowNumber
    ids = {pid for pid in patient_ids if pid}
    if not ids:
        return {}
    rows = (Appointment.objects
            .filter(patient_id__in=ids, status='completed')
            .annotate(_rn=Window(RowNumber(), partition_by=[F('patient_id')],
                                 order_by=[F('date_time').desc(), F('id').desc()]))
            .filter(_rn__lte=2)
            .order_by('patient_id', '_rn')
            .values_list('patient_id', 'id', 'date_time', 'treatment__name'))
    out = {}
    for pid, aid, dt, tname in rows:
        out.setdefault(pid, []).append((aid, dt, tname))
    return out


class AppointmentListSerializer(serializers.ListSerializer):
    """many=True: looks up every row's patient last-visit in one query instead of one per row."""
    def to_representation(self, data):
        items = list(data.all() if hasattr(data, 'all') else data)
        from django.db.models import prefetch_related_objects
        # Fills in only the relations the caller's queryset didn't select_related
        prefetch_related_objects(items, 'patient', 'staff', 'treatment', 'room_fk',
                                 'price_plan', 'package', 'confirmed_by')
        self.child.context['_last_visits'] = last_visits_for(a.patient_id for a in items)
        from packages.course_links import course_links
        self.child.context['_courses'] = course_links(items)
        return super().to_representation(items)


class AppointmentSerializer(serializers.ModelSerializer):
    """Full read serializer with all nested objects."""

    # Package
    package_id         = serializers.SerializerMethodField()
    package_detail     = serializers.SerializerMethodField()

    # Date and time split
    date               = serializers.SerializerMethodField()
    time               = serializers.SerializerMethodField()

    # Status IDs
    status_id          = serializers.SerializerMethodField()
    consent_status_id  = serializers.SerializerMethodField()
    payment_status_id  = serializers.SerializerMethodField()
    confirmed_by       = serializers.SerializerMethodField()
    payment_type_id    = serializers.SerializerMethodField()

    # Patient
    patient_detail = serializers.SerializerMethodField()
    # Staff
    staff_detail   = serializers.SerializerMethodField()
    # Treatment
    treatment_detail = serializers.SerializerMethodField()
    # Room
    room_detail    = serializers.SerializerMethodField()
    # Treatment course this session belongs to (protocol + "session 3 of 6"), or null
    course         = serializers.SerializerMethodField()

    class Meta:
        model  = Appointment
        list_serializer_class = AppointmentListSerializer
        fields = [
            'id',
            'patient_detail',
            'staff_detail',
            'treatment_detail',
            'room_detail',
            'date', 'time', 'duration',
            'session_number', 'total_sessions',
            'package_id', 'package_detail',
            'course',
            'status', 'status_id',
            'patient_arrived',
            'is_confirmed', 'confirmed_at', 'confirmed_by',
            'consent_status', 'consent_status_id', 'consent_form_url',
            'payment_amount',
            'payment_status', 'payment_status_id',
            'payment_type', 'payment_type_id',
            'notes',
            'updated_at',
        ]

    def get_course(self, obj):
        cache = self.context.get('_courses')
        if cache is not None and obj.id in cache:
            return cache[obj.id]
        from packages.course_links import course_for
        return course_for(obj)

    def get_patient_detail(self, obj):
        p = obj.patient
        age = None
        if p.dob:
            today = datetime.date.today()
            age   = today.year - p.dob.year - ((today.month, today.day) < (p.dob.month, p.dob.day))
        # Last visit (excluding this appointment) — batched when serialising a list
        cache = self.context.get('_last_visits')
        if cache is None:
            cache = last_visits_for([p.id])
        last_dt = last_name = None
        for aid, dt, tname in cache.get(p.id, []):
            if aid != obj.id:
                last_dt, last_name = dt, tname
                break
        return {
            'id':           p.id,
            'patient_id':   p.patient_id,
            'name':         p.name,
            'phone':        p.phone,
            'email':        p.email,
            'gender':       p.gender,
            'age':          age,
            'image':        p.image or None,
            'last_visit':   {
                'date':      str(last_dt.date()) if last_dt else None,
                'treatment': last_name if last_dt else None,
            }
        }

    def get_staff_detail(self, obj):
        s = obj.staff
        return {
            'id':            s.id,
            'name':          s.username or s.email.split('@')[0],
            'role':          s.role,
            'specialist_area': s.specialist_area,
            'profile_image': s.profile_image or None,
        }

    def get_treatment_detail(self, obj):
        t    = obj.treatment
        plan = obj.price_plan
        return {
            'id':           t.id,
            'name':         t.name,
            'duration':     obj.duration,
            'category':     t.category,
            'price':        str(plan.price) if plan else str(obj.payment_amount or ''),
            'price_plan_id': plan.id if plan else None,
            'sessions':     plan.sessions if plan else obj.total_sessions,
        }

    def get_package_id(self, obj):
        return obj.package_id if obj.package_id else None

    def get_package_detail(self, obj):
        if not obj.package_id:
            return None
        pkg = obj.package
        if not pkg:
            return None
        return {
            'id':                  pkg.id,
            'total_sessions':      pkg.total_sessions,
            'sessions_completed':  pkg.sessions_completed,
            'sessions_remaining':  pkg.sessions_remaining,
            'status':              pkg.status,
            'status_id':           pkg.status_id,
        }

    def get_date(self, obj):
        if obj.date_time:
            from django.utils import timezone as tz
            dt = tz.localtime(obj.date_time) if tz.is_aware(obj.date_time) else obj.date_time
            return str(dt.date())
        return None

    def get_time(self, obj):
        if obj.date_time:
            import datetime
            from django.utils import timezone as tz
            dt       = tz.localtime(obj.date_time) if tz.is_aware(obj.date_time) else obj.date_time
            start    = dt.strftime('%H:%M')
            end_dt   = dt + datetime.timedelta(minutes=obj.duration or 0)
            end      = end_dt.strftime('%H:%M')
            return f"{start} - {end}"
        return None

    def get_status_id(self, obj):
        return {'upcoming':1,'in_session':2,'completed':3,'cancelled':4,'no_show':5}.get(obj.status)

    def get_consent_status_id(self, obj):
        return {'pending':1,'signed':2}.get(obj.consent_status)

    def get_confirmed_by(self, obj):
        u = obj.confirmed_by if obj.confirmed_by_id else None
        return {'id': u.id, 'name': u.username or u.email.split('@')[0]} if u else None

    def get_payment_status_id(self, obj):
        return {'pending':1,'paid':2,'refunded':3}.get(obj.payment_status)

    def get_payment_type_id(self, obj):
        return {'online':1,'cash':2}.get(obj.payment_type)

    def get_room_detail(self, obj):
        if not obj.room_fk:
            return None
        return {
            'id':         obj.room_fk.id,
            'name':       obj.room_fk.name,
            'room_type':  obj.room_fk.room_type,
        }


class AppointmentWriteSerializer(serializers.Serializer):
    """
    Used for POST and PATCH.

    Body:
    {
        "patient_id":      1,
        "staff_id":        8,
        "treatment_id":    3,
        "room_id":         1,          // optional
        "price_plan_id":   2,          // optional
        "date_time":       "2026-04-30T09:00:00",
        "duration":        60,
        "session_number":  1,
        "total_sessions":  3,
        "status":          "upcoming",
        "payment_amount":  400.00,
        "payment_status":  "paid",
        "payment_type":    "package",  // single | package
        "notes":           "Patient prefers evening slots.",
        "consent_status":  "pending"
    }
    """
    patient_id      = serializers.CharField(required=False)  # accepts DB id (41) or patient_id (Aura41)
    staff_id        = serializers.IntegerField(required=False)
    treatment_id    = serializers.IntegerField(required=False)
    room_id         = serializers.IntegerField(required=False, allow_null=True)
    price_plan_id   = serializers.IntegerField(required=True)
    date            = serializers.DateField(required=False)
    time            = serializers.CharField(required=False)  # e.g. "9:00" or "14:30"
    duration        = serializers.IntegerField(min_value=1, required=False)
    session_number  = serializers.IntegerField(min_value=1, required=False)
    total_sessions  = serializers.IntegerField(min_value=1, required=False)
    status_id        = serializers.IntegerField(required=False)
    patient_arrived  = serializers.BooleanField(required=False)
    consent_status_id = serializers.IntegerField(required=False)
    consent_form_url = serializers.URLField(required=False, allow_blank=True)
    payment_amount   = serializers.DecimalField(max_digits=10, decimal_places=2, required=False, allow_null=True)
    payment_status_id = serializers.IntegerField(required=False)
    payment_type_id  = serializers.IntegerField(required=False)
    notes           = serializers.CharField(required=False, allow_blank=True)

    def validate_patient_id(self, value):
        # Try integer DB id first, then patient_id string
        try:
            if Patient.objects.filter(id=int(value)).exists():
                return value
        except (ValueError, TypeError):
            pass
        if Patient.objects.filter(patient_id=value).exists():
            return value
        raise serializers.ValidationError(f"Patient '{value}' not found.")

    def validate_status_id(self, value):
        if value not in STATUS_MAP:
            raise serializers.ValidationError("Invalid status_id. Use 1=Upcoming, 2=In session, 3=Completed, 4=Cancelled, 5=No-show.")
        return value

    def validate_payment_status_id(self, value):
        if value not in PAYMENT_STATUS_MAP:
            raise serializers.ValidationError("Invalid payment_status_id. Use 1=Pending, 2=Paid, 3=Refunded.")
        return value

    def validate_payment_type_id(self, value):
        if value not in PAYMENT_TYPE_MAP:
            raise serializers.ValidationError("Invalid payment_type_id. Use 1=Online Payment, 2=Cash.")
        return value

    def validate_consent_status_id(self, value):
        if value not in CONSENT_STATUS_MAP:
            raise serializers.ValidationError("Invalid consent_status_id. Use 1=Pending, 2=Signed.")
        return value

    def validate_staff_id(self, value):
        staff = User.objects.filter(id=value, role__in=['therapist','reception']).first()
        if staff is None:
            raise serializers.ValidationError("Staff not found.")
        # A deactivated person can't be given new appointments; an existing appointment that already
        # has them can still be edited / completed.
        if not staff.is_active and not (self.instance is not None and self.instance.staff_id == staff.id):
            raise serializers.ValidationError("This staff member is deactivated. Choose another.")
        return value

    def validate_treatment_id(self, value):
        if not Treatment.objects.filter(id=value).exists():
            raise serializers.ValidationError("Treatment not found.")
        return value

    def validate_room_id(self, value):
        if value and not Room.objects.filter(id=value).exists():
            raise serializers.ValidationError("Room not found.")
        return value

    def validate_price_plan_id(self, value):
        if value and not PricePlan.objects.filter(id=value).exists():
            raise serializers.ValidationError("Price plan not found.")
        return value

    def _save(self, instance, validated_data):
        patient_id    = validated_data.pop('patient_id', None)
        staff_id      = validated_data.pop('staff_id', None)
        treatment_id  = validated_data.pop('treatment_id', None)
        room_id       = validated_data.pop('room_id', None)
        price_plan_id = validated_data.pop('price_plan_id', None)
        # ID fields handled below

        # Resolve treatment early so duration is available for slot conflict check
        treatment_obj = None
        if treatment_id:
            treatment_obj = Treatment.objects.get(id=treatment_id)
            validated_data['treatment'] = treatment_obj

        # Map IDs to values
        status_id         = validated_data.pop('status_id', None)
        payment_status_id = validated_data.pop('payment_status_id', None)
        payment_type_id   = validated_data.pop('payment_type_id', None)
        consent_status_id = validated_data.pop('consent_status_id', None)

        if status_id:
            validated_data['status'] = STATUS_MAP[status_id]
        if payment_status_id:
            validated_data['payment_status'] = PAYMENT_STATUS_MAP[payment_status_id]
        if payment_type_id:
            validated_data['payment_type'] = PAYMENT_TYPE_MAP[payment_type_id]
        if consent_status_id:
            validated_data['consent_status'] = CONSENT_STATUS_MAP[consent_status_id]

        # Combine date + time into date_time
        date     = validated_data.pop('date', None)
        time_str = validated_data.pop('time', None)

        if time_str:
            import datetime as dt
            from django.utils import timezone as tz
            from appointments.models import Appointment as Appt
            from treatments.models import Treatment as Treat

            # Extract start time from range format "09:00 - 10:20" or plain "09:00"
            start_time_str = time_str.strip().split('-')[0].strip()
            parts  = start_time_str.split(':')
            hour   = parts[0].zfill(2)
            minute = parts[1].strip() if len(parts) > 1 else '00'
            parsed_time = dt.datetime.strptime(f"{hour}:{minute}", '%H:%M').time()

            # Use provided date, or fall back to existing date_time date
            if date:
                use_date = date
            elif instance and instance.date_time:
                use_date = tz.localtime(instance.date_time).date() if tz.is_aware(instance.date_time) else instance.date_time.date()
            else:
                use_date = dt.date.today()

            # Reject past dates
            if use_date < dt.date.today():
                raise serializers.ValidationError({
                    'date': f'{use_date} is in the past. Please choose today or a future date.'
                })

            new_start = tz.make_aware(dt.datetime.combine(use_date, parsed_time))

            # Get duration from treatment or existing appointment
            duration = None
            if treatment_obj:
                duration = treatment_obj.duration
            elif instance:
                duration = instance.duration
            if not duration:
                duration = 60
            new_end = new_start + dt.timedelta(minutes=duration)

            # Check staff conflict
            staff = validated_data.get('staff') or (instance.staff if instance else None)
            if staff:
                qs = Appt.objects.filter(
                    staff=staff,
                    date_time__date=use_date,
                    status='upcoming'
                )
                if instance:
                    qs = qs.exclude(pk=instance.pk)
                for appt in qs:
                    appt_start = appt.date_time.replace(tzinfo=None) if not tz.is_aware(appt.date_time) else appt.date_time
                    appt_end   = appt_start + dt.timedelta(minutes=appt.duration or duration)
                    ns = new_start.replace(tzinfo=None) if tz.is_naive(new_start) else new_start
                    ne = new_end.replace(tzinfo=None) if tz.is_naive(new_end) else new_end
                    if not (ne <= appt_start or ns >= appt_end):
                        raise serializers.ValidationError({
                            'time': f'This slot ({hour}:{minute}) is already booked for the selected therapist. Please choose another time.'
                        })

            # Check room conflict
            room = validated_data.get('room_fk') or (instance.room_fk if instance else None)
            if room:
                qs = Appt.objects.filter(
                    room_fk=room,
                    date_time__date=use_date,
                    status='upcoming'
                )
                if instance:
                    qs = qs.exclude(pk=instance.pk)
                for appt in qs:
                    appt_start = appt.date_time.replace(tzinfo=None) if not tz.is_aware(appt.date_time) else appt.date_time
                    appt_end   = appt_start + dt.timedelta(minutes=appt.duration or duration)
                    ns = new_start.replace(tzinfo=None) if tz.is_naive(new_start) else new_start
                    ne = new_end.replace(tzinfo=None) if tz.is_naive(new_end) else new_end
                    if not (ne <= appt_start or ns >= appt_end):
                        raise serializers.ValidationError({
                            'time': f'This slot ({hour}:{minute}) is already booked for the selected room. Please choose another time.'
                        })

            validated_data['date_time'] = new_start

        elif date:
            # Only date changed, keep existing time
            import datetime as dt
            from django.utils import timezone as tz
            if instance and instance.date_time:
                existing_time = tz.localtime(instance.date_time).time()
            else:
                existing_time = dt.time(9, 0)
            validated_data['date_time'] = tz.make_aware(dt.datetime.combine(date, existing_time))

        package_id = validated_data.pop('package_id', None)
        if package_id:
            try:
                from packages.models import PatientPackage
                pkg = PatientPackage.objects.get(id=package_id)
                validated_data['package'] = pkg
                # Auto-calculate session number
                existing = Appointment.objects.filter(package=pkg).count()
                validated_data['session_number'] = existing + 1
                validated_data['total_sessions'] = pkg.total_sessions
            except Exception:
                pass

        if patient_id:
            try:
                validated_data['patient'] = Patient.objects.get(id=patient_id)
            except (Patient.DoesNotExist, ValueError):
                validated_data['patient'] = Patient.objects.get(patient_id=patient_id)
        if staff_id:
            validated_data['staff'] = User.objects.get(id=staff_id)
        # treatment already set above via treatment_obj
        if treatment_obj and 'duration' not in validated_data:
            validated_data['duration'] = treatment_obj.duration
        if room_id is not None:
            validated_data['room_fk'] = Room.objects.get(id=room_id) if room_id else None
        if price_plan_id is not None:
            validated_data['price_plan'] = PricePlan.objects.get(id=price_plan_id) if price_plan_id else None
            # Auto set payment_amount from price plan
            if price_plan_id and 'payment_amount' not in validated_data:
                try:
                    plan = PricePlan.objects.get(id=price_plan_id)
                    validated_data['payment_amount'] = plan.price
                except Exception:
                    pass

        # Fallback: set payment_amount from treatment price if still not set
        if not validated_data.get('payment_amount') and treatment_obj and treatment_obj.price:
            validated_data['payment_amount'] = treatment_obj.price

        if instance is None:
            return Appointment.objects.create(**validated_data)
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()
        return instance

    def create(self, validated_data):
        return self._save(None, validated_data)

    def update(self, instance, validated_data):
        return self._save(instance, validated_data)


class AvailableSlotsSerializer(serializers.Serializer):
    """
    GET /api/appointments/available-slots/
    ?staff_id=8&date=2026-04-30&duration=60
    """
    staff_id = serializers.IntegerField()
    date     = serializers.DateField()
    duration = serializers.IntegerField(default=60)