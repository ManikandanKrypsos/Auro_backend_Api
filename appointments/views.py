import datetime
from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_date
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from users.permissions import IsAdmin, IsAdminOrReception
from .models import Appointment
from .serializers import AppointmentSerializer, AppointmentWriteSerializer
from users.models import User
from treatments.models import Treatment


def _build_month_availability(staff, treatment, month_str, room=None):
    """
    Build full month availability. Every call reads fresh from DB — no caching.
    Priority order:
    1. Past dates                → is_working_day: false
    2. Clinic explicitly closed  → is_working_day: false
    3. Planned clinic holiday    → is_working_day: false
    4. Staff not scheduled       → is_working_day: false
    5. Staff on leave            → is_working_day: false
    6. Generate slots using tighter of clinic+staff hours
       - Break times → booked
       - Existing appointments (staff/room) → booked
       - Otherwise → available
    """
    import calendar
    from django.utils import timezone as dj_tz
    from users.models import StaffWorkingHours, StaffLeave, StaffBreakTime
    from clinic.models import ClinicHours, PlannedClosure

    duration  = treatment.duration
    dur_delta = datetime.timedelta(minutes=duration)
    today     = datetime.date.today()

    now_local = datetime.datetime.now()

    year, month = map(int, month_str.split('-'))
    _, days_in_month = calendar.monthrange(year, month)

    # ── Clinic hours — read fresh every call ──────────────────────────────────
    clinic_hours = {}
    for ch in ClinicHours.objects.all():
        if ch.is_open and ch.open_time and ch.close_time:
            clinic_hours[ch.day] = (ch.open_time, ch.close_time)
        else:
            clinic_hours[ch.day] = 'closed'

    # ── Planned holidays ──────────────────────────────────────────────────────
    clinic_closure_dates = set()
    for pc in PlannedClosure.objects.all():
        d = pc.from_date
        while d <= pc.to_date:
            clinic_closure_dates.add(d)
            d += datetime.timedelta(days=1)

    # ── Staff working hours ───────────────────────────────────────────────────
    staff_working_hours = {
        wh.day: (wh.start_time, wh.end_time)
        for wh in StaffWorkingHours.objects.filter(staff=staff)
    }

    # ── Staff leaves ──────────────────────────────────────────────────────────
    staff_leave_dates = set()
    for leave in StaffLeave.objects.filter(staff=staff, status='approved'):
        d = leave.from_date
        while d <= leave.to_date:
            staff_leave_dates.add(d)
            d += datetime.timedelta(days=1)

    # ── Staff breaks ──────────────────────────────────────────────────────────
    staff_break_ranges = [
        (bt.start_time, bt.end_time)
        for bt in StaffBreakTime.objects.filter(staff=staff)
    ]

    # ── Booked appointments — convert to local naive for comparison ───────────
    def to_local_naive(dt):
        if dt.tzinfo:
            try:
                return dj_tz.localtime(dt).replace(tzinfo=None)
            except Exception:
                return dt.replace(tzinfo=None)
        return dt

    staff_booked_ranges = []
    for appt_dt, appt_dur in Appointment.objects.filter(
        staff=staff,
        date_time__year=year,
        date_time__month=month,
        status='upcoming'
    ).values_list('date_time', 'duration'):
        s = to_local_naive(appt_dt)
        staff_booked_ranges.append((s, s + datetime.timedelta(minutes=max(appt_dur, duration))))

    room_booked_ranges = []
    if room:
        for appt_dt, appt_dur in Appointment.objects.filter(
            room_fk=room,
            date_time__year=year,
            date_time__month=month,
            status='upcoming'
        ).values_list('date_time', 'duration'):
            s = to_local_naive(appt_dt)
            room_booked_ranges.append((s, s + datetime.timedelta(minutes=max(appt_dur, duration))))

    DAY_MAP = {0:'Mon', 1:'Tue', 2:'Wed', 3:'Thu', 4:'Fri', 5:'Sat', 6:'Sun'}

    dates = []
    for day_num in range(1, days_in_month + 1):
        date     = datetime.date(year, month, day_num)
        day_abbr = DAY_MAP[date.weekday()]

        def closed():
            dates.append({'date': str(date), 'is_working_day': False,
                          'has_availability': False, 'slots': []})

        # 1. Past
        if date < today:
            closed(); continue

        # 2. Clinic closed (explicitly set to closed)
        clinic_val = clinic_hours.get(day_abbr)
        if clinic_val == 'closed':
            closed(); continue

        # 3. Holiday
        if date in clinic_closure_dates:
            closed(); continue

        # 4. Staff not working
        if day_abbr not in staff_working_hours:
            closed(); continue

        # 5. Staff on leave
        if date in staff_leave_dates:
            closed(); continue

        # Effective hours
        staff_open, staff_close = staff_working_hours[day_abbr]
        if clinic_val and clinic_val != 'closed':
            clinic_open, clinic_close = clinic_val
            effective_open  = max(clinic_open,  staff_open)
            effective_close = min(clinic_close, staff_close)
        else:
            # Clinic hours not configured → use staff hours only
            effective_open  = staff_open
            effective_close = staff_close

        slot_start = datetime.datetime.combine(date, effective_open)
        slot_end   = datetime.datetime.combine(date, effective_close)

        # For today, start from current time
        if date == today:
            now_rounded = now_local.replace(second=0, microsecond=0)
            if now_rounded > slot_start:
                slot_start = now_rounded

        slots   = []
        current = slot_start
        while current + dur_delta <= slot_end:
            if date == today and current <= now_local:
                current += dur_delta
                continue

            slot_end_time = current + dur_delta

            staff_conflict = any(
                not (slot_end_time <= bs or current >= be)
                for bs, be in staff_booked_ranges
            )
            room_conflict = room and any(
                not (slot_end_time <= bs or current >= be)
                for bs, be in room_booked_ranges
            )
            break_conflict = any(
                not (slot_end_time.time() <= bs or current.time() >= be)
                for bs, be in staff_break_ranges
            )

            status = 'booked' if (staff_conflict or room_conflict or break_conflict) else 'available'
            slots.append({
                'time':   f"{current.strftime('%H:%M')} - {slot_end_time.strftime('%H:%M')}",
                'status': status,
            })
            current += dur_delta

        has_availability = any(s['status'] == 'available' for s in slots)
        dates.append({
            'date':             str(date),
            'is_working_day':   True,
            'has_availability': has_availability,
            'slots':            slots,
        })

    return dates


def _update_patient_category(patient):
    """Auto-update patient category based on completed treatment count."""
    if not patient:
        return
    if patient.category == 'VIP':
        return
    completed_count = Appointment.objects.filter(
        patient=patient,
        status='completed'
    ).values('treatment').distinct().count()
    if completed_count > 1:
        patient.category = 'Returning'
        patient.save()


APPOINTMENT_ORDERINGS = ('date_time', '-date_time', 'created_at', '-created_at')


def date_range(request, qs):
    """
    ?start_date= / ?end_date= (aliases date_from / date_to), YYYY-MM-DD, both inclusive, either optional,
    on the appointment's clinic-local date (uses the clinic+date_time index).
    Returns (qs, None) or (qs, 400 response) for a bad date or start after end.
    """
    from payments.metrics import day_start
    from utils.api_errors import validation_error
    params = request.query_params
    raw = {'start_date': params.get('start_date') or params.get('date_from'),
           'end_date':   params.get('end_date') or params.get('date_to')}
    errors, bounds = {}, {}
    for key, value in raw.items():
        if value:
            try:
                parsed = parse_date(str(value).strip())
            except ValueError:                  # well-formed but impossible, e.g. 2026-13-01
                parsed = None
            if not parsed:
                errors[key] = 'Use YYYY-MM-DD (a real date).'
            bounds[key] = parsed
    if not errors and bounds.get('start_date') and bounds.get('end_date') \
            and bounds['start_date'] > bounds['end_date']:
        errors['start_date'] = 'Must be on or before end_date.'
    if errors:
        return qs, validation_error(errors)
    if bounds.get('start_date'):
        qs = qs.filter(date_time__gte=day_start(bounds['start_date']))
    if bounds.get('end_date'):
        qs = qs.filter(date_time__lt=day_start(bounds['end_date'] + datetime.timedelta(days=1)))
    return qs, None


def ordered_page(request, qs):
    """?ordering= (date_time default) + optional ?page/?page_size — shared by the appointment list endpoints."""
    from utils.pagination import paginate
    ordering = request.query_params.get('ordering', '').strip()
    if ordering and ordering not in APPOINTMENT_ORDERINGS:
        return Response({'ordering': 'Use date_time, -date_time, created_at or -created_at.'}, status=400)
    qs = qs.select_related('patient', 'staff', 'treatment', 'room_fk', 'price_plan', 'package', 'confirmed_by').order_by(ordering or 'date_time', 'id')
    return paginate(request, qs, lambda rows: AppointmentSerializer(rows, many=True).data)


class AppointmentListView(APIView):
    """
    GET  /api/appointments/           — list all appointments
         ?date=2026-04-30             filter by date
         ?start_date=2026-04-01       range start, inclusive (alias: date_from)
         ?end_date=2026-04-30         range end, inclusive (alias: date_to)
                                      — on the appointment's own date (clinic local time); bad dates → 400
         ?staff_id=8                  filter by staff
         ?status=upcoming             filter by status
         ?search=patient_name         search by patient name
         ?today=true                  today's appointments only
         ?ordering=-date_time         date_time (default) | -date_time | created_at | -created_at
         ?page=1&page_size=20         optional pagination (max 100) → {count, page, page_size, total_pages, results}

    POST /api/appointments/           — create appointment
    """
    def get_permissions(self):
        return [IsAuthenticated()]

    def get(self, request):
        from django.db.models import Q
        qs = Appointment.objects.select_related(
            'patient', 'staff', 'treatment', 'room_fk', 'price_plan', 'confirmed_by'
        ).all()

        # Filter by role — fetch fresh from DB to ensure role is loaded
        from users.models import User as UserModel
        try:
            current_user = UserModel.objects.get(pk=request.user.pk)
            user_role    = current_user.role or ''
        except Exception:
            user_role = ''

        if user_role == 'therapist':
            qs = qs.filter(staff_id=request.user.pk)

        today      = request.query_params.get('today')
        date       = request.query_params.get('date')
        staff_id   = request.query_params.get('staff_id')
        status     = request.query_params.get('status')
        consent    = request.query_params.get('consent_status')
        payment_st = request.query_params.get('payment_status')
        search     = request.query_params.get('search', '').strip()

        if today == 'true':
            today_date = timezone.now().date()
            qs = qs.filter(date_time__date=today_date)
        if date:
            parsed = parse_date(date)
            if parsed:
                qs = qs.filter(date_time__date=parsed)
        qs, range_error = date_range(request, qs)
        if range_error:
            return range_error
        if staff_id:
            qs = qs.filter(staff__id=staff_id)
        if status:
            qs = qs.filter(status=status)
        if consent:
            qs = qs.filter(consent_status=consent)
        confirmed = request.query_params.get('is_confirmed')
        if confirmed in ('true', 'false'):
            qs = qs.filter(is_confirmed=(confirmed == 'true'))
        if payment_st:
            qs = qs.filter(payment_status=payment_st)
        package_id = request.query_params.get('package_id')
        if package_id:
            qs = qs.filter(package_id=package_id)
        if search:
            qs = qs.filter(
                Q(patient__name__icontains=search) |
                Q(treatment__name__icontains=search)
            )

        return ordered_page(request, qs.distinct())

    def post(self, request):
        serializer = AppointmentWriteSerializer(data=request.data)
        if serializer.is_valid():
            data      = serializer.validated_data
            treatment = data.get('treatment')
            duration  = data.get('duration') or (treatment.duration if treatment else 60)

            # Get staff and date_time directly from request data
            import datetime
            from users.models import User as StaffUser
            from treatments.models import Treatment as TreatmentModel

            # Get staff
            staff    = None
            staff_id = request.data.get('staff_id')
            if staff_id:
                try:
                    staff = StaffUser.objects.get(id=staff_id)
                except Exception:
                    pass

            # Get treatment and duration directly from DB
            treatment_obj = None
            treatment_id  = request.data.get('treatment_id')
            if treatment_id:
                try:
                    treatment_obj = TreatmentModel.objects.get(id=treatment_id)
                except Exception:
                    pass

            duration = int(request.data.get('duration') or 0) or \
                       (treatment_obj.duration if treatment_obj else 60)

            # Build date_time from date + time - timezone aware
            req_date       = request.data.get('date')
            req_time       = str(request.data.get('time', ''))
            req_time_start = req_time.split('-')[0].strip() if req_time else None
            date_time      = None
            from django.utils import timezone as tz
            if req_date and req_time_start:
                try:
                    naive     = datetime.datetime.strptime(f"{req_date} {req_time_start}", '%Y-%m-%d %H:%M')
                    date_time = tz.make_aware(naive)
                except Exception:
                    pass

            # ── Past time check ───────────────────────────────────────────────
            if date_time:
                if date_time < tz.now():
                    return Response({
                        'error': f"Cannot book an appointment in the past. "
                                 f"The selected time {tz.localtime(date_time).strftime('%d %b %Y %H:%M')} has already passed."
                    }, status=400)
            # ─────────────────────────────────────────────────────────────────

            # ── Conflict checks (clinic, staff, breaks, leave, staff + room double booking) ──
            if date_time and duration:
                from rooms.models import Room
                from .conflicts import find_conflict
                room_obj = None
                room_id  = request.data.get('room_id')
                if room_id:
                    room_obj = Room.objects.filter(id=room_id).first()
                clash = find_conflict(date_time, duration, staff=staff, room=room_obj, treatment=treatment_obj)
                if clash:
                    return Response(clash, status=409)
            # ─────────────────────────────────────────────────────────────────

            appt = serializer.save()
            from notifications import service as notify
            notify.appointment_booked(appt, request.user)
            if getattr(settings, 'CELERY_ENABLED', False):
                try:
                    from .tasks import send_booking_confirmation
                    send_booking_confirmation.delay(appt.id)
                except Exception:
                    pass
            _update_patient_category(appt.patient)

            # Auto-create pending ConsentRecord when appointment is booked
            try:
                from patients.models import ConsentRecord
                ConsentRecord.objects.get_or_create(
                    patient=appt.patient,
                    appointment=appt,
                    defaults={
                        'title':            f"Consent — {appt.treatment.name if appt.treatment else 'Treatment'}",
                        'file_name':        '',
                        'file_url':         '',
                        'status':           'pending',
                        'patient_signed':   False,
                        'therapist_signed': False,
                    }
                )
            except Exception:
                pass

            return Response(AppointmentSerializer(appt).data, status=201)
        return Response(serializer.errors, status=400)


class AppointmentDetailView(APIView):
    """
    GET    /api/appointments/<id>/
    PATCH  /api/appointments/<id>/
    DELETE /api/appointments/<id>/
    """
    def get_permissions(self):
        if self.request.method in ['PATCH', 'PUT', 'DELETE']:
            return [IsAdminOrReception()]
        return [IsAuthenticated()]

    def _get(self, pk):
        try:
            return Appointment.objects.select_related(
                'patient', 'staff', 'treatment', 'room_fk', 'price_plan', 'confirmed_by'
            ).get(pk=pk)
        except Appointment.DoesNotExist:
            return None

    def get(self, request, pk):
        appt = self._get(pk)
        if not appt or (getattr(request.user, 'role', '') == 'therapist' and appt.staff_id != request.user.pk):
            return Response({'error': 'Appointment not found.'}, status=404)
        return Response(AppointmentSerializer(appt).data)

    def _update(self, request, pk):
        appt = self._get(pk)
        if not appt:
            return Response({'error': 'Appointment not found.'}, status=404)
        if str(request.data.get('status_id', '')) == '5' and appt.date_time > timezone.now():
            return Response({'error': "An appointment can only be marked as a no-show once its start time has passed.",
                             'code': 'not_started'}, status=400)
        clash = self._reschedule_conflict(appt, request.data)
        if clash:
            return Response(clash, status=409)
        confirm = request.data.get('is_confirmed')
        if confirm is not None and str(confirm).lower() not in ('true', 'false', '1', '0'):
            return Response({'is_confirmed': ['Must be true or false.']}, status=400)
        serializer = AppointmentWriteSerializer(appt, data=request.data, partial=True)
        if serializer.is_valid():
            before = (appt.staff_id, appt.date_time, appt.status)
            appt = serializer.save()
            from notifications import service as notify
            notify.appointment_changed(before, appt, request.user)
            if confirm is not None and 'date' not in request.data and 'time' not in request.data:
                set_confirmed(appt, str(confirm).lower() in ('true', '1'), request.user)
            return Response(AppointmentSerializer(appt).data)
        return Response(serializer.errors, status=400)

    SLOT_FIELDS = ('date', 'time', 'staff_id', 'room_id', 'duration', 'treatment_id')

    def _reschedule_conflict(self, appt, data):
        """Re-check conflicts if the slot (date/time/staff/room/duration/treatment) changes."""
        if not any(f in data for f in self.SLOT_FIELDS):
            return None
        if appt.status not in ('upcoming', 'in_session'):
            return None
        from rooms.models import Room
        from .conflicts import find_conflict

        local = timezone.localtime(appt.date_time)
        day   = parse_date(str(data['date'])) if data.get('date') else local.date()
        t     = local.time()
        if data.get('time'):
            try:
                t = datetime.datetime.strptime(str(data['time']).split('-')[0].strip(), '%H:%M').time()
            except ValueError:
                return None   # let the serializer report the bad value
        if not day:
            return None
        start = timezone.make_aware(datetime.datetime.combine(day, t))

        staff = appt.staff
        if data.get('staff_id'):
            staff = User.objects.filter(id=data['staff_id']).first() or staff
        room = appt.room_fk
        if 'room_id' in data:
            room = Room.objects.filter(id=data['room_id']).first() if data['room_id'] else None

        duration = appt.duration
        treatment = appt.treatment
        if data.get('treatment_id'):
            treatment = Treatment.objects.filter(id=data['treatment_id']).first() or treatment
        if data.get('duration'):
            try:
                duration = int(data['duration'])
            except (TypeError, ValueError):
                pass
        elif data.get('treatment_id'):
            tr = Treatment.objects.filter(id=data['treatment_id']).first()
            duration = tr.duration if tr and tr.duration else duration

        return find_conflict(start, duration or 60, staff=staff, room=room, exclude_id=appt.pk, treatment=treatment)

    def patch(self, request, pk):
        return self._update(request, pk)

    def put(self, request, pk):
        return self._update(request, pk)

    def delete(self, request, pk):
        appt = self._get(pk)
        if not appt:
            return Response({'error': 'Appointment not found.'}, status=404)
        appt.delete()
        return Response({'message': 'Appointment deleted.'})


class AppointmentStatusView(APIView):
    """
    PATCH /api/appointments/<id>/status/
    Body: { "status": "in_session" }
    Status options: upcoming | in_session | completed | cancelled | no_show
    no_show: only once the appointment's start time has passed.
    Admin / reception: any appointment. Therapists: only their own.
    Completing a course session: optional "course_progress": {"progress_pct"?, "note"?} (or true = suggested %)
    logs a progress entry; the response's course.progress has completed/total + suggested_progress_pct.
    """
    permission_classes = [IsAuthenticated]

    def patch(self, request, pk):
        try:
            appt = Appointment.objects.get(pk=pk)
        except Appointment.DoesNotExist:
            return Response({'error': 'Appointment not found.'}, status=404)
        if getattr(request.user, 'role', '') == 'therapist' and appt.staff_id != request.user.pk:
            return Response({'error': 'Appointment not found.'}, status=404)

        status = request.data.get('status')
        valid  = ['upcoming', 'in_session', 'completed', 'cancelled', 'no_show']
        if status not in valid:
            return Response({'error': f'Status must be one of: {valid}'}, status=400)
        if status == 'no_show' and appt.date_time > timezone.now():
            return Response({'error': "An appointment can only be marked as a no-show once its start time has passed.",
                             'code': 'not_started'}, status=400)
        from packages.course_links import parse_course_progress
        course_progress, err = parse_course_progress(request.data.get('course_progress') if status == 'completed' else None)
        if err:
            from utils.api_errors import validation_error
            return validation_error(err)

        status_before = appt.status
        appt.status = status
        appt.save()
        if status == 'cancelled' and status_before != 'cancelled':
            from notifications import service as notify
            notify.appointment_cancelled(appt, request.user)

        # Auto-update patient category
        if status == 'completed':
            _update_patient_category(appt.patient)

        # Remove pending consent record when appointment is cancelled
        if status == 'cancelled':
            try:
                from patients.models import ConsentRecord
                ConsentRecord.objects.filter(
                    patient=appt.patient,
                    appointment=appt,
                    status='pending'
                ).delete()
            except Exception:
                pass

        # Auto-update package if linked
        package_detail = None
        if appt.package_id and status == 'completed':
            pkg = appt.package
            pkg.sessions_completed = pkg.appointments.filter(status='completed').count()
            if pkg.sessions_completed >= pkg.total_sessions:
                pkg.status = 'completed'
            pkg.save()
            package_detail = {
                'id':                  pkg.id,
                'sessions_completed':  pkg.sessions_completed,
                'sessions_remaining':  pkg.sessions_remaining,
                'status':              pkg.status,
                'status_id':           pkg.status_id,
            }

        data = AppointmentSerializer(appt).data
        data['package_detail'] = package_detail
        if status == 'completed':
            from treatments.consumption import summary
            data['consumption'] = summary(appt)      # stock taken; warnings if anything was short
            from packages.course_links import completion_progress, log_completion_progress
            log_completion_progress(appt, request.user, course_progress)
            data['course'] = completion_progress(appt)
        return Response(data)


class AppointmentArrivalView(APIView):
    """
    PATCH /api/appointments/<id>/arrived/
    Body: { "patient_arrived": true }
    Marks patient as arrived.
    """
    permission_classes = [IsAdminOrReception]

    def patch(self, request, pk):
        try:
            appt = Appointment.objects.get(pk=pk)
        except Appointment.DoesNotExist:
            return Response({'error': 'Appointment not found.'}, status=404)

        appt.patient_arrived = request.data.get('patient_arrived', True)
        appt.save()
        return Response({
            'message':         'Patient arrival status updated.',
            'patient_arrived': appt.patient_arrived,
        })


def set_confirmed(appt, value, user):
    """Confirm / un-confirm with the patient. Returns True if it changed."""
    if appt.is_confirmed == value:
        return False
    appt.is_confirmed = value
    appt.confirmed_at = timezone.now() if value else None
    appt.confirmed_by = user if value else None
    appt.save(update_fields=['is_confirmed', 'confirmed_at', 'confirmed_by', 'updated_at'])
    if value:
        from notifications import service as notify
        notify.appointment_confirmed(appt, user)
    return True


class AppointmentConfirmView(APIView):
    """
    POST /api/appointments/<id>/confirm/     {}  or  {"confirmed": false} to undo     (admin + reception)
    Marks that the patient confirmed the appointment (courtesy call / SMS). Only upcoming / in-session
    appointments can be confirmed. Returns the appointment.
    """
    permission_classes = [IsAdminOrReception]

    def post(self, request, pk):
        from utils.api_errors import error, validation_error
        appt = Appointment.objects.select_related('patient', 'staff', 'treatment', 'room_fk', 'price_plan',
                                                  'confirmed_by').filter(pk=pk).first()
        if not appt:
            return error(404, 'appointment_not_found', 'Appointment not found.')
        raw = request.data.get('confirmed', True)
        if str(raw).lower() not in ('true', 'false', '1', '0'):
            return validation_error({'confirmed': 'Must be true or false.'})
        value = str(raw).lower() in ('true', '1')
        if value and appt.status not in ('upcoming', 'in_session'):
            return error(400, 'not_confirmable', f'A {appt.get_status_display().lower()} appointment can\'t be confirmed.')
        set_confirmed(appt, value, request.user)
        return Response(AppointmentSerializer(appt).data)


class AppointmentConsentView(APIView):
    """
    The appointment's consent IS the patient's consent document linked to it (the same record
    /api/documents/ shows, type "consent", appointment_id = this appointment). Created pending at
    booking; created here if missing. Appointment.consent_status / consent_form_url mirror it.

    GET   /api/appointments/<id>/consent/
    PATCH /api/appointments/<id>/consent/      JSON or multipart/form-data, every field optional:
        file (or consent_file)              PDF / image, max 10 MB — replaces the current file
        file_url (or consent_form_url)      instead of a file
        patient_signed, therapist_signed    true / false
        status (or consent_status)          pending | signed — "signed" only sticks once a file exists
        signed_date                         YYYY-MM-DD (defaults to today when signed)
    Uploading a file no longer signs the consent by itself.

    Response (both): the document as /api/documents/<id>/ returns it, plus
        consent_status, consent_form_url (the appointment's mirrored fields) and message (PATCH).
    "id" is null when the appointment has no consent document yet.
    Who: admin / reception; therapists may GET consents of their own appointments.
    """
    permission_classes = [IsAuthenticated]

    def _appointment(self, request, pk):
        return Appointment.objects.select_related('patient', 'treatment').filter(pk=pk).first()

    def _payload(self, appt, rec):
        from patients.document_views import serialize
        if rec is not None:
            data = serialize(rec)
        else:
            p = appt.patient
            data = {
                'id': None, 'type': 'consent', 'type_label': 'Consent form', 'title': None, 'notes': '',
                'file_name': '', 'file_url': None, 'status': 'pending', 'status_label': 'Pending',
                'needs_signature': True, 'patient_signed': False, 'therapist_signed': False,
                'signed_date': None, 'appointment_id': appt.id,
                'patient_id': p.patient_id if p else None, 'patient_db_id': p.id if p else None,
                'patient_name': p.name if p else None, 'patient_phone': p.phone if p else None,
                'uploaded_by': None, 'created_at': None, 'updated_at': None,
            }
        appt.refresh_from_db(fields=['consent_status', 'consent_form_url'])
        data['consent_status'] = appt.consent_status
        data['consent_form_url'] = appt.consent_form_url or None
        return data

    def get(self, request, pk):
        from patients.models import appointment_consent_record
        role = getattr(request.user, 'role', '')
        appt = self._appointment(request, pk)
        if not appt or (role == 'therapist' and appt.staff_id != request.user.id) \
                or role not in ('admin', 'reception', 'therapist'):
            return Response({'error': 'Appointment not found.'}, status=404)
        return Response(self._payload(appt, appointment_consent_record(appt.id)))

    def patch(self, request, pk):
        import time
        from django.db import transaction
        from rest_framework.exceptions import ValidationError
        from patients.document_views import _bool
        from patients.models import ConsentRecord, appointment_consent_record
        from utils import storage
        from utils.upload_security import checked_ext, random_token

        if getattr(request.user, 'role', '') not in ('admin', 'reception'):
            return Response({'error': 'Only admin or reception can change consent.'}, status=403)
        appt = self._appointment(request, pk)
        if not appt:
            return Response({'error': 'Appointment not found.'}, status=404)
        if not appt.patient_id:
            return Response({'error': 'This appointment has no patient.'}, status=400)

        d = request.data
        errors = {}
        status = d.get('status', d.get('consent_status'))
        if status not in (None, '') and status not in ('pending', 'signed'):
            errors['status'] = 'Use pending or signed.'
        upload = request.FILES.get('file') or request.FILES.get('consent_file')
        if upload is not None:
            try:
                ext = checked_ext(upload, 'document', '.pdf')
            except ValidationError as e:
                detail = e.detail.get('file') if isinstance(e.detail, dict) else e.detail
                errors['file'] = str(detail[0] if isinstance(detail, list) else detail)
        signed_date = None
        if d.get('signed_date') not in (None, '', 'null'):
            signed_date = parse_date(str(d['signed_date']))
            if not signed_date:
                errors['signed_date'] = 'Use YYYY-MM-DD.'
        if errors:
            return Response(errors, status=400)

        old_file = None
        with transaction.atomic():
            rec = appointment_consent_record(appt.id)
            if rec is None:
                rec = ConsentRecord(
                    patient=appt.patient, appointment=appt, type='consent', status='pending',
                    title=f"Consent — {appt.treatment.name if appt.treatment else 'Treatment'}"[:150],
                    uploaded_by=request.user,
                )
            if upload is not None:
                old_file = rec.file_url
                rec.file_url = storage.store(upload, 'consent_forms',
                                             f'consent_{appt.id}_{int(time.time())}_{random_token()}{ext}', request)
                rec.file_name = (upload.name or f'consent_{appt.id}{ext}')[:255]
            else:
                for key in ('file_url', 'consent_form_url'):
                    if key in d:
                        rec.file_url = str(d.get(key) or '').strip()
                        break
            for f in ('patient_signed', 'therapist_signed'):
                if f in d:
                    setattr(rec, f, _bool(d.get(f)))
            if status:
                rec.status = status
            if 'signed_date' in d:
                rec.signed_date = signed_date
            if rec.status == 'signed' and not rec.signed_date:
                rec.signed_date = timezone.localdate()
            if rec.status == 'pending' and 'signed_date' not in d:
                rec.signed_date = None
            rec.save()          # no file → stays pending; also updates the appointment's mirror fields
        if old_file and old_file != rec.file_url and not ConsentRecord._base_manager.filter(file_url=old_file).exists():
            storage.delete(old_file)
        data = self._payload(appt, rec)
        data['message'] = 'Consent updated.'
        return Response(data)


class AvailableSlotsView(APIView):
    """
    GET /api/appointments/available-slots/
    ?staff_id=20&service_id=58&month=2026-05&room_id=14(optional)

    Returns full month with effective_window and blocked_ranges per day.
    No slots array — frontend calculates slots from effective_window minus blocked_ranges.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from treatments.models import Treatment
        from rooms.models import Room
        from users.models import StaffWorkingHours, StaffLeave, StaffBreakTime
        from clinic.models import ClinicHours, PlannedClosure
        import calendar as cal_module
        from django.utils import timezone as dj_tz

        staff_id   = request.query_params.get('staff_id')
        service_id = request.query_params.get('service_id')
        month      = request.query_params.get('month')
        room_id    = request.query_params.get('room_id')

        if not staff_id or not service_id or not month:
            return Response({'error': 'staff_id, service_id and month are required.'}, status=400)
        from .conflicts import own_schedule_only
        denied = own_schedule_only(request, staff_id)
        if denied:
            return denied

        try:
            year, mon = map(int, month.split('-'))
            if not (1 <= mon <= 12):
                raise ValueError
        except Exception:
            return Response({'error': 'Invalid month format. Use YYYY-MM.'}, status=400)

        try:
            staff = User.objects.get(id=staff_id, role__in=['therapist', 'reception'])
        except User.DoesNotExist:
            return Response({'error': 'Staff not found.'}, status=404)
        if not staff.is_active:
            return Response({'error': 'This staff member is deactivated. Choose another.',
                             'code': 'staff_inactive'}, status=400)

        try:
            treatment = Treatment.objects.get(id=service_id)
        except Treatment.DoesNotExist:
            return Response({'error': 'Service not found.'}, status=404)

        room = None
        if room_id:
            try:
                room = Room.objects.get(id=room_id)
            except Room.DoesNotExist:
                return Response({'error': 'Room not found.'}, status=404)

        today = datetime.date.today()
        now_local = datetime.datetime.now()
        _, days_in_month = cal_module.monthrange(year, mon)
        DAY_MAP = {0:'Mon', 1:'Tue', 2:'Wed', 3:'Thu', 4:'Fri', 5:'Sat', 6:'Sun'}

        # Clinic hours
        clinic_hours = {}
        for ch in ClinicHours.objects.all():
            if ch.is_open and ch.open_time and ch.close_time:
                clinic_hours[ch.day] = (ch.open_time, ch.close_time)
            else:
                clinic_hours[ch.day] = 'closed'

        # Clinic holidays
        clinic_closure_dates = set()
        for pc in PlannedClosure.objects.all():
            d = pc.from_date
            while d <= pc.to_date:
                clinic_closure_dates.add(d)
                d += datetime.timedelta(days=1)

        # Staff working hours
        staff_working_hours = {
            wh.day: (wh.start_time, wh.end_time)
            for wh in StaffWorkingHours.objects.filter(staff=staff)
        }

        # Staff leaves
        staff_leave_dates = set()
        for leave in StaffLeave.objects.filter(staff=staff, status='approved'):
            d = leave.from_date
            while d <= leave.to_date:
                staff_leave_dates.add(d)
                d += datetime.timedelta(days=1)

        # Staff breaks
        staff_breaks = list(StaffBreakTime.objects.filter(staff=staff))

        # Booked appointments for staff this month
        staff_appts = Appointment.objects.filter(
            staff=staff,
            date_time__year=year,
            date_time__month=mon,
            status__in=['upcoming', 'in_session']
        ).select_related('patient', 'treatment')

        # Booked appointments for room this month
        room_appts = []
        if room:
            room_appts = list(Appointment.objects.filter(
                room_fk=room,
                date_time__year=year,
                date_time__month=mon,
                status__in=['upcoming', 'in_session']
            ).select_related('patient', 'treatment'))

        # Appointments (any therapist / room) using the machine this treatment needs
        equipment = treatment.equipment if treatment.equipment_id else None
        equipment_appts = []
        if equipment:
            equipment_appts = list(Appointment.objects.filter(
                treatment__equipment=equipment,
                date_time__year=year,
                date_time__month=mon,
                status__in=['upcoming', 'in_session']
            ).select_related('treatment'))

        def to_local_naive(dt):
            if dt.tzinfo:
                try:
                    return dj_tz.localtime(dt).replace(tzinfo=None)
                except Exception:
                    return dt.replace(tzinfo=None)
            return dt

        def fmt_time(t):
            return t.strftime('%H:%M') if hasattr(t, 'strftime') else str(t)[:5]

        dates = []
        for day_num in range(1, days_in_month + 1):
            date     = datetime.date(year, mon, day_num)
            day_abbr = DAY_MAP[date.weekday()]

            def closed_day():
                dates.append({
                    'date':             str(date),
                    'is_working_day':   False,
                    'effective_window': None,
                    'blocked_ranges':   [],
                })

            # Past dates
            if date < today:
                closed_day(); continue

            # Clinic closed
            clinic_val = clinic_hours.get(day_abbr)
            if clinic_val == 'closed':
                closed_day(); continue

            # Holiday
            if date in clinic_closure_dates:
                closed_day(); continue

            # Staff not working
            if day_abbr not in staff_working_hours:
                closed_day(); continue

            # Staff on leave
            if date in staff_leave_dates:
                closed_day(); continue

            # Effective window = tighter of clinic + staff hours
            staff_open, staff_close = staff_working_hours[day_abbr]
            if clinic_val and clinic_val != 'closed':
                clinic_open, clinic_close = clinic_val
                eff_open  = max(clinic_open,  staff_open)
                eff_close = min(clinic_close, staff_close)
            else:
                eff_open  = staff_open
                eff_close = staff_close

            blocked = []

            # Break times
            for bt in staff_breaks:
                blocked.append({
                    'start': fmt_time(bt.start_time),
                    'end':   fmt_time(bt.end_time),
                    'type':  'break',
                    'label': bt.label if bt.label else 'Staff Break',
                })

            # Booked staff appointments
            for a in staff_appts:
                appt_dt = to_local_naive(a.date_time)
                if appt_dt.date() != date:
                    continue
                appt_end     = appt_dt + datetime.timedelta(minutes=a.duration or treatment.duration)
                patient_name = a.patient.name if a.patient else 'Patient'
                treat_name   = a.treatment.name if a.treatment else 'Appointment'

                # Same treatment → booked, different treatment → therapist_occupied
                if a.treatment_id == treatment.id:
                    blocked.append({
                        'start':          appt_dt.strftime('%H:%M'),
                        'end':            appt_end.strftime('%H:%M'),
                        'type':           'booked',
                        'label':          f"{patient_name} — {treat_name}",
                        'appointment_id': a.id,
                    })
                else:
                    blocked.append({
                        'start':          appt_dt.strftime('%H:%M'),
                        'end':            appt_end.strftime('%H:%M'),
                        'type':           'therapist_occupied',
                        'label':          'Therapist Occupied',
                        'appointment_id': a.id,
                    })

            # Room booked appointments
            for a in room_appts:
                appt_dt = to_local_naive(a.date_time)
                if appt_dt.date() != date:
                    continue
                appt_end = appt_dt + datetime.timedelta(minutes=a.duration or treatment.duration)
                # Skip if already in staff blocked (same appointment)
                if any(b.get('appointment_id') == a.id for b in blocked):
                    continue
                blocked.append({
                    'start': appt_dt.strftime('%H:%M'),
                    'end':   appt_end.strftime('%H:%M'),
                    'type':  'room_occupied',
                    'label': 'Room Occupied',
                })

            # Machine in use elsewhere (or not bookable at all)
            if equipment and equipment.status != 'active':
                blocked.append({
                    'start': fmt_time(eff_open),
                    'end':   fmt_time(eff_close),
                    'type':  'equipment_unavailable',
                    'label': f"{equipment.name} — {equipment.get_status_display()}",
                })
            for a in equipment_appts:
                appt_dt = to_local_naive(a.date_time)
                if appt_dt.date() != date or any(b.get('appointment_id') == a.id for b in blocked):
                    continue
                appt_end = appt_dt + datetime.timedelta(minutes=a.duration or treatment.duration)
                blocked.append({
                    'start':          appt_dt.strftime('%H:%M'),
                    'end':            appt_end.strftime('%H:%M'),
                    'type':           'equipment_occupied',
                    'label':          f"{equipment.name} in use",
                    'appointment_id': a.id,
                })

            # Sort blocked by start time
            blocked.sort(key=lambda x: x['start'])

            dates.append({
                'date':           str(date),
                'is_working_day': True,
                'effective_window': {
                    'start': fmt_time(eff_open),
                    'end':   fmt_time(eff_close),
                },
                'blocked_ranges': blocked,
            })

        return Response({
            'month':                    month,
            'staff_id':                 int(staff_id),
            'service_id':               int(service_id),
            'service_duration_minutes': treatment.duration,
            'equipment':                {'id': equipment.id, 'name': equipment.name, 'status': equipment.status} if equipment else None,
            'dates':                    dates,
        })


class AppointmentMetaView(APIView):
    """
    GET /api/appointments/meta/
    Returns all dropdown options with IDs for the booking form.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response({
            'statuses': [
                {'id': 1, 'value': 'upcoming',   'label': 'Upcoming'},
                {'id': 2, 'value': 'in_session', 'label': 'In Session'},
                {'id': 3, 'value': 'completed',  'label': 'Completed'},
                {'id': 4, 'value': 'cancelled',  'label': 'Cancelled'},
                {'id': 5, 'value': 'no_show',    'label': 'No-show'},
            ],
            'payment_statuses': [
                {'id': 1, 'value': 'pending',  'label': 'Pending'},
                {'id': 2, 'value': 'paid',     'label': 'Paid'},
                {'id': 3, 'value': 'refunded', 'label': 'Refunded'},
            ],
            'payment_types': [
                {'id': 1, 'value': 'online', 'label': 'Online Payment'},
                {'id': 2, 'value': 'cash',   'label': 'Cash'},
            ],
            'consent_statuses': [
                {'id': 1, 'value': 'pending', 'label': 'Pending'},
                {'id': 2, 'value': 'signed',  'label': 'Signed'},
            ],
        })


class TodayAppointmentsView(APIView):
    """
    GET /api/appointments/today/
    Returns today's appointments grouped by status.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        today = timezone.now().date()
        qs = Appointment.objects.select_related(
            'patient', 'staff', 'treatment', 'room_fk', 'confirmed_by'
        ).filter(date_time__date=today)

        if request.user.role == 'therapist':
            qs = qs.filter(staff=request.user)

        status = request.query_params.get('status')
        if status:
            qs = qs.filter(status=status)
        unconfirmed = qs.filter(status='upcoming', is_confirmed=False).count()
        confirmed = request.query_params.get('is_confirmed')
        if confirmed in ('true', 'false'):
            qs = qs.filter(is_confirmed=(confirmed == 'true'))

        return Response({
            'date':             str(today),
            'unconfirmed':      unconfirmed,
            'total':            qs.count(),
            'upcoming':         qs.filter(status='upcoming').count(),
            'completed':        qs.filter(status='completed').count(),
            'cancelled':        qs.filter(status='cancelled').count(),
            'no_show':          qs.filter(status='no_show').count(),
            'appointments':     AppointmentSerializer(qs, many=True).data,
        })


class CalendarView(APIView):
    """
    GET /api/appointments/calendar/
    ?date=2026-04-30                           single day
    ?start_date=2026-05-01&end_date=2026-05-31 date range

    Returns appointments grouped by date within the range.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from django.db.models import Q
        qs = Appointment.objects.select_related(
            'patient', 'staff', 'treatment', 'room_fk', 'confirmed_by'
        ).exclude(status='cancelled')

        if hasattr(request.user, 'role') and request.user.role == 'therapist':
            qs = qs.filter(staff=request.user)

        # Optional staff_id filter (therapists: only their own id)
        staff_id = request.query_params.get('staff_id')
        from .conflicts import own_schedule_only
        denied = own_schedule_only(request, staff_id)
        if denied:
            return denied
        if staff_id:
            qs = qs.filter(staff__id=staff_id)

        # Optional room_id filter
        room_id = request.query_params.get('room_id')
        if room_id:
            qs = qs.filter(room_fk__id=room_id)

        # Optional service_id filter
        service_id = request.query_params.get('service_id')
        if service_id:
            qs = qs.filter(treatment__id=service_id)

        date       = request.query_params.get('date')
        start_date = request.query_params.get('start_date')
        end_date   = request.query_params.get('end_date')

        # Single day
        if date:
            parsed = parse_date(date)
            if not parsed:
                return Response({'error': 'Invalid date format. Use YYYY-MM-DD.'}, status=400)
            qs = qs.filter(date_time__date=parsed)
            return Response({
                'start_date':   str(parsed),
                'end_date':     str(parsed),
                'total':        qs.count(),
                'appointments': AppointmentSerializer(qs.order_by('date_time'), many=True).data,
            })

        # Date range
        if start_date and end_date:
            parsed_start = parse_date(start_date)
            parsed_end   = parse_date(end_date)
            if not parsed_start or not parsed_end:
                return Response({'error': 'Invalid date format. Use YYYY-MM-DD.'}, status=400)
            if parsed_start > parsed_end:
                return Response({'error': 'start_date must be before end_date.'}, status=400)

            qs = qs.filter(
                date_time__date__gte=parsed_start,
                date_time__date__lte=parsed_end
            ).order_by('date_time')

            # Group by date
            grouped = {}
            rows = list(qs)
            for appt, data in zip(rows, AppointmentSerializer(rows, many=True).data):
                day = str(appt.date_time.date())
                if day not in grouped:
                    grouped[day] = []
                grouped[day].append(data)

            # Fill all days in range even if no appointments
            result = []
            current = parsed_start
            while current <= parsed_end:
                day_str = str(current)
                result.append({
                    'date':         day_str,
                    'total':        len(grouped.get(day_str, [])),
                    'appointments': grouped.get(day_str, []),
                })
                current += datetime.timedelta(days=1)

            return Response({
                'start_date': str(parsed_start),
                'end_date':   str(parsed_end),
                'total':      qs.count(),
                'days':       result,
            })

        return Response({'error': 'Provide date or start_date and end_date params.'}, status=400)