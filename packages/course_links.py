"""
Appointment → course link, worked out from what already exists (no new table):

  1. the course's planned session that this appointment fills (PlannedSession.appointment), else
  2. the course of the appointment's package, else
  3. the patient's active/paused course for the same treatment with no package
     (the same rule link_booked_appointment and course_appointments use).

course_links(appts)        {appointment_id: course block | None}, a few queries for any number of rows
course_for(appt)           one appointment's course block (or None)
completion_progress(appt)  course block + session counts / suggested % for completion responses
log_completion_progress()  optional progress entry written when a session is completed
consumption_summaries(ids) {appointment_id: short "products used" summary} for course progress entries
"""
from django.db.models import Max
from django.utils import timezone

from .models import CourseProgress, PlannedSession, TreatmentCourse

CLOSED = ('cancelled', 'no_show')


def _total(course, max_plan):
    if course.package_id:
        return course.package.total_sessions
    return max_plan or None


def _protocol(course):
    v = course.recommended_frequency_value
    return {
        'pre_care_instructions': course.pre_care_instructions,
        'post_care_instructions': course.post_care_instructions,
        'contraindications': course.contraindications or [],
        'recommended_frequency': {'value': v, 'unit': course.recommended_frequency_unit or None} if v else None,
    }


def _courses(qs):
    return (qs.select_related('treatment', 'package')
            .annotate(_max_plan=Max('planned_sessions__session_number')))


def course_links(appts):
    from appointments.models import Appointment
    appts = [a for a in appts if a is not None]
    out = {a.id: None for a in appts}
    if not appts:
        return out
    ids = [a.id for a in appts]

    # 1. planned sessions filled by these appointments
    plans = {p.appointment_id: p for p in PlannedSession.objects.filter(appointment_id__in=ids)}
    course_ids = {p.course_id for p in plans.values()}
    # 2. package courses
    pkg_ids = {a.package_id for a in appts if a.package_id and a.id not in plans}
    # 3. treatment courses without a package
    loose = [a for a in appts if a.id not in plans and not a.package_id and a.patient_id and a.treatment_id]

    from django.db.models import Q
    cond = Q(pk__in=course_ids) | Q(package_id__in=pkg_ids)
    if loose:
        cond |= Q(patient_id__in={a.patient_id for a in loose}, treatment_id__in={a.treatment_id for a in loose},
                  package__isnull=True, status__in=('active', 'paused'))
    courses = list(_courses(TreatmentCourse.objects.filter(cond)).order_by('-created_at')) if (course_ids or pkg_ids or loose) else []
    by_id = {c.id: c for c in courses}
    by_pkg = {}
    by_pair = {}
    for c in courses:                       # newest first → first seen wins (same as link_booked_appointment)
        if c.package_id:
            by_pkg.setdefault(c.package_id, c)
        elif c.status in ('active', 'paused'):
            by_pair.setdefault((c.patient_id, c.treatment_id), c)

    # session number for loose appointments = position among the course's non-cancelled appointments
    loose_pos = {}
    pairs = {(a.patient_id, a.treatment_id) for a in loose if (a.patient_id, a.treatment_id) in by_pair}
    if pairs:
        rows = (Appointment.objects
                .filter(patient_id__in={p for p, _ in pairs}, treatment_id__in={t for _, t in pairs}, package__isnull=True)
                .exclude(status__in=CLOSED).order_by('date_time', 'id')
                .values_list('id', 'patient_id', 'treatment_id'))
        counter = {}
        for aid, pid, tid in rows:
            if (pid, tid) in pairs:
                counter[(pid, tid)] = counter.get((pid, tid), 0) + 1
                loose_pos[aid] = counter[(pid, tid)]

    for a in appts:
        p = plans.get(a.id)
        if p:
            c, num = by_id.get(p.course_id), p.session_number
        elif a.package_id:
            c, num = by_pkg.get(a.package_id), a.session_number
        else:
            c = by_pair.get((a.patient_id, a.treatment_id))
            num = loose_pos.get(a.id)
        if c is None:
            continue
        out[a.id] = {
            'id': c.id,
            'treatment_name': c.treatment.name,
            'status': c.status,
            'session_number': num,
            'total_sessions': _total(c, c._max_plan),
            'planned_session_id': p.id if p else None,
            'protocol': _protocol(c),
        }
    return out


def course_for(appt):
    return course_links([appt]).get(appt.id) if appt else None


def completion_progress(appt):
    """Course block for completion responses, plus the numbers to pre-fill a progress entry."""
    block = course_for(appt)
    if not block:
        return None
    from .course_views import course_appointments
    course = TreatmentCourse.objects.select_related('package').get(pk=block['id'])
    done = course_appointments(course).filter(status='completed').count()
    total = block['total_sessions']
    entry = CourseProgress.objects.filter(course=course, appointment=appt).order_by('-id').first()
    block['progress'] = {
        'completed_sessions': done,
        'total_sessions': total,
        'suggested_progress_pct': min(round(done * 100 / total), 100) if total else None,
        'entry_id': entry.id if entry else None,          # already logged for this session?
    }
    return block


def parse_course_progress(raw):
    """
    Validates the optional `course_progress` sent with a completion, BEFORE anything is saved.
    Accepts {"progress_pct"?: 0–100 | null, "note"?: "..."}, true (= use the suggested %), or JSON text
    of either (multipart). Returns (value, errors): value None = don't log anything.
    """
    if isinstance(raw, str):
        txt = raw.strip()
        if txt.lower() in ('', 'false', 'null'):
            return None, None
        if txt.lower() == 'true':
            return {}, None
        import json
        try:
            raw = json.loads(txt)
        except ValueError:
            raw = txt
    if raw in (None, False):
        return None, None
    if raw is True:
        return {}, None
    if not isinstance(raw, dict):
        return None, {'course_progress': 'Send an object {progress_pct?, note?} or true.'}
    if 'progress_pct' in raw:
        pct = raw['progress_pct']
        if pct not in (None, '') and (isinstance(pct, bool) or not str(pct).isdigit() or int(pct) > 100):
            return None, {'course_progress.progress_pct': 'A whole number from 0 to 100 (or null).'}
    return raw, None


def log_completion_progress(appt, user, value):
    """
    Writes (or updates) the progress entry for this session from a parsed `course_progress`.
    No progress_pct key → the suggested % (completed / total sessions). Returns the entry id or None.
    """
    if value is None:
        return None
    info = completion_progress(appt)
    if not info:
        return None                         # not part of a course: nothing to log
    pct = value['progress_pct'] if 'progress_pct' in value else info['progress']['suggested_progress_pct']
    pct = int(pct) if pct not in (None, '') else None
    note = str(value.get('note') or '').strip()
    entry = CourseProgress.objects.filter(course_id=info['id'], appointment=appt).order_by('-id').first()
    if entry is None:
        entry = CourseProgress(course_id=info['id'], appointment=appt, created_by=user)
    entry.date = timezone.localdate()
    entry.progress_pct = pct
    if note:
        entry.note = note
    elif not entry.note:
        n = info['session_number']
        entry.note = f'Session {n} completed' if n else 'Session completed'
    entry.save()
    return entry.id


def consumption_summaries(appointment_ids):
    """{appointment_id: {confirmed, items: [{item_id, item_name, quantity, unit, type}]}} — used + waste lines."""
    from treatments.models import AppointmentConsumption, SessionConsumption
    ids = {i for i in appointment_ids if i}
    if not ids:
        return {}
    latest = {}
    for rid, aid in (SessionConsumption.objects.filter(appointment_id__in=ids, reversed=False)
                     .order_by('id').values_list('id', 'appointment_id')):
        latest[aid] = rid                   # newest active record per appointment (same as active_record)
    out = {aid: {'confirmed': aid in latest, 'items': []} for aid in ids}
    rec_to_appt = {rid: aid for aid, rid in latest.items()}
    lines = (AppointmentConsumption.objects.filter(record_id__in=rec_to_appt.keys())
             .exclude(type='returned').select_related('item').order_by('id'))
    for l in lines:
        out[rec_to_appt[l.record_id]]['items'].append({
            'item_id': l.item_id, 'item_name': l.item.name, 'quantity': l.quantity,
            'unit': l.item.unit, 'type': l.type,
        })
    return out
