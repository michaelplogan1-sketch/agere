"""Read the latest recorded measurements for one patient directly from source rows."""
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, timezone
from decimal import Decimal
import json
import re
import sqlite3
from typing import NamedTuple

from ..clinical import answer_release, ask_context
from ..clinical.local_compiler import MEASUREMENT_ALIASES
from . import bound_evidence, cohort_evidence, primary_findings, store


LOOKUP = re.compile(
    r"(?:(?:please )?(?:show|give|tell)(?: me)?|what (?:is|are|was|were)|what's|which (?:is|are|was|were))?\s*"
    r"(?:(?:the|my) )?(?:most recent|latest|last) (.+)"
)
ROUTINE_LOOKUP = (
    r"(?:what (?:is|was)|give|find|show) (?:this patient's |the patient's |the |my )?(?:latest|most recent|last) (?:recorded )?(.+)",
    r"what did (?:the|my|this) chart (?:last|most recently) record for (.+)",
)
DISPLAY_FIELD = r"(?:recorded (?:date|day)|value|result|reading|measurement|date|day|time|units?)"
METADATA = (
    r"(?:what|which) (?:day and time|date and time|day|date|time) (?:was it|were they) (?:taken|recorded)",
    r"(?:and )?(?:was|is) (?:it|that) (?:a )?(?:finished(?: final)?|final)(?: result)?",
    r"(?:and )?(?:were|are) they (?:all )?final(?: results)?",
    r"(?:i'd like |please (?:show|give|include) |include |show |give )?(?:me )?(?:the )?(?:date|day|time|units?)"
    r"(?: and (?:the )?(?:date|day|time|units?))*(?: for each)?",
    r"(?:and )?(?:(?:to know )?whether (?:they were|these were)|were (?:they|these)) (?:all )?(?:taken|recorded) on the same day",
    r"what were they(?: with their units)?",
    r"(?:and )?how many days apart were (?:they|those (?:two )?(?:measurements|readings))",
    rf"(?:please )?(?:give|include|report|show) (?:(?:the|its) )?{DISPLAY_FIELD}"
    rf"(?:(?:\s*,\s*(?:and )?| (?:with|and|in|on) )(?:the |its |what )?{DISPLAY_FIELD})*",
    r"what (?:is|was) (?:it|the (?:value|result|reading))(?: and)?(?: in what units)?(?: and)?(?: on what date)?",
    r"when was (?:it|that (?:measurement|result|reading)) (?:recorded|taken|measured)(?: and (?:in )?what units)?",
)
ALIASES = {
    'bp': 'blood pressure', 'heart rate': 'pulse', 'hemoglobin a1c': 'hba1c',
    'a1c': 'hba1c', 'body weight': 'weight', 'body temperature': 'temperature',
    'white blood cell count': 'wbc', 'oxygen saturation': 'spo2',
    'systolic blood pressure': 'systolic_bp', 'diastolic blood pressure': 'diastolic_bp',
}
REQUIRED = set('record_id patient_id name concept loinc event_date event_time value unit result_status result_current excluded_reason value_censor'.split())

LAB_NAMES = {alias: (concept, None) for concept, aliases in MEASUREMENT_ALIASES.items() for alias in aliases}
LAB_NAMES.update({
    'white blood cell count': ('wbc', None),
    'leukocytes': ('wbc', None),
    'leukocyte': ('wbc', '6690-2'),
    'leukocyte count': ('wbc', '6690-2'),
    'arterial oxygen partial pressure': (None, '2703-7'),
    'pao2': (None, '2703-7'),
    'arterial ph': (None, '2744-1'),
    'arterial carbon dioxide partial pressure': (None, '2019-8'),
    'paco2': (None, '2019-8'),
    'lactate': (None, '2524-7'),
    'blood urea nitrogen': ('bun', '3094-0'),
    'ventilator fio2': (None, '3150-0'),
    'peep': (None, '20077-4'),
    'set tidal volume': (None, None),
    'plateau pressure': (None, None),
    'emergency severity index': (None, None),
    'esi': (None, None),
    'respiratory rate': ('respiratory_rate', '9279-1'),
    'estimated glomerular filtration rate': ('egfr', '33914-3'),
    'egfr': ('egfr', '33914-3'),
    'high-sensitivity troponin t': (None, '67151-1'),
    'high sensitivity troponin t': (None, '67151-1'),
    'hs-troponin t': (None, '67151-1'),
    'oxygen saturation': ('spo2', '2708-6'),
    'measured weight': ('weight', '29463-7'),
    'weight': ('weight', '29463-7'),
    'body temperature': ('temperature', '8310-5'),
    'temperature': ('temperature', '8310-5'),
    'body height': ('height', '8302-2'),
    'height': ('height', '8302-2'),
    'recumbent height': (None, '8306-3'),
    'body mass index': ('bmi', '39156-5'),
    'bmi': ('bmi', '39156-5'),
})
ORAL_TEMPERATURE_LABELS = (
    'oral temperature', 'temperature oral', 'oral body temperature', 'body temperature oral',
    'temperature (oral)', 'body temperature (oral)',
)
LAB_NAMES.update(dict.fromkeys(ORAL_TEMPERATURE_LABELS, (None, '8331-1')))
MACHINE_VITALS = {
    'blood_pressure_diastolic':'diastolic blood pressure', 'blood_pressure_systolic':'systolic blood pressure',
    'diastolic_bp':'diastolic blood pressure', 'systolic_bp':'systolic blood pressure',
    'oxygen_saturation_percent':'oxygen saturation', 'temperature_c':'temperature',
}
DATED_WORDS = set("""for of on in during at from to was were is are do does you the my what which when show tell me give
    please had did have report reported record recorded observe observed test tests count result results value values reading
    readings lab labs laboratory include including with and or a an each their its it unit units where applicable
    collection collected time times utc date dates cite exact dated source sources evidence reference references
    observation observations both name fhir id ids selected chart ed triage exact sources
    compare change signed morning evening measured minus difference earlier later between how state her his say whether
    one higher lower increased decreased rose fell equal same unchanged direction went up down charted changed they
    read original measurement measurements first second two rise fall go can pull much all every""".split())
EXPLICIT_DAY = re.compile(
    r"\b(?:\d{4}-\d{2}-\d{2}|(?:" + bound_evidence.MONTH + r")\.?\s+\d{1,2}(?:st|nd|rd|th)?[,]?\s+\d{4})\b",
    re.I,
)
MONTH_DAY = re.compile(r'\b(?:'+bound_evidence.MONTH+r')\.?\s+\d{1,2}(?:st|nd|rd|th)?\b', re.I)
ED_VISIT = re.compile(r"\b(?:ed|er|emergency department) (?:visit|encounter)\b")
ED_TRIAGE = re.compile(r'\b(?:ed|er|emergency department) triage\b')
CLOCK = re.compile(r'\b([01]\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?\b')
UNIT = re.compile(r'\b(?:mg/dl|mmol/l|mmhg|kg)\b')
OPTIONAL_UNIT = re.compile(r'\b(units?)\s+(?:if|where)\s+applicable\b')
CORRECTED = re.compile(r'\b(?:corrected|amended)\b',re.I)
CITATION_QUANTITY = re.compile(
    r'\bcite (?:(?:the|that|those|each|both|all) )?(?:(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten) )?'
    r'((?:exact )?(?:(?:source|original) )?observations?(?: ids?)?)\b'
)
LATEST_CITATION = re.compile(
    r'(?:\s*[,;.]\s*|\s+and\s+)(?:and\s+)?(?:please\s+)?cite '
    r'(?:(?:the|each|both|all) )?(?:exact )?(?:original |source )?'
    r'(?:observations?|(?:lab |measurement )?records?)(?: ids?)?[.!?]*$',
    re.I,
)


class DatedObservations(NamedTuple):
    days: list[str]
    emergency: bool
    measurements: list[tuple[str | None, str | None, str]]
    clocks: list[str]
    compare: bool
    units: set[str]


def dated_lab_scope(question, patient_name):
    """Keep the single-day scope interface used by the existing chart tools."""
    scope = _dated_scope(question, patient_name)
    if scope and len(scope.days) == 1 and not (scope.clocks or scope.compare):
        return scope.days[0], scope.emergency, [(concept, loinc) for concept, loinc, _ in scope.measurements]
    return None


def _dated_scope(question, patient_name, *, allow_recorded_clock=False):
    """Bind the full measurement question before executing a patient-scoped read."""
    text = ' '.join(question.casefold().replace('’', "'").split())
    text = re.sub(r'\b\w+_\w+\b',
                  lambda word: MACHINE_VITALS.get(word[0],word[0].replace('_',' ')),text)
    explicit = [bound_evidence.dates_in(match.group())[0] for match in EXPLICIT_DAY.finditer(text)]
    if not explicit or any(len(found) != 1 for found in explicit):
        return None
    parsed_days, _ = bound_evidence.dates_in(text)
    if not 1<=len(parsed_days)<=2:
        return None
    try:
        days = sorted(date.fromisoformat(day).isoformat() for day in parsed_days)
    except ValueError:
        return None
    if isinstance(patient_name, str) and patient_name.strip():
        label = re.escape(' '.join(patient_name.casefold().split()))
        text = re.sub(r"\bin " + label + r"'s (?:chart )?history\b", '', text)
        text = re.sub(r"(?<!\w)" + label + r"(?:'s)?(?!\w)", '', text)
    text = re.sub(r'\bin my (?:chart )?history\b', '', text)
    is_ed = bool(ED_VISIT.search(text) or ED_TRIAGE.search(text))
    text = ED_TRIAGE.sub('', ED_VISIT.sub('', MONTH_DAY.sub('',EXPLICIT_DAY.sub('', text))))
    clocks = list(dict.fromkeys(match.group() for match in CLOCK.finditer(text)))
    if clocks and (('utc' not in text and not allow_recorded_clock) or len(days)!=1 or len(clocks)>2):
        return None
    text = CLOCK.sub('', text)
    text = OPTIONAL_UNIT.sub(r'\1', text)
    explicit_units = set(UNIT.findall(text))
    text = UNIT.sub('', text)
    delta = bool(re.search(
        r'\b(?:chang(?:e|ed)|difference|minus|higher|lower|increas(?:e|ed)|decreas(?:e|ed)|'
        r'rose|fell|rise|fall|(?:go|went) (?:up|down))\b', text))
    # An ordinal points to the order of mention. Only share the chronological
    # calculation when that order agrees with the requested observations.
    if delta and re.search(r'\b(?:latter|second|first)\b', text):
        forward = re.search(r'\bfrom (?:the )?first to (?:the )?second\b',text)
        if forward and len(clocks)==2:
            if clocks!=sorted(clocks):
                return None
            text = text[:forward.start()]+' '+text[forward.end():]
        elif len(explicit) != 2 or [next(iter(found)) for found in explicit] != days:
            return None
        else:
            text = re.sub(r'\blatter\b', 'later', text)
            if re.search(r'\bfirst\b', text) and not re.search(r'\bcompared (?:with|to) the first\b', text):
                return None
            text = re.sub(r'\bcompared (?:with|to) the first\b', '', text)
    if delta:
        if len(days) != 2 and len(clocks) != 2:
            return None
        if len(days)==2:
            # Accept chronological comparison or an explicit later-minus-earlier expression.
            earlier, later = sorted(days)
            if 'minus' in text:
                from calendar import month_name, month_abbr
                def month(day):
                    index = int(day[5:7])
                    return '(?:'+month_name[index].lower()+'|'+month_abbr[index].lower()+')'
                if earlier[5:7] == later[5:7] or not re.search(
                        r'\b'+month(later)+r'-minus-'+month(earlier)+r'\b', text):
                    return None
                text = re.sub(r'\b'+month(later)+r'-minus-'+month(earlier)+r'\b', 'change', text)
            elif re.search(r'\b(?:increase|decrease|from|to)\b', text):
                return None
        elif re.search(r'\bevening\s+to\s+morning\b', text):
            return None
    # A note is an acceptable alternative citation only when the wording
    # explicitly allows either the observation or its containing note.
    text = re.sub(r"\bor (?:the )?(?:dated )?note that contains it\b", "", text)
    text = CITATION_QUANTITY.sub(lambda matched: 'cite '+matched[1].replace('original ',''),text)
    text = re.sub(r'(?<!\w)(?<!systolic )(?<!diastolic )blood pressures?(?!\w)',
                  'systolic blood pressure and diastolic blood pressure',text)
    named = []
    for alias in sorted(LAB_NAMES, key=len, reverse=True):
        if alias.endswith(' index'):
            term = re.escape(alias.removesuffix('index')) + r'(?:index(?:es)?|indices)'
        else:
            term = re.escape(alias) + ('' if alias.endswith('s') else 's?')
        text, count = re.subn(r'(?<!\w)' + term + r'(?!\w)', ' ', text)
        if count:
            concept, loinc = LAB_NAMES[alias]
            label = {'esi':'emergency severity index'}.get(alias,alias)
            if alias in ORAL_TEMPERATURE_LABELS:
                label = 'oral temperature'
            named.append((concept, loinc, label))
    corrected = bool(CORRECTED.search(text))
    if corrected and (len(days)!=1 or delta or len(named)!=1):
        return None
    if corrected:
        text=re.sub(r'\bblood\b',' ',CORRECTED.sub(' ',text))
    if not named or set(re.findall(r'[\w-]+', text)) - DATED_WORDS:
        return None
    selectors = {}
    for concept, loinc, label in named:
        selectors.setdefault((concept, loinc) if concept or loinc else (label,), (concept, loinc, label))
    return DatedObservations(days, is_ed, list(selectors.values()), sorted(clocks), delta, explicit_units)


def resolve_paired_dates(question, patient, patient_name=None, *, choose=None):
    """Resolve omitted years against the current records for the requested analyte."""
    matches=list(MONTH_DAY.finditer(question))
    if len(matches) not in ((1,2) if choose else (2,)) or bound_evidence.dates_in(question)[1]:
        return None
    # First validate the complete request, including modifiers, without selecting a real year.
    sample=MONTH_DAY.sub(lambda m: m[0]+' 2000',question)
    scope=_dated_scope(sample,patient_name)
    if (not scope or len(scope.days)!=len(matches) or (len(matches)==2 and not scope.compare)
            or len(scope.measurements)!=1 or scope.emergency):
        return None
    concept,loinc,label=scope.measurements[0]
    days=[next(iter(bound_evidence.dates_in(match[0]+' 2000')[0]))[5:] for match in matches]
    sql="""SELECT DISTINCT m.event_date FROM measurement m JOIN record r USING(record_id,patient_id)
        WHERE m.patient_id=:patient AND r.stream IN ('labs','vitals')
          AND substr(m.event_date,6) IN (:first,:second)
          AND (m.concept=:concept OR m.loinc=:loinc OR lower(trim(m.name))=:label)
          AND m.result_current=1 AND m.excluded_reason IS NULL
          AND lower(m.result_status) IN ('final','corrected','amended')
        ORDER BY m.event_date LIMIT 13"""
    params=dict(patient=patient,first=days[0],second=days[-1],concept=concept,loinc=loinc,label=label)
    try:
        with closing(store.connect(cohort=[patient])) as db:
            found=primary_findings.read(db,sql,params,[patient])
    except sqlite3.OperationalError:
        return None
    by_day={day:[full for full, in found if full[5:]==day] for day in days}
    if not all(by_day.values()) or (not choose and any(len(full)!=1 for full in by_day.values())):
        return None
    resolved=[]
    ambiguous=any(len(full)>1 for full in by_day.values())
    for match,day in zip(matches,days):
        options=by_day[day]
        full=options[0] if len(options)==1 else choose(
            f'date:{day}', f'Which {match[0]} did you mean?',
            f'The chart has {label} results for this calendar date in more than one year.',
            [(option,option) for option in options], truncated=len(found)==13)
        if full is None:
            return None
        resolved.append(full)
    if not ambiguous and len({day[:4] for day in resolved})!=1:
        return None
    full=iter(resolved)
    return MONTH_DAY.sub(lambda _: next(full),question)


def dated_lab_answer(question, patient, patient_name=None, *, allow_recorded_clock=False, choose=None):
    scope = _dated_scope(question, patient_name, allow_recorded_clock=allow_recorded_clock)
    if scope is None:
        return None
    days, is_ed, requested, clocks, delta, explicit_units = scope
    recorded_clock = bool(clocks and not re.search(r'\butc\b',question,re.I))
    if recorded_clock and not choose and (not delta or len(clocks)!=2):
        return None
    corrected=int(bool(CORRECTED.search(question)))
    operation = 'dated_lab_observations'
    if ask_context.bind_execution_scope(operation, patient=patient, measurement_dates=days,
            clock='recorded_display_time' if recorded_clock else 'event_date',
            **{('observation_times_as_recorded' if recorded_clock else 'observation_times_utc'):clocks},
            emergency_only=is_ed,
            measurements=[concept or loinc or label for concept, loinc, label in requested]):
        return None
    # The trusted adapter projects only scalar observation fields, never
    # whole record payloads or model-authored SQL.
    sql = """SELECT m.record_id,m.name,m.event_date,m.event_time,m.value,m.unit,m.result_status,
                    m.concept,m.loinc,
                    coalesce(json_extract(r.payload,'$.source_observation_id'),
                      CASE WHEN json_extract(r.payload,'$.resourceType')='Observation'
                      THEN 'Observation/'||json_extract(r.payload,'$.id') END,
                      json_extract(r.payload,'$.source_vital_observations.'||m.name||'.id')) AS source_id,
                    coalesce(json_extract(r.payload,'$.source_vital_observations.'||m.name||'.field'), 'value') AS source_field,
                    json_extract(r.payload,'$.source_vital_observations.'||m.name||'.unit') AS source_unit,
                    json_extract(r.payload,'$.source_vital_observations.'||m.name||'.value') AS source_value,
                    json_extract(r.payload,'$.source_collection_time') AS collection_time,
                    coalesce(json_extract(r.payload,'$.event_time'),
                             json_extract(r.payload,'$.effectiveDateTime')) AS source_event_time,
                    ((json_type(r.payload,'$.value') IN ('integer','real')
                     AND json_extract(r.payload,'$.value')=m.value
                     AND json_extract(r.payload,'$.unit') IS m.unit)
                     OR (json_extract(r.payload,'$.resourceType')='Observation'
                         AND json_extract(r.payload,'$.valueQuantity.value')=m.value
                         AND coalesce(json_extract(r.payload,'$.valueQuantity.unit'),json_extract(r.payload,'$.valueQuantity.code')) IS m.unit)
                     OR (r.stream='vitals'
                         AND json_type(r.payload,'$.'||m.name) IN ('integer','real')
                         AND json_extract(r.payload,'$.'||m.name)=m.value
                         AND json_extract(r.payload,'$.units.'||m.name) IS m.unit
                         AND json_extract(r.payload,'$.source_vital_observations.'||m.name||'.id') IS NOT NULL)) AS source_matches,
                    json_extract(r.payload,'$._lineage[0].file') AS file
             FROM measurement m JOIN record r ON r.patient_id=m.patient_id AND r.record_id=m.record_id
             WHERE m.patient_id=:patient AND r.stream IN ('labs','vitals') AND m.event_date=:day
               AND m.result_current=1 AND m.excluded_reason IS NULL
               AND (:corrected=0 OR lower(m.result_status) IN ('corrected','amended'))
               AND (lower(m.result_status) IN ('final','corrected','amended') OR (r.stream='vitals'
                    AND lower(json_extract(r.payload,'$.source_vital_observations.'||m.name||'.status'))
                        IN ('final','corrected','amended')))
               AND m.value IS NOT NULL AND coalesce(m.value_censor,'') IN ('','=')
               AND (m.concept=:concept OR m.loinc=:loinc
                    OR lower(trim(m.name)) IN (SELECT value FROM json_each(:labels)))
               AND (:clock='' OR CASE WHEN :recorded_clock THEN
                    substr(coalesce(json_extract(r.payload,'$.event_time'),json_extract(r.payload,'$.effectiveDateTime')),
                           12,length(:clock)) ELSE substr(strftime('%H:%M:%S',m.event_time),1,length(:clock)) END=:clock)
            """
    if is_ed:
        sql += """ AND EXISTS (
                   SELECT 1 FROM encounter e WHERE e.patient_id=m.patient_id
                     AND e.encounter_id=json_extract(r.payload,'$.encounter_id')
                     AND e.event_date=:day AND e.type_concept='emergency_visit')"""
    sql += ' ORDER BY m.event_time,m.record_id LIMIT 65'
    wording = re.split(r'\bcite\b',question,maxsplit=1,flags=re.I)[0]
    multiple = re.search(r'\b(?:all|every|both|values|readings|results|observations|measurements)\b',wording,re.I)
    singular = re.search(r'\b(?:what|which)\s+(?:was|is)\b',wording,re.I) and not multiple
    rows = {}
    complete = True
    with closing(store.connect(cohort=[patient])) as db:
        if not REQUIRED <= {r[1] for r in db.execute('PRAGMA table_info(measurement)')}:
            return None
        if is_ed and not db.execute("SELECT 1 FROM sqlite_master WHERE name='encounter'").fetchone():
            return None
        for day, clock in ((day, clock) for day in days for clock in (clocks or [''])):
            for concept, loinc, label in requested:
                params = {'patient': patient, 'day': day, 'concept': concept,
                          'loinc': loinc, 'labels':json.dumps(ORAL_TEMPERATURE_LABELS
                          if label=='oral temperature' else [label]), 'clock':clock,'corrected':corrected,
                          'recorded_clock':int(recorded_clock)}
                cursor = db.execute(sql, params)
                columns = [column[0] for column in cursor.description]
                values = cursor.fetchall()
                points = [dict(zip(columns, value)) for value in values]
                if len(points) > 64 and not choose:
                    return None
                if recorded_clock and any(not (point['source_event_time'] or '').startswith(day+'T') for point in points):
                    return None
                complete = complete and bool(points)
                for point in points:
                    if not point.pop('source_matches') or not point['source_id']:
                        return None
                    if explicit_units and (point['unit'] or '').lower() not in explicit_units:
                        return None
                ask_context.query_result(sql, params, columns, [list(value) for value in values], [patient])
                if choose and len(points)>1 and (delta or singular or clocks and not multiple):
                    when=f'{day} at {clock}' if clock else day
                    selected=choose(f'observation:{day}:{clock}:{label}', f'Which {label} result on {when} did you mean?',
                        'More than one current observation matches that date or time.',
                        [(f"{point['source_event_time'] or point['event_time'] or day} · "
                          f"{point['source_id']} · {point['value']:g} {point['unit'] or ''}".rstrip(), point['record_id'])
                         for point in points], truncated=len(points)>64)
                    if selected is None:
                        return None
                    points=[point for point in points if point['record_id']==selected]
                elif len(points)>64:
                    return None
                for point in points:
                    rows[(point['record_id'], point['name'])] = point
    if not rows:
        return None
    if recorded_clock:
        offsets={datetime.fromisoformat(row['source_event_time'].replace('Z','+00:00')).utcoffset() for row in rows.values()}
        if None in offsets or len(offsets)!=1:
            return None
    findings, sources, lines = [], [], []
    for number, row in enumerate(rows.values(), start=1):
        when = row['source_event_time'] if recorded_clock else row['collection_time'] or row['event_time']
        label = 'collected' if row['collection_time'] and not recorded_clock else 'recorded'
        if when:
            stamp = datetime.fromisoformat(when.replace('Z', '+00:00'))
            if stamp.utcoffset() is None:
                return None
            display = stamp if recorded_clock else stamp.astimezone(timezone.utc)
            clock = display.strftime('%H:%M:%S').removesuffix(':00')
            zone = 'UTC' if display.utcoffset().total_seconds()==0 else 'UTC'+display.strftime('%z')
            when = f"{display.date().isoformat()} at {clock} {zone}"
        else:
            when = row['event_date']
        value = row['value']
        value_text = format(int(value)) if int(value) == value else str(value)
        unit = ' unitless' if row['unit'] == '1' else (' ' + row['unit'] if row['unit'] else '')
        original_unit = row['source_unit']
        original_value = row['source_value']
        source_value_text = value_text if original_value is None else str(original_value)
        if original_value is not None and original_value!=value:
            shown_unit = f' {original_unit}' if original_unit else ''
            unit_note = f' (source value {source_value_text}{shown_unit})'
        else:
            unit_note = f" (source unit {original_unit})" if original_unit and original_unit != row['unit'] else ''
        finding = f"{row['name']}: {value_text}{unit}{unit_note}, {label} {when}."
        lines.append(f'{finding} [{number}]')
        findings.append({'finding': finding, 'citations': [number]})
        sources.append({'number': number, 'record_id': row['record_id'], 'date': row['event_date'],
                        'title': row['name'], 'source_id': row['source_id'], 'file': row['file'],
                        'field': row['source_field'], 'excerpt': source_value_text})
    if delta:
        measurements = list(rows.values())
        if (len(requested)!=1 or len(measurements)!=2 or not complete
                or measurements[0]['unit']!=measurements[1]['unit']):
            return None
        change = Decimal(str(measurements[1]['value'])) - Decimal(str(measurements[0]['value']))
        direction = 'higher' if change>0 else 'lower' if change<0 else 'unchanged'
        finding = (f"Change from the earlier to the later observation: {change:+f} {measurements[0]['unit']}. "
                   f'The later value was {direction}.')
        lines.append(f'{finding} [1] [2]')
        findings.append({'finding':finding,'citations':[1,2]})
    missing = [] if complete else ['The chart has no verified result for at least one requested observation in this scope.']
    if 'collection' in question.casefold() or 'collected' in question.casefold():
        if any(not row['collection_time'] for row in rows.values()):
            missing.append('Collection time was not established for every row. Where available, the recorded observation time is shown.')
    trace = {'selected': operation, 'outcome': 'executed', 'record_ids': [r['record_id'] for r in rows.values()]}
    if delta:
        ask_context.evidence_checklist(operation, {'patient': patient, 'clock': 'event_date'}, [
            *({'id': f'observation:{index}', 'request': f'Observation on {source["date"]}',
               'status': 'resolved', 'evidence_ids': [source['record_id']],
               'field': source['field']} for index, source in enumerate(sources, start=1)),
            {'id': 'comparison', 'request': 'Compare the two observations', 'status': 'resolved',
             'evidence_ids': trace['record_ids']},
        ], cohort=[patient])
    ask_context.remember('capability_dispatch', trace, cohort=[patient])
    result = {'answer': {'status': 'partial' if missing else 'answered', 'headline': '\n'.join(lines),
                         'table': list(rows.values()), 'sources': trace['record_ids'], 'limitations': [], 'missing': missing},
              'planner_receipt': {'final_tier': trace['selected'], 'new_paid_api_calls': 0, 'tool_selection': trace},
              'record_citations': {'findings': findings, 'sources': sources}}
    answer_release.bind_computation(question, result, trace['selected'], [patient])
    return result


def recorded_comparison(question, patient, patient_name=None):
    """Two unique numeric observations can be compared on the recorded measurement projection."""
    if re.search(r'\b(?:cit(?:e|ation)s?|exact source|original|collection|collected|corrected|amended|final|am|pm|morning|evening)\b',question,re.I):
        return None
    scope=_dated_scope(question,patient_name)
    if scope is None:
        return None
    days,is_ed,measurements,clocks,delta,units=scope
    if len(days)!=2 or len(measurements)!=1 or is_ed or clocks or not delta:
        return None
    concept,_,label=measurements[0]
    if not concept or ask_context.bind_execution_scope('recorded_measurement_comparison',
            patient=patient, measurement_dates=days, clock='event_date', measurements=[concept]):
        return None
    sql='''SELECT record_id,event_date,value,unit FROM measurement WHERE patient_id=:patient
           AND concept=:concept AND event_date IN (:earlier,:later) AND result_current=1 AND excluded_reason IS NULL
           AND typeof(value) IN ('integer','real') AND coalesce(value_censor,'') IN ('','=')
           AND lower(coalesce(result_status,'')) NOT IN ('cancelled','entered-in-error','entered_in_error')
           ORDER BY event_date,record_id LIMIT 33'''
    params={'patient':patient,'concept':concept,'earlier':days[0],'later':days[1]}
    try:
        with closing(store.connect(cohort=[patient])) as db:
            rows=primary_findings.read(db,sql,params,[patient])
    except sqlite3.OperationalError:
        return None
    if len(rows)==33:
        return None
    observed={day:{(val,unit) for _,d,val,unit in rows if d==day} for day in days}
    if any(len(values)!=1 for values in observed.values()):
        return None
    (before,unit),(after,later_unit)=(next(iter(observed[day])) for day in days)
    if not unit or unit!=later_unit or (units and unit.casefold() not in units):
        return None
    difference=Decimal(str(after))-Decimal(str(before))
    direction='higher' if difference>0 else 'lower' if difference<0 else 'unchanged'
    text=(f'The recorded {label} was {before:g} {unit} on {days[0]} and {after:g} {unit} on {days[1]}. '
          f'The later value was {direction}. Change: {difference:+f} {unit}.')
    table=primary_findings.table('Recorded measurements',('Record ID','Measurement date','Recorded value','Unit'),rows)
    out=primary_findings.deliver(question,[patient],'recorded_measurement_comparison',{},None,text,[table],
        'Compared unique current numeric values in the selected patient chart for the two requested dates.')
    out['answer']['sources']=list(dict.fromkeys(r[0] for r in rows))
    return out


def bind(question):
    """Every word must describe an observation or a supported display field."""
    text = ' '.join(LATEST_CITATION.sub('', question).casefold().replace('’', "'").replace('(', ' ').replace(')', ' ').split())
    original = text
    text = re.sub(r'(?<=\w),\s+(?:and\s+)?(?=(?:in what |on what |the )?(?:value|result|date|day|time|units?)\b)', ' and ', text)
    text = re.sub(r'\band (when was (?:it|that (?:measurement|result|reading)) (?:recorded|taken|measured))\b',r'? \1',text)
    parts = [p.strip(' ,') for p in re.split(r'[?.!;]+', text) if p.strip(' ,')]
    original_parts = [p.strip() for p in re.split(r'[?,.!;]+', original) if p.strip()]
    return _bind_lookup_parts(parts) or _bind_lookup_parts(original_parts)


def _bind_lookup_parts(parts):
    if not parts:
        return None
    match=next((m for rule in ROUTINE_LOOKUP if (m:=re.fullmatch(rule,parts[0]))),None)
    match=match or LOOKUP.fullmatch(parts[0]) or re.fullmatch(r'when (?:were|was) my (.+) (?:last|most recently) (?:measured|recorded|taken)',parts[0])
    if not match:
        return None
    for tail in parts[1:]:
        if not any(re.fullmatch(rule, tail) for rule in METADATA):
            return None
    subject = re.sub(r' (?:(?:in|from|on) (?:my|the|this) (?:chart|record)|for this patient)$', '', match[1])
    subject = subject.removeprefix('recorded ')
    subject = re.sub(r' (?:readings?|measurements?|results?|values?)$', '', subject)
    names = [re.sub(r' (?:readings?|measurements?|results?|values?)$', '', name) for name in subject.split(' and ')]
    if not 1 <= len(names) <= 6 or any(not re.fullmatch(r"[a-z][a-z0-9 -]{0,63}", n) for n in names):
        return None
    return list(dict.fromkeys(ALIASES.get(n, n) for n in names))


def point_time(row):
    raw = row['event_time']
    if not raw:
        return None
    try:
        value = datetime.fromisoformat(raw.replace('Z','+00:00'))
        return value.timestamp() if value.utcoffset() is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def observation_filter(name):
    where = 'lower(name)=:name OR lower(concept)=:name'
    if name == 'blood pressure':
        where = """concept IN ('systolic_bp','diastolic_bp') OR
            loinc IN ('8480-6','8462-4','8461-6','8459-0','8460-8','8455-8','8453-3','8454-1')"""
    elif name == 'pulse':
        where = "lower(name) IN ('pulse','pulse sitting','heart rate','heart rate sitting') OR concept IN ('pulse','heart_rate')"
    elif name == 'height':
        where = "concept='height' OR lower(name) IN ('height','body height','height/length measured','standing height')"
    return where


def latest(db, patient, name):
    where = observation_filter(name)
    sql = f"""WITH observed AS (
        SELECT record_id,name,concept,loinc,event_date,event_time,value,unit,result_status,value_censor
        FROM measurement WHERE patient_id=:patient AND result_current=1 AND excluded_reason IS NULL
        AND ({where})), latest AS (SELECT max(event_date) AS day FROM observed)
        SELECT observed.* FROM observed JOIN latest ON observed.event_date=latest.day
        ORDER BY record_id,name LIMIT 257"""
    rows = cohort_evidence.materialize(db, sql, {'patient':patient,'name':name}, [patient])
    if not rows or len(rows)>256:
        return []
    times = [point_time(r) for r in rows]
    if any(t is None for t in times):
        if any(r['event_time'] for r in rows) or len({r['record_id'] for r in rows})>1:
            return []
    else:
        last = max(times)
        rows = [row for row,t in zip(rows,times) if t == last]
    if any(r['value'] is None or r['value_censor'] not in (None,'','=') for r in rows):
        return []
    if name == 'blood pressure':
        pairs = defaultdict(list)
        for row in rows:
            pairs[row['record_id'],row['event_time']].append(row)
        for pair in pairs.values():
            parts = {r['concept'] or r['loinc'] for r in pair}
            if (len(pair)!=2 or len(parts.intersection({'systolic_bp','8480-6','8461-6','8459-0','8460-8'}))!=1
                    or len(parts.intersection({'diastolic_bp','8462-4','8455-8','8453-3','8454-1'}))!=1
                    or any(str(r['unit']).lower() not in ('mmhg','mm[hg]') for r in pair)):
                return []
    return rows


def dated_gaps(question, patient):
    """Compile a date-gap question only when every clause concerns the same recorded measure."""
    text=' '.join(question.lower().split())
    threshold=re.search(r'\b(more than|over|at least) (\d{1,4}) (days?|weeks?)\b',text)
    if not threshold or not re.search(r'\b(?:gaps?|stretches?|consecutive)\b',text):
        return None
    terms={**{v:v for v in ('blood pressure','pulse','height','weight','temperature','hba1c')},**ALIASES}
    names={value for term,value in terms.items() if re.search(r'(?<!\w)'+re.escape(term)+r'(?!\w)',text)}
    if len(names)!=1:
        return None
    name=names.pop()
    rest=text
    for term, value in sorted(terms.items(),key=lambda item:-len(item[0])):
        if value==name:
            rest=re.sub(r'(?<!\w)'+re.escape(term)+r'(?!\w)',' ',rest)
    vocabulary=set("""looking look at the days day i my had a an recorded were are there any stretches stretch gaps gap
        of more than over at least weeks week between consecutive please give me start and end each how many
        different distinct unique had has reading readings measurement measurements dates date was is have
        first last on when in chart record recorded did show list all what count with without results result""".split())
    if set(re.findall(r'[a-z]+',rest))-vocabulary or re.findall(r'\d+',rest)!=[threshold[2]]:
        return None
    with closing(store.connect(cohort=[patient])) as db:
        if not REQUIRED <= {r[1] for r in db.execute('PRAGMA table_info(measurement)')}:
            return None
        clause=observation_filter(name)
        raw=db.execute(f"""SELECT event_date,record_id FROM measurement WHERE patient_id=:person AND ({clause})
                   AND result_current=1 AND excluded_reason IS NULL AND value IS NOT NULL AND event_date IS NOT NULL
                   ORDER BY event_date,record_id""",{'person':patient,'name':name}).fetchall()
    if not raw:
        return None
    days=sorted({r[0] for r in raw})
    minimum=int(threshold[2])*(7 if threshold[3].startswith('week') else 1)
    rows=[]
    try:
        for first,last in zip(days,days[1:]):
            gap=(date.fromisoformat(last)-date.fromisoformat(first)).days
            if gap>minimum or (threshold[1]=='at least' and gap==minimum):
                rows.append({'start_date':first,'end_date':last,'elapsed_days':gap})
    except (ValueError,TypeError):
        return None
    line=f'Your chart has {name} readings on {len(days)} distinct dates, from {days[0]} to {days[-1]}. '
    line+=('; '.join(f"{r['start_date']} to {r['end_date']} ({r['elapsed_days']} days)" for r in rows)+'.'
           if rows else 'No interval met the requested threshold.')
    trace={'selected':'measurement_date_intervals','outcome':'executed','measure':name,'days':len(days),'intervals':len(rows)}
    ask_context.remember('capability_dispatch',trace,cohort=[patient])
    return {'question':question,'route':'tiered_core','workflow':[],'results':[],
            'answer':{'status':'answered','answer_type':'table','headline':line,'table':rows,
                      'sources':list(dict.fromkeys(r[1] for r in raw)),'facts':trace,'limitations':[],
                      'grounding':['Distinct dates of current recorded numeric observations for this patient.']},
            'graph':{'interpretation':question,'coverage':'supported_observation','unmet_requirements':[],'nodes':[]},
            'planner_receipt':{'route':'tiered_core','final_tier':'measurement_date_intervals','steps':[],'tool_selection':trace,
                               'new_paid_api_calls':0,'known_api_estimate_usd':0},
            'tiered_core':{'final_tier':'measurement_date_intervals','escalations':[]}}


def answer(question, patient):
    requested = bind(question)
    if not requested:
        return dated_gaps(question,patient)
    cite = bool(LATEST_CITATION.search(question))
    with closing(store.connect(cohort=[patient])) as db:
        if not REQUIRED <= {r[1] for r in db.execute('PRAGMA table_info(measurement)')}:
            return None
        try:
            # Source names can themselves contain "and". Fall through when a requested
            # name or event cannot be established as a numeric observation.
            rows = []
            for name in requested:
                observations = latest(db, patient, name)
                if not observations:
                    return None
                rows.extend(dict(requested=name, **record) for record in observations)
            citations = original_latest_sources(db, patient, rows) if cite else []
        except (sqlite3.DatabaseError, store.RecipeError):
            return None
    if cite and not citations:
        missing = 'The latest measurement was located, but its exact original observation could not be verified.'
        return primary_findings.deliver(question,[patient],'latest_observations',{},None,missing,[],
                                        'Checked the current result against its original chart record.',unmet=[missing])
    lines = []
    for r in rows:
        when = r['event_time'] or r['event_date']
        unit = r['unit'] or '(unit unrecorded)'
        status = r['result_status'] or 'status unrecorded'
        lines.append(f"{r['name'] or r['concept']}: {r['value']} {unit}, {when} ({status}).")
    if len(requested)>1:
        dates = {r['event_date'] for r in rows}
        lines.append('The latest readings were on the same day.' if len(dates)==1 else 'The latest readings were on different dates.')
        if len(requested)==2 and 'days apart' in question.casefold():
            interval=(date.fromisoformat(max(dates))-date.fromisoformat(min(dates))).days
            lines.append(f'The recorded dates were {interval} calendar days apart.')
    trace={'selected':'latest_observations','outcome':'executed','binding':'patient and recorded measurements','measurements':requested}
    ask_context.remember('capability_dispatch',trace,cohort=[patient])
    result = {'question':question,'route':'tiered_core','workflow':[],'results':[],
            'answer':{'status':'answered','answer_type':'table','headline':' '.join(lines),'table':rows,
                      'sources':[r['record_id'] for r in rows],'facts':{},'limitations':[],'grounding':['latest current source observations']},
            'graph':{'interpretation':question,'coverage':'supported_observation','unmet_requirements':[],'nodes':[]},
            'planner_receipt':{'route':'tiered_core','final_tier':'latest_observations','steps':[],'tool_selection':trace,'new_paid_api_calls':0,'known_api_estimate_usd':0},
            'tiered_core':{'final_tier':'latest_observations','escalations':[]}}
    if cite:
        result['record_citations'] = {'sources':citations,
            'findings':[{'finding':line,'citations':[number]} for number,line in enumerate(lines[:len(rows)],1)]}
        result['answer']['headline'] = ' '.join(
            [f'{line} [{number}]' for number,line in enumerate(lines[:len(rows)],1)] + lines[len(rows):])
        answer_release.bind_computation(question,result,'latest_observations',[patient])
    return result


def original_latest_sources(db, patient, rows):
    """Confirm the latest projected numeric reading against its source value and unit."""
    sources = []
    sql = "SELECT stream,payload FROM record WHERE patient_id=? AND record_id=?"
    for number, row in enumerate(rows, 1):
        params = (patient, row['record_id'])
        source = db.execute(sql, params).fetchone()
        if not source or source[0] not in ('labs','vitals'):
            return []
        payload = json.loads(source[1])
        field, value, unit = 'value', payload.get('value'), payload.get('unit')
        source_id = payload.get('source_observation_id')
        if payload.get('resourceType') == 'Observation':
            quantity = payload.get('valueQuantity') or {}
            field, value, unit = 'valueQuantity.value', quantity.get('value'), quantity.get('unit') or quantity.get('code')
            if payload.get('id'):
                source_id = source_id or f"Observation/{payload['id']}"
        elif source[0] == 'vitals' and value is None:
            field = row['name']
            value, unit = payload.get(field), (payload.get('units') or {}).get(field)
            source_id = (payload.get('source_vital_observations') or {}).get(field, {}).get('id')
        if type(value) not in (int,float) or value != row['value'] or unit != row['unit']:
            return []
        sources.append({'number':number,'record_id':row['record_id'],'date':row['event_date'],
            'source_id':source_id or row['record_id'],'title':row['name'],'field':field,'excerpt':str(value)})
    return sources
