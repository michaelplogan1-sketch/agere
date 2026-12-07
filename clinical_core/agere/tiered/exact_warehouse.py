"""Source-bound answers for explicit warehouse requests that need no model."""
from contextlib import closing
import re
import sqlite3

from ..clinical import decision_context
from ..clinical.request_language import NUMBER_WORDS
from . import bound_evidence, primary_findings, scoped_analytics, store


TOP = re.compile(r'\b(?:(?:which|what)\s+(?P<which>\d+|one|two|three|four|five|ten)\s+'
                 r'(?:hospitals?|facilit(?:y|ies)|organizations?)|top\s+(?P<top>\d+|one|two|three|four|five|ten)'
                 r'\s+(?:hospitals?|facilit(?:y|ies)|organizations?))\b', re.I)
STAYS = re.compile(r'\b(?:known )?inpatient discharges?\b', re.I)
PATIENT = re.compile(r'(?<![\w-])(?=[\w-]*\d)[A-Z][A-Z0-9]{0,7}-[A-Z0-9]{3,}(?:-[A-Z0-9]+)*(?![\w-])', re.I)
MEDICINE = re.compile(r'\breport(?:ed)?\s+(?:using|taking|use of)\s+([a-z][a-z0-9-]{1,45})\b', re.I)
REPORTED_USE = re.compile(r'^([^:\n]{1,120}):\s*reports? use on (\d{1,3})/(\d{1,3}) days?[^.\n]*\.', re.I | re.M)
NOTE_SENTENCE = r'(?:^|(?<=[.!?])[ \t]+)[ \t]*'
UNCONFIRMED = re.compile(
    NOTE_SENTENCE + r'(Attendance and (?:a )?new prescription (?:remain(?:s|ed)?|were|are) '
    r'(?:unconfirmed|not confirmed)\.)', re.I | re.M)
FOLLOWTHROUGH_STATUS = re.compile(
    NOTE_SENTENCE + r'(?P<quote>(?:A )?(?P<event>attendance|new prescription) '
    r'(?:(?:was|is) (?P<closed>(?:not )?(?:confirmed|issued))|remain(?:s|ed)? (?P<open>unconfirmed))\.)',
    re.I | re.M,
)
FOLLOW_UP_SECTION = re.compile(r'^(?:\d+\.[ \t]+)?follow[- ]up(?:[ \t]*:[ \t]*|[ \t]*\n)', re.I | re.M)
FOLLOW_UP = re.compile(r'(?P<quote>(?P<who>[^.;:\n]{1,80}?) reassessment if (?P<condition>[^.;\n]+); '
                       r'a visit is requested within (?P<window>\d{1,2}(?:[–-]\d{1,2})? days)\.)', re.I)


def inclusive_period(question,db):
    if re.search(r'\b(?:before|after|since|as of|at least|at most)\b',question,re.I):
        return None
    dates,_=bound_evidence.dates_in(question)
    if dates:
        if len(dates)!=2 or not re.search(r'\b(?:through|to|between)\b',question,re.I):
            return None
        period=tuple(sorted(dates))
    else:
        period=scoped_analytics.calendar_period(question)
    return period if period and period[1]<=store.as_of(db) else None


def discharge_patients(question,db):
    low=question.casefold()
    if not (STAYS.search(low) and 'discharge date' in low
            and re.search(r'\b(?:unique|distinct) patients\b',low)
            and primary_findings.covers(low,'unique distinct patients known inpatient discharge discharges count once '
            'discharge date stay stays include deceased patients use inclusive completed emergency department ed encounter '
            'encounters order either both event living alive')):
        return None
    intersect=bool(re.search(r'\b(?:emergency[- ]department|ed) encounter',low))
    if intersect and not all(s in low for s in ('both','completed','encounter event date','either order')):
        return None
    period=inclusive_period(question,db)
    if period is None:
        return None
    living=' AND s.patient_id '+decision_context.LIVING_PREDICATE if decision_context.population(question)['living_only'] else ''
    ed="""AND EXISTS (SELECT 1 FROM encounter e WHERE e.patient_id=s.patient_id
        AND e.type_concept='emergency_visit' AND e.status='completed' AND e.event_date BETWEEN :start AND :end)""" if intersect else ''
    query=f"""SELECT count(DISTINCT s.patient_id) FROM stay s WHERE s.type='inpatient'
               AND s.discharge_known=1 AND s.discharge_date BETWEEN :start AND :end {living} {ed}"""
    rows=primary_findings.read(db,query,{'start':period[0],'end':period[1]})
    if intersect:
        metric='patients with both a known inpatient discharge and a completed ED encounter'
    else:
        metric='patients with a known inpatient discharge'
    return primary_findings.deliver(question,None,'known_inpatient_discharge_patients',{},None,
        f'{rows[0][0]:,} distinct {metric} from {period[0]} through {period[1]}.',
        [primary_findings.table('Distinct patients',['Patients'],rows)],
        'The stay relation supplies the discharge-date denominator. Completed ED encounters use the governed encounter type and their own event dates.')


def hba1c_threshold(question,db):
    low=question.casefold()
    if not (re.search(r'\b(?:unique|distinct) patients\b',low) and 'current numeric' in low
            and 'event date' in low and re.search(r'\bpercent units\b',low)
            and primary_findings.covers(low,'unique distinct patients least current numeric hba c laboratory lab result results higher '
            'percent units event date count once include deceased patients use inclusive living alive')):
        return None
    threshold=re.search(r'\b(\d+(?:\.\d+)?)\s*%\s+or higher\b',low)
    if threshold is None or not 0<float(threshold[1])<=100:
        return None
    # The threshold phrase “at least one” modifies result frequency, not the date window.
    period=inclusive_period(low.replace('at least one','one'),db)
    if period is None:
        return None
    living=' AND patient_id '+decision_context.LIVING_PREDICATE if decision_context.population(question)['living_only'] else ''
    query=f"""SELECT count(DISTINCT patient_id) FROM measurement WHERE concept='hba1c' AND result_current=1
              AND unit_canonical='%' AND value_canonical>=:threshold AND event_date BETWEEN :start AND :end {living}"""
    rows=primary_findings.read(db,query,{'threshold':float(threshold[1]),'start':period[0],'end':period[1]})
    return primary_findings.deliver(question,None,'current_hba1c_threshold_patients',{},None,
        f'{rows[0][0]:,} distinct patients had a current numeric HbA1c result of at least {threshold[1]}% '
        f'from {period[0]} through {period[1]}.',
        [primary_findings.table('Distinct patients',['Patients'],rows)],
        'Threshold applied only to numeric percent-unit HbA1c observations by result event date.')


def latest_egfr(question,db):
    low=question.casefold()
    people=set(PATIENT.findall(question))
    days,_=bound_evidence.dates_in(question)
    if not (len(people)==1 and len(days)==1 and 'latest numeric egfr' in low and 'as of' in low
            and primary_findings.covers(PATIENT.sub('',low),'latest numeric egfr result patient value units unit date')):
        return None
    patient,day=next(iter(people)).upper(),next(iter(days))
    if day>store.as_of(db):
        return None
    sql="""WITH scoped AS (
        SELECT value,unit,event_date,record_id,coalesce(event_time,event_date) AS observation_time FROM measurement
        WHERE patient_id=:patient AND concept='egfr' AND result_current=1 AND value IS NOT NULL AND event_date<=:day
          AND coalesce(available_date,event_date)<=:day
    ) SELECT value,unit,event_date,record_id FROM scoped
      WHERE observation_time=(SELECT max(observation_time) FROM scoped) ORDER BY record_id"""
    rows=primary_findings.read(db,sql,{'patient':patient,'day':day},[patient])
    if not rows:
        return None
    values='; '.join(f'{value:g} {unit or "(unit unavailable)"} on {date}' for value,unit,date,_ in rows)
    return primary_findings.deliver(question,[patient],'latest_numeric_egfr',{},None,
        f'Latest current numeric eGFR for {patient} as of {day}: {values}.',
        [primary_findings.table('Original eGFR observation',['Value','Unit','Result date','Record ID'],rows)],
        'Each reported observation is tied to the latest recorded event time and its original record ID.')


def discharge_summary_followup(question,db):
    low=question.casefold()
    people=set(PATIENT.findall(question))
    days,_=bound_evidence.dates_in(question)
    if not (len(people)==1 and len(days)==1 and 'discharge summary' in low and 'routine follow-up' in low
            and all(s in low for s in ('condition','quote','how soon'))
            and primary_findings.covers(PATIENT.sub('',low),'patient discharge summary routine follow up requested '
            'under condition soon whom quote supporting sentence verbatim exact note')):
        return None
    patient,day=next(iter(people)).upper(),next(iter(days))
    if day>store.as_of(db):
        return None
    sql="""SELECT n.record_id,json_extract(r.payload,'$.text') FROM clinical_note n JOIN record r USING(record_id,patient_id)
        WHERE n.patient_id=:patient AND n.event_date=:day AND n.note_type='discharge_summary'
          AND coalesce(n.available_date,n.event_date)<=:as_of AND coalesce(r.available_date,n.event_date)<=:as_of LIMIT 2"""
    rows=primary_findings.read(db,sql,{'patient':patient,'day':day,'as_of':store.as_of(db)},[patient])
    if len(rows)!=1 or not isinstance(rows[0][1],str):
        return None
    record,text=rows[0]
    clues=[]
    for section in FOLLOW_UP_SECTION.finditer(text):
        clue=FOLLOW_UP.match(text,section.end())
        if clue:
            clues.append(clue)
    if len(clues)!=1:
        return None
    clue,=clues
    recipient = clue['who'].lower()
    return primary_findings.deliver(question,[patient],'dated_discharge_summary_followup',{},None,
        f'The note requested reassessment with the {recipient} within {clue["window"]} if {clue["condition"]}. '
        f'“{clue["quote"]}”',
        [primary_findings.table('Exact discharge-summary evidence',['Source record','Verbatim follow-up'],[(record,clue['quote'])])],
        'The visit, recipient, condition and timing are all stated in the original follow-up section.')


def rank_size(question):
    match = TOP.search(question)
    if not STAYS.search(question):
        return None
    if not match:
        singular = re.search(r'\bwhich (?:organization|hospital|facility)\b.*?\b(?:most|highest|greatest|largest)\b',question,re.I)
        ties = re.search(r'\b(?:tied for first|ties for first|include ties)\b',question,re.I)
        return 1 if singular and ties else None
    if not (match['top'] or re.search(r'\b(?:most|highest|greatest|largest)\b', question, re.I)):
        return None
    number = (match['which'] or match['top']).lower()
    count = int(number) if number.isdigit() else int(NUMBER_WORDS[number])
    if not 1 <= count <= 50:
        return None
    return count


def discharge_ranking(question, db):
    size = rank_size(question)
    if not size or not primary_findings.covers(question, 'top most highest greatest largest hospital hospitals facility facilities '
            'organization organizations known inpatient discharges discharge date dates ids id stays count counts calendar inclusive deceased '
            'one two three four five ten ties tie tied every report include including listed observed rankings ranked living alive return use'):
        return None
    if re.search(r'\b(?:before|after|since|as of|at least|at most)\b', question, re.I):
        return None
    dates, _ = bound_evidence.dates_in(question)
    if dates:
        if len(dates) != 2 or not re.search(r'\b(?:through|to|between)\b', question, re.I):
            return None
        period = tuple(sorted(dates))
    else:
        period = scoped_analytics.calendar_period(question)
    if not period or period[1] > store.as_of(db):
        return None
    living_only = decision_context.population(question)['living_only']
    scope = f' AND patient_id {decision_context.LIVING_PREDICATE}' if living_only else ''
    sql = f"""WITH counts AS (
        SELECT organization_id,count(*) AS stays FROM stay
        WHERE type='inpatient' AND discharge_known=1
          AND discharge_date BETWEEN :start AND :end AND organization_id IS NOT NULL {scope}
        GROUP BY organization_id
    ), ranked AS (
        SELECT rank() OVER (ORDER BY stays DESC) AS position, organization_id, stays FROM counts
    ) SELECT position, organization_id, stays FROM ranked WHERE position <= :size
      ORDER BY position, organization_id"""
    params = {'start': period[0], 'end': period[1], 'size': size}
    rows = primary_findings.read(db, sql, params)
    if not rows:
        return None
    details = ', '.join(f'{facility} ({stays})' for _, facility, stays in rows)
    tie = ' Tied facilities at the cutoff are included.' if len(rows) > size else ''
    return primary_findings.deliver(question, None, 'known_inpatient_discharge_ranking', {}, None,
        f'Known inpatient discharges by facility from {period[0]} through {period[1]}: {details}.{tie}',
        [primary_findings.table('Known inpatient discharges', ['Rank','Organization ID','Stays'], rows)],
        'One row per known inpatient stay in the warehouse stay relation, ranked by recorded discharge date.')


def appointment_outcomes(question, db):
    low = question.casefold()
    if not ('kept appointments' in low and re.search(r'\b(?:missed appointments?|no[- ]shows?)\b', low)
            and re.search(r'\bfinal no[- ]show\b', low) and re.search(r'\bhow many\b|\bcounts?\b', low)
            and primary_findings.covers(question, 'kept missed appointment appointments outcomes outcome scheduled dates date '
                'recorded count counts ids id distinct include observed only final no show noshow use treat calendar')):
        return None
    period = scoped_analytics.calendar_period(question)
    if not period or period[1] > store.as_of(db) or bound_evidence.dates_in(question)[0]:
        return None
    sql = """SELECT count(DISTINCT CASE WHEN kept=1 THEN appointment_id END),
               count(DISTINCT CASE WHEN lower(final_status) IN ('no_show','no-show','no show') THEN appointment_id END)
          FROM appointment WHERE substr(scheduled_date,1,10) BETWEEN :start AND :end"""
    rows = primary_findings.read(db, sql, {'start':period[0], 'end':period[1]})
    kept, missed = rows[0]
    return primary_findings.deliver(question, None, 'recorded_appointment_outcomes', {}, None,
        f'From {period[0]} through {period[1]}, {kept:,} appointments were kept and {missed:,} had a final no-show.',
        [primary_findings.table('Recorded appointments',['Kept appointments','Final no-shows'],rows)],
        'One query counts distinct appointment IDs by their recorded kept flag and final no-show status.')


def pharmacy_note(question, db):
    low = question.casefold()
    med = MEDICINE.search(question)
    people = set(PATIENT.findall(question))
    days, _ = bound_evidence.dates_in(question)
    if (not med or len(people) != 1 or len(days) != 1 or not re.search(r'\bprescription follow[- ]through note\b', low)
            or not re.search(r'\bhow often\b|\b(?:reported )?frequency\b', low)
            or not re.search(r'\b(?:confirm|confirmed|confirmation)\b', low)
            or not ('attendance' in low and 'new prescription' in low)):
        return None
    wording = PATIENT.sub('', question)
    wording = re.sub(r'\b'+re.escape(med[1])+r'\b', '', wording, count=1, flags=re.I)
    if not primary_findings.covers(wording, 'prescription follow through note often frequency report reported using taking '
            'use same confirm confirmed confirmation attendance attended scheduled review relevant quote exact verbatim text'):
        return None
    patient, day = next(iter(people)).upper(), next(iter(days))
    as_of = store.as_of(db)
    if day > as_of:
        return None
    sql = """SELECT n.record_id,json_extract(r.payload,'$.text')
          FROM clinical_note n JOIN record r USING(record_id,patient_id)
          WHERE n.patient_id=:patient AND n.event_date=:day AND n.note_type='prescription_followthrough'
            AND (n.available_date IS NULL OR n.available_date<=:as_of)
            AND (r.available_date IS NULL OR r.available_date<=:as_of) LIMIT 2"""
    rows = primary_findings.read(db, sql, {'patient':patient, 'day':day, 'as_of':as_of}, [patient])
    if len(rows) != 1 or not isinstance(rows[0][1], str):
        return None
    record, note = rows[0]
    usage = [m for m in REPORTED_USE.finditer(note) if re.search(r'\b'+re.escape(med[1])+r'\b', m[1], re.I)]
    if len(usage) != 1:
        return None
    took, days = map(int, usage[0].groups()[1:])
    if not 0 <= took <= days or days == 0:
        return None
    combined = [match[1] for match in UNCONFIRMED.finditer(note)]
    separate = list(FOLLOWTHROUGH_STATUS.finditer(note))
    evidence = [('Reported use', usage[0][0], record)]
    unmet = []
    if len(combined) == 1 and not separate:
        evidence.append(('Attendance and new prescription', combined[0], record))
    else:
        for event in ('Attendance', 'New prescription'):
            matches = {m['quote']: (m['closed'] or m['open']).lower() in ('confirmed', 'issued')
                       for m in separate if m['event'].lower() == event.lower()
                       and (event == 'New prescription' or 'issued' not in (m['closed'] or '').lower())}
            matches.update(dict.fromkeys(combined, False))
            if len(set(matches.values())) == 1:
                evidence.extend((event, quote, record) for quote in matches)
            else:
                unmet.append(f'Whether the note confirms {event.lower()} remains unresolved.')
    summary = ' '.join(f'“{quote}”' for quote in dict.fromkeys(row[1] for row in evidence[1:]))
    answer = primary_findings.deliver(question, [patient], 'dated_prescription_followthrough', {}, None,
        f'The patient reported using {med[1].lower()} on {took} of {days} days. {summary}'.rstrip(),
        [primary_findings.table('Original note evidence',['Finding','Exact quote','Source record'],evidence)],
        'This is the patient’s report in the dated note. Attendance and prescription status use the note’s explicit wording.',
        unmet=unmet)
    answer['answer']['sources'] = [record]
    return answer


def answer(question):
    low = question.casefold()
    operation = (discharge_ranking if rank_size(question) else
                 appointment_outcomes if 'kept appointments' in low else
                 pharmacy_note if re.search(r'\bprescription follow[- ]through note\b', low) else
                 discharge_summary_followup if 'discharge summary' in low and 'routine follow-up' in low else
                 discharge_patients if STAYS.search(low) else
                 hba1c_threshold if 'hba1c' in low else
                 latest_egfr if 'latest numeric egfr' in low else None)
    if operation is None or store.foreign() or store.mapping():
        return None
    try:
        with closing(store.connect()) as db:
            return operation(question, db)
    except (sqlite3.OperationalError, ValueError, store.RecipeError):
        return None  # The ordinary planner still handles sources with other schemas and requests outside these forms.
