from rest_framework import viewsets, filters
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView
from rest_framework.exceptions import NotFound
from users.permissions import IsAdminOrReception, IsClinicStaff
from .models import Patient
from .serializers import PatientSerializer
from django.db.models import Q
import datetime
from django.utils import timezone
from rest_framework.pagination import PageNumberPagination


class OptionalPagePagination(PageNumberPagination):
    """
    Pagination only when ?page= or ?page_size= is sent; otherwise the plain list
    is returned exactly as before (keeps the current app working).
    """
    page_size             = 20
    page_size_query_param = 'page_size'
    max_page_size         = 100

    def paginate_queryset(self, queryset, request, view=None):
        if 'page' not in request.query_params and 'page_size' not in request.query_params:
            return None
        return super().paginate_queryset(queryset, request, view)

    def get_paginated_response(self, data):
        return Response({
            'count':       self.page.paginator.count,
            'page':        self.page.number,
            'page_size':   self.page.paginator.per_page,
            'total_pages': self.page.paginator.num_pages,
            'results':     data,
        })


def _trend(current, previous):
    if previous == 0:
        pct   = 100.0 if current > 0 else 0.0
        trend = 'up' if current > 0 else 'neutral'
    else:
        pct   = round((current - previous) / previous * 100, 1)
        trend = 'up' if pct > 0 else ('down' if pct < 0 else 'neutral')
    return {'value': current, 'change_pct': abs(pct), 'trend': trend}


class MarketingSourceListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response([
            {"id": 1, "value": "Instagram", "label": "Instagram"},
            {"id": 2, "value": "Website",   "label": "Website"},
            {"id": 3, "value": "Walk-in",   "label": "Walk-in"},
            {"id": 4, "value": "Referral",  "label": "Referral"},
            {"id": 5, "value": "WhatsApp",  "label": "WhatsApp"},
            {"id": 6, "value": "Other",     "label": "Other"},
        ])


class PatientViewSet(viewsets.ModelViewSet):
    serializer_class = PatientSerializer
    filter_backends = []
    pagination_class = OptionalPagePagination

    def get_queryset(self):
        qs = Patient.objects.all().order_by('-created_at')

        # Fetch role fresh from DB
        from users.models import User as UserModel
        try:
            current_user = UserModel.objects.get(pk=self.request.user.pk)
            user_role    = current_user.role or ''
        except Exception:
            user_role = ''

        if user_role == 'therapist':
            from .access import therapist_patients_q
            qs = qs.filter(therapist_patients_q(self.request.user))
        else:
            # admin / reception: ?assigned_therapist_id=8 (or "none" for unassigned)
            raw = str(self.request.query_params.get('assigned_therapist_id', '') or '').strip().lower()
            if raw == 'none':
                qs = qs.filter(assigned_therapist__isnull=True)
            elif raw.isdigit():
                qs = qs.filter(assigned_therapist_id=int(raw))
        qs = qs.select_related('assigned_therapist')

        search   = self.request.query_params.get('search', '')
        category = self.request.query_params.get('category', '')

        if search:
            qs = qs.filter(
                Q(name__icontains=search)       |
                Q(phone__istartswith=search)    |
                Q(email__istartswith=search)    |
                Q(patient_id__icontains=search)
            )

        if category:
            qs = qs.filter(category=category)

        if self.action == 'list':
            from .serializers import with_visit_stats
            qs = with_visit_stats(qs)
        return qs

    def get_object(self):
        pk = self.kwargs.get('pk', '')

        if pk and not pk.isdigit():
            try:
                obj = Patient.objects.get(patient_id__iexact=pk)
                self._check_therapist_access(obj, pk)
                self.check_object_permissions(self.request, obj)
                return obj
            except Patient.DoesNotExist:
                raise NotFound(f"Patient '{pk}' not found")

        try:
            obj = Patient.objects.get(id=int(pk))
            self._check_therapist_access(obj, pk)
            self.check_object_permissions(self.request, obj)
            return obj
        except (Patient.DoesNotExist, ValueError, TypeError):
            raise NotFound(f"Patient '{pk}' not found")

    def _check_therapist_access(self, obj, pk):
        from .access import can_access_patient
        if not can_access_patient(self.request.user, obj):
            raise NotFound(f"Patient '{pk}' not found")

    def get_permissions(self):
        # Therapists may add patients (walk-ins) and edit patients they can see; only admin/reception delete.
        if self.action == 'destroy':
            return [IsAdminOrReception()]
        if self.action in ['create', 'update', 'partial_update']:
            return [IsClinicStaff()]
        return [IsAuthenticated()]

    def perform_create(self, serializer):
        extra = {}
        if getattr(self.request.user, 'role', '') == 'therapist':
            extra['assigned_therapist_id'] = self.request.user.pk     # a therapist's new patient is theirs
        serializer.save(created_by=self.request.user, **extra)

    def _handle_image_upload(self, request, patient):
        """Save uploaded image file and update patient.image field."""
        image_file = request.FILES.get('image')
        if image_file:
            from utils import storage
            from utils.upload_security import checked_ext, random_token
            ext      = checked_ext(image_file, 'image')
            filename = f"patient_{patient.id}_{random_token()}{ext}"
            patient.image = storage.store(image_file, 'patients', filename, request)
            patient.save()

    def create(self, request, *args, **kwargs):
        response = super().create(request, *args, **kwargs)
        # After create, handle image upload if provided
        if request.FILES.get('image'):
            try:
                patient = Patient.objects.get(patient_id=response.data.get('id'))
                self._handle_image_upload(request, patient)
                response.data['image'] = patient.image
            except Exception:
                pass
        return response

    def partial_update(self, request, *args, **kwargs):
        response = super().partial_update(request, *args, **kwargs)
        if request.FILES.get('image'):
            try:
                patient = self.get_object()
                self._handle_image_upload(request, patient)
                response.data['image'] = patient.image
            except Exception:
                pass
        return response

    def destroy(self, request, *args, **kwargs):
        from django.db.models import ProtectedError
        from utils.api_errors import error
        patient = self.get_object()
        patient_id   = patient.patient_id
        patient_name = patient.name
        try:
            patient.delete()
        except ProtectedError:
            return error(409, 'patient_has_invoices',
                         f'{patient_name} has invoices, so the record can\'t be deleted (invoices must be kept).')
        return Response({
            'message':          f'Patient {patient_name} ({patient_id}) deleted successfully',
            'deleted_id':       patient_id,
            'deleted_patient':  patient_name,
        }, status=200)

    @action(detail=False, methods=['get'], url_path='lookup',
            permission_classes=[IsClinicStaff])
    def lookup(self, request):
        """
        GET /api/patients/lookup/?search=ana   (any staff — used by booking)
        Finds any patient in the clinic by name, phone, email or Aura id, but returns only what's
        needed to pick one: no medical details. `can_view_record` says whether this user may open
        the full patient record.
        search: optional — empty / missing lists every patient (A→Z), any length filters.
        Pagination: ?page=1&page_size=20 (max 100) → {count, page, page_size, total_pages, results}.
        Without page / page_size: a plain list of the first 20 matches (as before).
        """
        from utils.pagination import paginate, wants_pagination
        search = str(request.query_params.get('search', '') or '').strip()
        qs = Patient.objects.all()
        if search:
            qs = qs.filter(
                Q(name__icontains=search) | Q(phone__icontains=search) |
                Q(email__istartswith=search) | Q(patient_id__iexact=search)
            )
        qs = qs.order_by('name', 'id')
        if not wants_pagination(request):
            qs = qs[:20]
        is_therapist = getattr(request.user, 'role', '') == 'therapist'

        def serialize(rows):
            visible = None
            if is_therapist:
                from appointments.models import Appointment
                treated = set(Appointment.objects.filter(staff_id=request.user.pk, patient__in=rows)
                              .values_list('patient_id', flat=True))
                visible = {p.id for p in rows if p.id in treated
                           or request.user.pk in (p.created_by_id, p.assigned_therapist_id)}
            return [{
                'id':              p.patient_id,
                'db_id':           p.id,
                'name':            p.name,
                'phone':           p.phone,
                'is_vip':          p.category == 'VIP',
                'can_view_record': visible is None or p.id in visible,
            } for p in rows]
        return paginate(request, qs, serialize)

    @action(detail=False, methods=['get'], url_path='birthdays',
            permission_classes=[IsAuthenticated])
    def birthdays(self, request):
        """
        GET /api/patients/birthdays/?month=11&page=1&page_size=20
        Patients whose date of birth falls in `month` (1–12, default: this month in clinic time),
        ordered by day of the month, then name. Same patient shape and same visibility as
        GET /api/patients/ (therapists: only their own patients; ?search= / ?category= work too).
        Each row also has `birthday` (this year's date) and `turning` (age on that birthday).
        Pagination: ?page / ?page_size (max 100) → {count, page, page_size, total_pages, results};
        without them a plain list.
        """
        from django.db.models.functions import ExtractDay
        from utils.api_errors import validation_error
        today = timezone.localdate()
        raw = str(request.query_params.get('month', '') or '').strip()
        if not raw:
            month = today.month
        elif raw.isdigit() and 1 <= int(raw) <= 12:
            month = int(raw)
        else:
            return validation_error({'month': 'A month number from 1 to 12.'})

        from .serializers import with_visit_stats
        qs = (with_visit_stats(self.get_queryset().filter(dob__month=month))
              .annotate(_dob_day=ExtractDay('dob')).order_by('_dob_day', 'name', 'id'))

        def extra(rows, data):
            for p, d in zip(rows, data):
                try:
                    bday = p.dob.replace(year=today.year)
                except ValueError:                      # 29 Feb in a non-leap year → 28 Feb
                    bday = p.dob.replace(year=today.year, day=28)
                d['birthday'] = str(bday)
                d['turning'] = today.year - p.dob.year
            return data

        page = self.paginate_queryset(qs)
        if page is not None:
            return self.get_paginated_response(extra(page, self.get_serializer(page, many=True).data))
        rows = list(qs)
        return Response(extra(rows, self.get_serializer(rows, many=True).data))

    @action(detail=False, methods=['get'], url_path='stats',
            permission_classes=[IsAuthenticated])
    def stats(self, request):
        """
        GET /api/patients/stats/
        Compared with last month ("vs. mes anterior"):
          total     → all patients now vs patients registered before the 1st of this month
          new       → registered this month vs registered last month
          returning → category 'Returning' now vs same among patients registered before this month
          vip       → category 'VIP'       now vs same among patients registered before this month
        (Category has no history, so returning/vip comparisons use the current category.)
        Therapists only see stats for their own patients, same as the list.
        """
        qs  = self.get_queryset()
        now = timezone.localtime()
        start_of_month      = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        start_of_last_month = (start_of_month - datetime.timedelta(days=1)).replace(day=1)
        before = qs.filter(created_at__lt=start_of_month)

        return Response({
            'total':     _trend(qs.count(), before.count()),
            'new':       _trend(
                qs.filter(created_at__gte=start_of_month).count(),
                qs.filter(created_at__gte=start_of_last_month, created_at__lt=start_of_month).count(),
            ),
            'returning': _trend(qs.filter(category='Returning').count(), before.filter(category='Returning').count()),
            'vip':       _trend(qs.filter(category='VIP').count(), before.filter(category='VIP').count()),
        })

    @action(detail=False, methods=['get'], url_path='form-choices',
            permission_classes=[IsAuthenticated])
    def form_choices(self, request):
        return Response({
            'gender': [
                {'id': 1, 'value': 'Female', 'label': 'Female'},
                {'id': 2, 'value': 'Male',   'label': 'Male'},
                {'id': 3, 'value': 'Other',  'label': 'Other'},
            ],
            'skin_type': [
                {'id': 1, 'value': 'Normal',      'label': 'Normal'},
                {'id': 2, 'value': 'Dry',         'label': 'Dry'},
                {'id': 3, 'value': 'Oily',        'label': 'Oily'},
                {'id': 4, 'value': 'Combination', 'label': 'Combination'},
                {'id': 5, 'value': 'Sensitive',   'label': 'Sensitive'},
            ],
            'blood_type': [
                {'id': 1, 'value': 'A+',  'label': 'A+'},
                {'id': 2, 'value': 'A-',  'label': 'A-'},
                {'id': 3, 'value': 'B+',  'label': 'B+'},
                {'id': 4, 'value': 'B-',  'label': 'B-'},
                {'id': 5, 'value': 'AB+', 'label': 'AB+'},
                {'id': 6, 'value': 'AB-', 'label': 'AB-'},
                {'id': 7, 'value': 'O+',  'label': 'O+'},
                {'id': 8, 'value': 'O-',  'label': 'O-'},
            ],
            'marketing_source': [
                {'id': 1, 'value': 'Instagram', 'label': 'Instagram'},
                {'id': 2, 'value': 'Website',   'label': 'Website'},
                {'id': 3, 'value': 'Walk-in',   'label': 'Walk-in'},
                {'id': 4, 'value': 'Referral',  'label': 'Referral'},
                {'id': 5, 'value': 'WhatsApp',  'label': 'WhatsApp'},
                {'id': 6, 'value': 'Other',     'label': 'Other'},
            ],
            'category': [
                {'id': 1, 'value': 'New',       'label': 'New'},
                {'id': 2, 'value': 'Returning', 'label': 'Returning'},
                {'id': 3, 'value': 'VIP',       'label': 'VIP'},
                {'id': 4, 'value': 'Lead',      'label': 'Lead'},
            ],
        })


class PatientVIPView(APIView):
    """
    PATCH /api/patients/<id>/vip/
    Mark or unmark a patient as VIP.
    Body: { "is_vip": true }  or  { "is_vip": false }
    """
    permission_classes = [IsAdminOrReception]

    def _get_patient(self, pk):
        if pk and not str(pk).isdigit():
            try:
                return Patient.objects.get(patient_id__iexact=pk)
            except Patient.DoesNotExist:
                return None
        try:
            return Patient.objects.get(id=int(pk))
        except (Patient.DoesNotExist, ValueError):
            return None

    def patch(self, request, pk):
        patient = self._get_patient(pk)
        if not patient:
            return Response({'error': 'Patient not found.'}, status=404)

        is_vip = request.data.get('is_vip', True)

        if is_vip:
            patient.category = 'VIP'
            message = f'{patient.name} marked as VIP.'
        else:
            # Downgrade based on treatment count
            from appointments.models import Appointment
            completed_count = Appointment.objects.filter(
                patient=patient, status='completed'
            ).values('treatment').distinct().count()
            patient.category = 'Returning' if completed_count > 1 else 'New'
            message = f'{patient.name} VIP status removed. Category set to {patient.category}.'

        patient.save()
        return Response({
            'message':    message,
            'patient_id': patient.patient_id,
            'category':   patient.category,
        })