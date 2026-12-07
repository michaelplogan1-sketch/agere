"""A source-bound follow-through exercise for registered synthetic charts."""

from contextlib import closing
from datetime import UTC, date, datetime, timedelta
import hashlib
import json
import os
import re
import sqlite3

from . import discharge_followup as discharge


QUESTION = re.compile(r"(?=.*\bdischarge\b)(?=.*\bfollow[- ]?up\b)(?=.*\b(?:simulate|simulation|synthetic)\b)", re.I | re.S)
NOTE = re.compile(r"\bDocumentReference/[A-Za-z0-9.-]{1,120}\b", re.I)
DAY = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
SECTION = re.compile(r"^\s*Follow[- ]?up:\s*(.*(?:\n(?!\s*\n|[A-Z][^:\n]{1,40}:).*)*)", re.I | re.M)
DESTINATION = r"Dr\.?\s+(?:[A-Z][a-z'-]+\s+)?[A-Z][a-z'-]+"
CLINIC = r"[A-Z][A-Za-z' -]{2,65}?(?:Internal Medicine|Primary Care|Family Health|Family Medicine|Clinic)"
TIMING = r"(?:within|in) \d{1,2} (?:days?|weeks?|wks?)|tomorrow"
DIRECT = re.compile(rf"^(?:[-•] )?(?:Follow[- ]?up with |(?:I asked .{{1,45}} to |.{{1,45}} should )see )"
                    rf"(?P<destination>{DESTINATION})(?: at (?P<clinic>{CLINIC}))? (?P<time>{TIMING})\b")
TIMING_SLOT = r"(?:within|w/in|in) \d{1,3}(?:[-–]\d{1,3})? (?:days?|weeks?|wks?|hours?|hrs?)|tomorrow"
CLINIC_SLOT = r"[A-Z][A-Za-z' -]{2,65}?(?:Internal Medicine|Primary Care|Family Health|Family Medicine|Clinic|" \
              r"Cardiology Associates|Medical Group|Pediatrics)"
BOTTLED = re.compile(
    rf"^(?:[-•] )?(?:"
    rf"(?:F/u w/ |Follow[- ]?up with |(?:I asked .{{1,45}} to |.{{1,45}} (?:should|to) )see (?:PCP )?)"
    rf"(?P<destination>{DESTINATION}) at (?P<clinic>{CLINIC_SLOT})|"
    rf"(?P<listed_destination>{DESTINATION}), (?P<listed_clinic>{CLINIC_SLOT}),)"
    rf"(?: (?P<time>{TIMING_SLOT})\b|(?=[.!?\n]|$))"
)
ADJACENT_CLINIC = re.compile(rf"\.\s+(?P<clinic>{CLINIC})\.")
ARRANGED = re.compile(r"\b(?:follow[- ]?up|appointment) (?:(?:was|is|already) )?(?:arranged|scheduled|booked)\b[^.!?\n]*", re.I)
BOTTLE = 'signed-chart-discharge-booking/4'


def _appointment_window(wording, anchor):
    if wording is None:
        return None, None
    if wording == 'tomorrow':
        day = (date.fromisoformat(anchor) + timedelta(days=1)).isoformat()
        return None, day
    normalized = re.sub(r'\bwks?\b', 'weeks', wording.replace('w/in ', 'within ', 1))
    hours = re.fullmatch(r'(within|in) (\d+) (?:hours?|hrs?)', normalized)
    if hours:
        days, remainder = divmod(int(hours[2]), 24)
        if days == 0 or remainder:
            return None, None
        normalized = f'{hours[1]} {days} days'
    parsed = discharge._timing(normalized, anchor)
    return parsed.get('start'), parsed.get('end') or parsed.get('date')


def _plan(text, anchor, *, bottle):
    """Extract one explicitly requested named visit from the signed Follow-up section."""
    section = SECTION.search(text)
    if not section:
        return None
    wording = section[1].lstrip()
    match = DIRECT.match(wording)
    reader = 'rules'
    adjacent = None
    if bottle and not match:
        match = BOTTLED.match(wording)
        reader = BOTTLE
    if not match:
        return None
    destination = match['destination'] or match.groupdict().get('listed_destination')
    clinic = match['clinic'] or match.groupdict().get('listed_clinic')
    if not clinic and bottle:
        adjacent = ADJACENT_CLINIC.match(wording, match.end())
        if adjacent:
            clinic = adjacent['clinic']
            reader = BOTTLE
    if not clinic:
        return None
    # A qualifier attached to the instruction itself requires review. A fallback
    # instruction in a later clause does not change the appointment request.
    tail = re.split(r"[.;\n]", wording[match.end():], maxsplit=1)[0]
    qualifier = re.search(r"\b(?:if|unless|once|as needed|cancel\w*)\b", tail, re.I)
    fallback = qualifier and re.search(
        r"^if\b.{0,32}\b(?:cannot get|can't get|unable to get)\b.{0,28}\b(?:appt|appointment)\b",
        tail[qualifier.start():], re.I)
    if qualifier and not (bottle and fallback):
        return None
    time = match['time']
    if qualifier:
        reader = BOTTLE
    # If the author wrote a date after tomorrow, require it to agree with
    # the source-date anchor. Retain that date in the original quotation.
    explicit = re.match(r',?\s+\(?('+DAY.pattern+r')\)?', wording[match.end():]) if time == 'tomorrow' else None
    start, due = _appointment_window(time, anchor)
    if time and not due:
        return None
    date_conflict = explicit is not None and explicit[1] != due
    end = adjacent.end() if adjacent else match.end() + (explicit.end() if explicit else 0)
    return {'clinician': destination, 'clinic': clinic, 'timing': time, 'due_date': due,
            'window_start': start, 'reader': reader, 'quote': wording[:end],
            'date_conflict': {'calendar_date': explicit[1], 'relative_date': due} if date_conflict else None}


def finding(chart, reference=None, day=None):
    """Only current signed originals with a completed local episode can offer work."""
    with closing(sqlite3.connect(chart.chart.as_uri() + '?mode=ro', uri=True)) as db:
        rows = db.execute("""SELECT record_id,event_date,payload FROM record
            WHERE patient_id=? AND stream='notes' AND json_extract(payload,'$.note_status')='signed'
              AND json_extract(payload,'$.note_type') IN ('discharge_summary','inpatient_discharge_summary',
                                                         'hospital_illness_discharge_summary')
              AND (? IS NULL OR json_extract(payload,'$.source_document_id')=? COLLATE NOCASE)
              AND (? IS NULL OR event_date=?)
            ORDER BY event_date DESC,record_id DESC LIMIT 2""",
            (chart.patient, reference, reference, day, day)).fetchall()
        if not rows or len(rows) > 1 and rows[0][1] == rows[1][1]:
            return None
        rid, day, raw = rows[0]
        note = json.loads(raw)
        episode = note.get('encounter_id')
        original = note.get('source_document_id')
        if not (episode and isinstance(original, str) and NOTE.fullmatch(original) and note.get('text')):
            return None
        if not db.execute("""SELECT 1 FROM record WHERE patient_id=? AND stream='encounters'
              AND json_extract(payload,'$.encounter_id')=? AND json_extract(payload,'$.status')='completed'""",
              (chart.patient, episode)).fetchone():
            return None
        anchor = discharge.DISCHARGE.search(note['text'])
        discharge_day = discharge._date(anchor[1]) if anchor else None
        plan = _plan(note['text'], discharge_day or day,
                     bottle=os.environ.get('AGERE_SYNTHETIC_FOLLOW_THROUGH_BOTTLE') == 'on')
        if not plan:
            return None
        linked_visit = db.execute("""SELECT record_id FROM record WHERE patient_id=? AND stream='encounters'
              AND json_extract(payload,'$.encounter_id')=? AND json_extract(payload,'$.status')='completed'
              AND event_date>=? LIMIT 1""", (chart.patient, episode+'-fu', day)).fetchone()
        # A received appointment in the period may be related. Review it instead
        # of inferring an unbooked gap from the discharge note.
        appointment = db.execute("""SELECT appointment_id FROM appointment WHERE patient_id=?
                                      AND scheduled_date BETWEEN ? AND ? LIMIT 1""",
                                 (chart.patient, discharge_day or day, plan['due_date'])).fetchone()
    schedule = ARRANGED.search(note['text'])
    return {**plan, 'reference': original, 'record_id': rid, 'source_date': day, 'episode': episode,
            'timing_anchor': discharge_day or day, 'timing_anchor_type': 'documented_discharge_date' if discharge_day else 'note_date',
            'start': note['text'].index(plan['quote'], SECTION.search(note['text']).start()),
            'arranged': {'quote': schedule[0], 'start': schedule.start()} if schedule else None,
            'later_evidence': (linked_visit or appointment or (None,))[0]}


def bookable(plan):
    return plan and plan['due_date'] and not any(plan[key] for key in ('date_conflict', 'arranged', 'later_evidence'))


def answer(chart, question):
    ref, day = NOTE.findall(question), DAY.findall(question)
    plan = finding(chart, next(iter(ref), None), next(iter(day), None)) if len(ref) <= 1 and len(day) <= 1 else None
    if plan is None:
        return None, 'A single current signed discharge plan with a named clinic and timing is required for this simulation.'
    line = f"The signed discharge summary asks you to see {plan['clinician']} at {plan['clinic']}"
    line += f" {plan['timing']}." if plan['timing'] else '. That instruction gives no timing to use for booking.'
    if plan['date_conflict']:
        line += f" It also gives {plan['date_conflict']['calendar_date']}, which disagrees with the relative timing."
    if plan['arranged']:
        line += ' The summary says follow-up was arranged. Confirm the appointment details with the care team.'
    if plan['later_evidence']:
        line += ' The chart has a linked follow-up encounter or an appointment in that window. Review it before opening a task.'
    elif bookable(plan):
        line += ' This chart has no linked follow-up encounter or appointment in that window.'
    return plan, line


STEPS = {
    'awaiting_permission': {'allow': 'ready', 'decline': 'declined', 'opt_out': 'opted_out'},
    'ready': {'open_conversation': 'awaiting_reply', 'opt_out': 'opted_out'},
    'awaiting_reply': {'request_booking': 'booking_requested', 'report_outside_visit': 'outside_reported',
                       'report_barrier': 'handoff_requested', 'raise_clinical_issue': 'handoff_requested',
                       'decline': 'declined', 'opt_out': 'opted_out'},
    'booking_requested': {'book_mock_slot': 'booked', 'report_barrier': 'handoff_requested', 'opt_out': 'opted_out'},
    'booked': {'receive_mock_attendance': 'attendance_confirmed', 'receive_mock_no_show': 'handoff_requested',
               'opt_out': 'opted_out'},
    'outside_reported': {'request_team_review': 'handoff_requested', 'opt_out': 'opted_out'},
    'handoff_requested': {'acknowledge_team_handoff': 'handed_off', 'opt_out': 'opted_out'},
}
LABELS = {
    'allow': 'Simulate granting permission', 'decline': 'Decline follow-up for this episode',
    'opt_out': 'Opt out of simulated outreach', 'open_conversation': 'Open simulated conversation',
    'request_booking': 'Reply: help me book', 'report_outside_visit': 'Reply: I already went elsewhere',
    'report_barrier': 'Reply: I need help getting there', 'raise_clinical_issue': 'Reply: I have a clinical concern',
    'book_mock_slot': 'Book mock clinic slot', 'receive_mock_attendance': 'Receive mock attendance record',
    'receive_mock_no_show': 'Receive mock missed-visit record', 'request_team_review': 'Request team verification',
    'acknowledge_team_handoff': 'Acknowledge as simulated care team',
}


def _public(task):
    return {**task, 'next_actions': [{'id': key, 'label': LABELS[key]} for key in STEPS.get(task['stage'], {})],
            'synthetic': True, 'external_dispatch_performed': False, 'model_calls': 0, 'hosted_usd': 0}


def _db(path):
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS follow_through(
            id TEXT PRIMARY KEY, payload TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS follow_through_events(
            task TEXT NOT NULL, request TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(task,request)
        );
        CREATE TABLE IF NOT EXISTS follow_through_opt_out(patient TEXT PRIMARY KEY);
    """)
    return db


def _digest(*items):
    return hashlib.sha256(json.dumps(items, sort_keys=True).encode()).hexdigest()


def advance(chart, body):
    """Advance one synthetic event, checking the actual chart and current revision."""
    if not chart.registered or body.get('chart_source_sha256') != chart.identity:
        raise PermissionError('Open the matching registered synthetic chart.')
    if hashlib.sha256(chart.chart.read_bytes()).hexdigest() != chart.identity:
        raise ValueError('The source changed. Reopen the latest registered chart.')
    action = body.get('action')
    is_start = action == 'start'
    keys = {'chart_source_sha256', 'action', 'reference'} if is_start else {
        'chart_source_sha256', 'action', 'task_id', 'revision', 'request_id'}
    if set(body) != keys or not isinstance(action, str):
        raise ValueError('Send one action for the current chart and task.')
    if is_start:
        ref = body['reference']
        if not isinstance(ref, str) or not NOTE.fullmatch(ref):
            raise ValueError('Select the exact original discharge summary.')
        plan = finding(chart, ref)
        if not bookable(plan):
            raise ValueError('The current discharge plan requires source review before opening follow-up.')
        ident = _digest(chart.patient, plan['episode'])
    else:
        ident, revision, request = body['task_id'], body['revision'], body['request_id']
        if (not isinstance(ident, str) or not re.fullmatch(r'[0-9a-f]{64}', ident) or type(revision) is not int
                or not isinstance(request, str) or not re.fullmatch(r'[\w-]{8,100}', request)):
            raise ValueError('Supply a task, its revision and a retry key.')
    path = chart.continuations.parent.parent / 'chart-follow-through.sqlite3'
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(_db(path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT payload FROM follow_through WHERE id=?', (ident,)).fetchone()
        task = json.loads(row[0]) if row else None
        if task and task['patient'] != chart.patient:
            raise PermissionError('This task belongs to a different synthetic chart.')
        if db.execute('SELECT 1 FROM follow_through_opt_out WHERE patient=?', (chart.patient,)).fetchone():
            if is_start or not task:
                raise PermissionError('This synthetic patient has opted out.')
            if task['stage'] != 'opted_out':
                raise PermissionError('This synthetic patient has opted out.')
        if is_start:
            if task:
                if task['source_sha256'] != chart.identity:
                    raise ValueError('The prior follow-up task is bound to an older source. Send for staff reconciliation.')
                return _public(task)
            task = {'id': ident, 'patient': chart.patient, 'source_sha256': chart.identity, 'plan': plan,
                    'stage': 'awaiting_permission', 'revision': 0, 'events': []}
            db.execute('INSERT INTO follow_through VALUES (?,?)', (ident, json.dumps(task)))
            return _public(task)
        if not task or task['source_sha256'] != chart.identity:
            raise ValueError('This task has no current source binding. Reopen the evidence for staff review.')
        prior = db.execute('SELECT payload FROM follow_through_events WHERE task=? AND request=?',
                           (ident, request)).fetchone()
        if prior:
            previous = json.loads(prior[0])
            if previous['action'] != action or previous['revision'] != revision + 1:
                raise ValueError('A retry key can only replay the original action.')
            return _public(task)
        if task['revision'] != revision or action not in STEPS.get(task['stage'], {}):
            raise ValueError('This action is unavailable. Open the current task before continuing.')
        now = datetime.now(UTC)
        next_state = STEPS[task['stage']][action]
        if action not in ('allow', 'decline', 'opt_out', 'acknowledge_team_handoff'):
            if now >= datetime.fromisoformat(task['permission_expires_at']):
                raise PermissionError('The simulated outreach permission expired.')
        event = {'id': _digest(ident, request), 'action': action, 'stage': next_state, 'at': now.isoformat(),
                 'revision': revision + 1, 'reference': task['plan']['reference']}
        if action == 'allow':
            task['permission_expires_at'] = (now + timedelta(hours=8)).isoformat()
        elif action == 'opt_out':
            db.execute('INSERT OR IGNORE INTO follow_through_opt_out VALUES (?)', (chart.patient,))
        elif action == 'book_mock_slot':
            event['appointment'] = {'id': 'mock-slot-'+event['id'][:16], 'status': 'booked',
                                    'date': task['plan']['due_date'], 'clinic': task['plan']['clinic']}
        elif action in ('receive_mock_attendance', 'receive_mock_no_show'):
            booked = next(e['appointment'] for e in task['events'] if 'appointment' in e)
            event['outcome'] = {'record_id': 'mock-visit-'+event['id'][:16], 'appointment_id': booked['id'],
                                'status': 'attended' if action == 'receive_mock_attendance' else 'missed'}
        task['events'].append(event)
        task.update(stage=next_state, revision=event['revision'])
        db.execute('INSERT INTO follow_through_events VALUES (?,?,?)', (ident, request, json.dumps(event)))
        db.execute('UPDATE follow_through SET payload=? WHERE id=?', (json.dumps(task), ident))
    return _public(task)
