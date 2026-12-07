"""A bounded schema for analytical questions. SQL and document readers still enforce the full warehouse policy."""
import json
import os
import re

from . import catalogue, knowledge, store

# Source families, independent of question wording, site vocabulary, payer names or evaluation data.
FAMILIES = (
    (r'claim|spend|paid|budget|cost|dollar|network|denial|denied|payment', ('payer_claim', 'member_month')),
    (r'attribut|member.month|enroll|roster|coverage|pcp|primary.care.practice', ('patient','member_month')),
    (r'diagnos|condition|diabet|failure|disease|asthma|hypertension|copd', ('condition','concept_patient')),
    (r'lab|result|measur|a1c|creatinine|potassium|hemoglobin', ('measurement',)),
    (r'admi(?:t|ss)|inpatient|discharg|hospital|utilization|stay|emergency', ('utilization_event','stay_episode','stay','encounter')),
    (r'note|document|letter|narrative|dictat', ('clinical_note','document')),
    (r'medication|pharmac|prescri|dispens|refill', ('medication','pharmacy_claim')),
)
VOCAB = {'concept','name','label','kind','icd10_category','payer_id','network_status','final_status','version_status',
         'attribution_practice_id','note_type','note_status','source','document_type','unit','result_status'}
INSTRUCTIONS = """Write a single JSON object. If the evidence suffices, give {"plan":{"sql":"one read-only SQLite SELECT or WITH",
"params":{},"grain":[],"answer":{"shape":"number","column":"descriptive_alias"}}}. Use SQL literals or bind named parameters
as {"type":"text|int|year","value":"..."}. For a single requested quantity, return exactly one numeric column and one row in the requested units.
If a person asks for a value and date, return both columns and use shape table. PCP practice is patient.pcp_practice_id, while member-month attribution is a separate effective-dated relationship. A payer medical claim may be professional or institutional.
For reusable plans supply question_template with each named parameter appearing once in braces in place of its value in the original wording.
Use the exact cohort, status, dates, denominator and aggregation; distinguish people, stays, claims and member-months. Use service dates for
claims and convert cents to dollars after aggregation. Use current results and claim versions when specified.
A document-content question requires a plan selecting record_id, patient_id by metadata only, with
"read":{"mode":"count|list|extract","statement":"the precise affirmative criterion, including subject, time and exclusions"}.
For mode extract, read.value must name the specific value to extract, including whose value it is; use shape table. Code passes every selected note body to the readers. Never filter note meaning with SQL. For counts name patients_stating
or documents_stating in answer.column according to the user's unit. To answer which group had the most matching patients or documents, select the group column with each record, use read.group={"column":"selected_group_column","unit":"patients|documents","rank":"highest"} and answer shape table. Code counts after reading and returns tied leaders. For a breakdown use rank all. Use the displayed source vocabulary; for a diagnosis subtype use its recorded code or label when the general concept is broader. Examples of source values below are incomplete.
For counts of distinct people who had an inpatient event, use COUNT(DISTINCT alias.patient_id) in the final SELECT.
When stay_episode is empty and utilization_event holds inpatient encounters, determine event presence from dated inpatient events.
To count or rank known inpatient discharges by facility, use one row per stay in stay (type='inpatient',
discharge_known=1), by discharge_date and organization_id. Visit groups are a different unit; inpatient_transition
is for questions asking for visit-group returns. Include ties at a ranking cutoff when the question gives no tie-breaker.
For other stay length or readmission questions use the governed episodes. For a latest laboratory threshold, rank current final results
inside the requested window for each patient before filtering the value. Avoid speculative probes when these populated sources suffice.
Empty derived tables cannot establish absence when primary source records exist. If a material fact is uncertain, you may issue {"probe":"query","sql":"SELECT ...","params":{}} to inspect it. If key
evidence is missing, say {"cannot_answer":"specific missing evidence"}; for genuine ambiguity give two labeled readings.
Do not estimate causal impact from observed events alone or signed contract payouts from ordinary claims.
Code executes the proposed plan and checks the result. Do not repeat a valid plan. Use only the supplied schema, or ask for a probe."""
def inpatient_return_count(question):
    """Identify a source family; the actual cohort and requested fields are bound separately."""
    return (bool(re.search(r'\b(?:inpatient|hospital)\b', question, re.I))
            and bool(re.search(r'\b(?:return(?:s|ed)?|readmi(?:t(?:ted)?|ssions?))\b', question, re.I))
            and bool(re.search(r'\bdischarg(?:e[ds]?|ing)\b', question, re.I))
            and bool(re.search(r'\b(?:how many|how often|count|number|denominator|proportion|percent(?:age)?|rate)\b', question, re.I)))


def focused_tables(question):
    """Choose a source catalog, never a cohort, measure, filter, or answer."""
    if os.environ.get('AGERE_TIERED_SOURCE_ROUTING') != 'on':
        return ()
    q = question.lower()
    if re.search(r'\b(?:quote|verbatim|transcribe|summari[sz]e (?:the |all )?notes)\b', q):
        return ()
    if re.search(r'avoidab|preventab',q) and re.search(r'committee|adjudicat',q) and re.search(r'return|readmi',q):
        return ('inpatient_transition','visit_group','clinical_note','document')
    if 'adt' in q and 'appointment' in q:
        return ('adt_visit','appointment')
    if re.search(r'\bvisit groups?\b', q) and re.search(r'inpatient|discharge', q):
        tables = ['inpatient_transition', 'visit_group']
        if re.search(r'appointment|follow.up visit', q):
            tables.append('appointment')
        if re.search(r'\bnotes?\b|document', q):
            tables.extend(('note_fact', 'clinical_note', 'document'))
        for pattern, source in (
                (r'lab(?:orator\w*)?|creatinine|potassium|measurement|cholesterol', 'measurement'),
                (r'claim|dollars?|plan paid', 'payer_claim'),
                (r'age\b|birth date', 'patient'),
                (r'\bfills?\b|supply end', 'fill'), (r'\bdeath\b', 'death'),
                (r'current patient roster|\bpcp\b', 'patient'),
                (r'treatment encounter|home.health', 'encounter')):
            if re.search(pattern, q):
                tables.append(source)
        if re.search(r'\border(?:ed|s)?\b', q):
            tables.extend(('document', 'scanned_document'))
        return tuple(dict.fromkeys(tables))
    if re.search(r'\b(?:gdmt|therapy|medication)\b', q) and 'barrier' in q and re.search(r'\b(?:pillar|drug class)\b', q):
        return ('therapy_barrier', 'document')
    if (re.search(r'member.month|event.month attribution|(?:service|claim|collection|fill|appointment|attributed|mssp) month|\bwh-payer-[\w-]+\b', q)
            and re.search(r'\b(?:attribut\w*|enroll\w*|payer|aco)\b', q)):
        # Original prose still goes to the documentary reader. A named patient
        # population alone cannot decide what the notes actually say.
        if re.search(r'\b(?:notes?|narratives?|letters?|reports?)\b.{0,40}\b(?:why|mention|describ|state|explain|say|suggest)', q):
            return ()
        tables = ['member_month']
        if re.search(r'\b(?:notes?|narratives?|documents?)\b',q):
            tables.extend(('clinical_note','document','note_fact'))
        for pattern, table in (
                (r'appointment|no.show', 'appointment'), (r'transport|social screen|food.need', 'social_need'),
                (r'wellness|\bawv\b', 'wellness_visit'), (r'pharmacy fill|paid payer pharmacy|patient.pay', 'pharmacy_claim_event'),
                (r'\binpatient discharge|inpatient visit', 'visit_group'),
                (r'paid|dollars?|deni(?:ed|al)|claim service', 'payer_claim'),
                (r'lab|a1c|result|creatinine|potassium|systolic|diastolic|measurement', 'measurement'), (r'return(?:ed)?[- ]to[- ]stock', 'returned_fill'),
                (r'prescri|expected fill', 'prescription'),
                (r'immuni[sz]|vaccin', 'immunization'), (r'(?:practice|primary[- ]care) (?:visit|encounter)', 'visit'),
                (r'clinician roster|rendering npi', 'clinician'),
                (r'vendor.{0,35}flag|vendor.{0,25}food', 'sdoh_vendor'),
                (r'supply interval|covered days?|statin fill', 'fill'),
                (r'diagnos(?:is|es) sources?|any.{0,15}diagnosis source', 'diagnosis_any')):
            if re.search(pattern, q):
                tables.append(table)
        if len(tables) > 1 or re.search(r'\battribut\w* practice\b|\bpractice assignment\b', q):
            return tuple(tables)
    if re.search(r'return(?:ed)?[- ]to[- ]stock', q):
        return ('returned_fill',)
    if re.search(r'\badt\b|admission and discharge notifications', q):
        return ('adt_visit',)
    if inpatient_return_count(question):
        return ('inpatient_transition', 'visit_group')
    return ()


def member_month_formats(db):
    """Describe every non-null storage format on this connection's membership source."""
    return sorted(row[0] for row in db.execute("""
        SELECT DISTINCT CASE
            WHEN month GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]' THEN 'YYYY-MM'
            WHEN month GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]' THEN 'YYYY-MM-DD'
            ELSE 'other' END FROM member_month WHERE month IS NOT NULL
    """))


def payer_event_context(question, tables, db):
    """Read the stored period format and event vocabulary before paying a planner to discover them."""
    events = set(tables).intersection(('measurement', 'visit'))
    if 'member_month' not in tables or not events:
        return ''
    available = {name: {r[1] for r in db.execute(f'PRAGMA table_info("{name}")')}
                 for name in ('member_month', *sorted(events))}
    if not {'patient_id', 'month', 'payer_id'} <= available['member_month']:
        return ''
    metadata = {}
    # A small number of shapes completely describes our two ISO source formats.
    # Do not generalize a sample if this adapter contains any other representation.
    formats = member_month_formats(db)
    if formats and 'other' not in formats:
        metadata['member_month.month formats'] = formats
        metadata['event attribution'] = (
            'For an event required to fall in an attributed month, match patient_id, the requested payer_id, '
            'and substr(member_month.month,1,7)=substr(event.event_date,1,7). '
            'Filter calendar ranges in the same YYYY-MM units. Apply attribution only to events the question restricts. '
            'A later follow-up may have a different window or payer requirement.')
    if 'visit' in events:
        for field in ('type_concept', 'status', 'in_person'):
            if field not in available['visit']:
                continue
            rows = db.execute(f'SELECT DISTINCT "{field}" FROM visit WHERE "{field}" IS NOT NULL LIMIT 17').fetchall()
            if 0 < len(rows) <= 16:
                metadata['visit.' + field] = sorted((row[0] for row in rows), key=str)
    if 'measurement' in events and {'concept', 'unit_canonical', 'result_status', 'result_current'} <= available['measurement']:
        words = re.findall(r'[a-z0-9]+', question.lower())[:180]
        terms = sorted({'_'.join(words[i:i+width]) for width in (1, 2, 3) for i in range(len(words)-width+1)})
        if terms:
            binds = ','.join('?' for _ in terms)
            rows = db.execute(f'''SELECT DISTINCT concept, unit_canonical, result_status, result_current
                                  FROM measurement WHERE concept IN ({binds})
                                  ORDER BY 1,2,3,4 LIMIT 25''', terms).fetchall()
            if 0 < len(rows) <= 24:
                metadata['measurement (concept, canonical unit, status, current flag)'] = [list(row) for row in rows]
    if not metadata:
        return ''
    return ('Observed schema values on this warehouse. Use these to write the requested aggregate directly. '
            'These describe stored values. Compute every patient count from source rows.\n' + json.dumps(metadata))


def order_fulfillment(question, db):
    """Describe only order-to-dispensing relationships actually stored here."""
    if not re.search(r'\b(?:orders?|ordered|prescri\w*)\b',question,re.I) or not re.search(r'\b(?:fills?|filled|dispens\w*)\b',question,re.I):
        return ''
    columns = {row[1] for row in db.execute("PRAGMA table_info(prescription)")}
    if not {'record_id','patient_id','ordered_date','first_fill_date','fill_status'} <= columns:
        return ''
    return ('To measure whether a prescription was filled, prescription.record_id identifies each order and '
            'prescription.first_fill_date is its first linked dispensing. Select qualifying orders on ordered_date '
            'before classifying fills relative to the requested index or discharge date. Preserve both no matching '
            'order and a matching order without a linked fill. Counting any fill of the class for the same person '
            'answers a different question. Independent fill history remains appropriate when the user asks about '
            'all dispensing or supply on hand.')

def source_guide(tables):
    hints = {
        'scanned_document': 'Document metadata includes title, type, dates, readable and unreadable_reason. A scan can exist even when it has no readable text. Check its exact identity before interpreting another record.',
        'measurement': 'Match each named analyte and its units, collection date and current result status. A missing companion result is an observable documentation gap. Do not infer a normal value.',
        'inpatient_transition': 'Each row is an inpatient visit group with a known discharge. next_inpatient_date is the first later all-cause inpatient start for the same person, without a year or horizon cutoff. Apply the requested return window to that date. Principal diagnoses use ICD prefixes. Keep index rows with no return in the denominator.',
        'therapy_barrier': 'These are already extracted, record-linked medication barriers. event_date is first evidence. Personal current affirmations use assertion, experiencer, negated, historical, hypothetical. Count distinct people after selecting the requested pillar. rasi, beta_blocker, mra and sglt2i are pillar values. cost_access is the cost/access barrier. Documentary aggregates can use this extraction; an explicit request for original narrative needs the linked document.',
        'wellness_visit': 'A completed annual wellness visit has awv=1 and status=completed. Use event_date for month-level attribution.',
        'member_month': 'Match patient and qualifying event month to member_month.month for effective attribution. Distinguish the attribution payer from a claim payer. January–June and July–December are separate periods; people can qualify in both. For current medical payments counts_in_metrics=1 excludes superseded and duplicate versions. Measure money in the requested units.',
        'note_fact': 'Current non-negated ejection_fraction facts retain numeric value, date and source record. A request for a clinical note on a specific date uses clinical_note.event_date, not signed_date.',
        'returned_fill': 'These are actual returns to stock. event_date, drug_name and reason are documented fields.',
        'adt_visit': 'These are admission/discharge notifications reconciled per visit. A completed inpatient stay and a documented destination are separate criteria. Use the exact recorded class and destination.'}
    return '\n'.join(hints[t] for t in tables if t in hints)


def families(question):
    focused = focused_tables(question)
    if focused:
        return focused
    if not re.search(r'\b(?:how|what|which|when|who|whose|where|did|does|were|was|count|total|percent|number|list|show|find|give|quote)\b',question,re.I):
        return ()
    return tuple(dict.fromkeys(t for pattern,names in FAMILIES if re.search(pattern,question,re.I) for t in names))

def schema_preview(question,db,tables=None):
    tables=tables or families(question)
    if not tables or store.foreign():
        return None
    lines=[]
    for table in tables:
        cols=[row[1] for row in db.execute(f'PRAGMA table_info("{table}")')]
        if not cols:
            continue
        focused_vocab = {'patient_class','final_patient_class','discharge_disposition','gdmt_pillar','barrier_type',
                         'assertion','experiencer','need','outcome','fill_status','fact_type','temporality'}
        fields=[c for c in cols if c in VOCAB or (focused_tables(question) and c in focused_vocab)]
        chosen=', '.join('"'+c+'"' for c in fields) or '1'
        rows=db.execute(f'SELECT {chosen} FROM "{table}" LIMIT 32').fetchall()
        vocab={c:sorted({str(row[i])[:90] for row in rows if row[i] is not None})[:8] for i,c in enumerate(fields)}
        lines.append(table+'('+', '.join(cols)+') '+('sample '+json.dumps({k:v for k,v in vocab.items() if v}) if rows else 'no rows in scope'))
    if not lines:
        return None
    return '\n'.join(lines)


# Small personal charts can deliver the same evidence as a sequence of model tool calls
# with a single local read. Free text stays behind the document reader.
CHART_FIELDS = {
    'measurement': 'record_id event_date concept value unit result_current result_status',
    'condition': 'record_id diagnosis_date concept label icd10 icd10_category',
    'payer_claim': 'record_id service_from service_to payer_id claim_type paid_cents allowed_cents final_status version_status counts_in_metrics admission_date discharge_date discharge_status',
    'member_month': 'month payer_id attribution_practice_id',
    'utilization_event': 'record_id kind event_date end_date discharge_known organization_id',
    'stay': 'admit_date discharge_date discharge_known type stay_source',
    'adt_visit': 'record_id patient_class final_patient_class admit_date discharge_date discharge_known discharge_disposition',
    'encounter': 'record_id type event_date end_date disposition',
    'visit_group': 'visit_group_id has_inpatient start_date end_date discharge_known disposition',
    'returned_fill': 'record_id event_date drug_name reason',
    'fill': 'fill_id record_id fill_date drug_class drug_name days_supply',
    'prescription': 'record_id ordered_date drug_name fill_expected fills_received fill_status',
    'document': 'record_id event_date source document_type',
}


def small_chart_tables(question, db, patient):
    """Complete bounded projections for the named patient. A large chart uses ordinary tools."""
    sources = set(families(question))
    if not sources:
        return []
    if 'utilization_event' in sources:
        sources.update(('adt_visit', 'visit_group', 'document'))
        if re.search(r'destination|disposition|where|go home|nursing facility|rehab', question, re.I):
            sources.add('payer_claim')
    if 'medication' in sources:
        sources.update(('fill', 'prescription'))
    tables = []
    chars = 0
    for table, fields in CHART_FIELDS.items():
        if table not in sources:
            continue
        schema = {r[1] for r in db.execute(f'PRAGMA table_info("{table}")')}
        columns = [c for c in fields.split() if c in schema]
        if not columns or 'patient_id' not in schema:
            continue
        sql = 'SELECT ' + ', '.join(columns) + f' FROM "{table}" WHERE patient_id=:chart_patient LIMIT 13'
        params = {'chart_patient': patient}
        try:
            names, rows = store.run(sql, params, db)
        except store.RecipeError:
            continue
        size = len(json.dumps([names, rows], ensure_ascii=False))
        if len(rows) > 12 or chars + size > 3500:
            continue
        chars += size
        tables.append({'sql': sql, 'params': params, 'columns': names, 'rows': rows, 'source': table})
    return tables


def context(question,db):
    schema = schema_preview(question,db)
    if not schema:
        return None
    return '\n'.join([INSTRUCTIONS,'Warehouse as of '+str(store.as_of(db)),schema,
                      (catalogue.block(question) or '') if catalogue.enabled() else '',knowledge.block(question) or ''])

