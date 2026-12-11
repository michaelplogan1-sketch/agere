"""Compose independently checked chart and claims operations on one bound subject."""
from contextlib import closing
from dataclasses import dataclass
from datetime import date
import json
import os
from pathlib import Path
import re
import sqlite3

from .. import phi_route
from ..clinical import ask_context, system_one
from . import models, primary_findings, store


ID = r'[a-z][a-z0-9_]*(?:-[a-z0-9_]+)+'
DAY = r'\d{4}-\d{2}-\d{2}'
PERSON = re.compile(rf'\b(?:patient|member)\s+({ID})\b', re.I)
CUTOFF = re.compile(rf'\b(?:available (?:by|through|as of)|by|as of)\s+({DAY})\b', re.I)
WINDOW = re.compile(rf'\b({DAY})\s+(?:through|to|and)\s+({DAY})\b', re.I)
EXTRAS = re.compile(r'\b(?:no|not|without|only|except|overlap\w*|excluding|exclude|why|predict\w*|next|average|group by)\b', re.I)
INDEPENDENCE = re.compile(r'\b(?:a header in the window is not a direct link to the referral|does not establish a direct link)\b', re.I)
ADJUDICATION = re.compile(r'\badjudication status\b', re.I)
COMMON = ('chart confirm reconcile including cut off cutoff documented reported list exact original source records '
          'record ids id found compare compares two across separately received signed net direct cite use using '
          'linked keep separate clinical establish evidence both claim line report')


@dataclass(frozen=True)
class Operation:
    name: str
    description: str
    streams: tuple
    columns: tuple
    sql: str
    anchor: bool = False


REFERRAL = Operation('referral_completion', 'Original referral and dated status evidence.',
    ('referrals', 'referral_status_updates'),
    ('Referral', 'Status update', 'Specialty', 'Completed visit date', 'Recorded status', 'Appointment date'),
    """SELECT a.record_id,u.record_id,
              coalesce(json_extract(a.payload,'$.specialty'),json_extract(a.payload,'$.requested_specialty')),
              json_extract(u.payload,'$.completed_encounter_date'),
              coalesce(json_extract(u.payload,'$.status'),json_extract(a.payload,'$.status')),
              json_extract(u.payload,'$.appointment_date')
       FROM record a LEFT JOIN record u ON u.patient_id=a.patient_id
         AND u.stream='referral_status_updates' AND u.available_date<=:cutoff
         AND (json_extract(u.payload,'$.referral_record_id')=a.record_id OR
              (json_extract(u.payload,'$.referral_record_id') IS NULL
               AND json_extract(u.payload,'$.referral_id')=json_extract(a.payload,'$.referral_id')
               AND (SELECT count(*) FROM record r WHERE r.patient_id=a.patient_id AND r.stream='referrals'
                    AND r.available_date<=:cutoff
                    AND json_extract(r.payload,'$.referral_id')=json_extract(a.payload,'$.referral_id'))=1))
       WHERE a.record_id=:anchor AND a.patient_id=:patient AND a.stream='referrals'
         AND a.available_date<=:cutoff
       ORDER BY u.available_date,u.event_date,u.record_id""", True)

LAB = Operation('corrected_observation', 'Original and corrected observations, each with its recorded value and unit.',
    ('labs',), ('Original observation', 'Corrected observation', 'Original value', 'Original unit',
                 'Corrected value', 'Corrected unit'),
    """SELECT o.record_id,c.record_id,json_extract(o.payload,'$.value'),json_extract(o.payload,'$.unit'),
              json_extract(c.payload,'$.value'),json_extract(c.payload,'$.unit')
       FROM source_records c JOIN source_records o ON o.record_id=json_extract(c.payload,'$.replaces_result_record_id')
       WHERE c.record_id=:anchor AND c.patient_id=:patient AND o.patient_id=c.patient_id
         AND c.stream='labs' AND o.stream='labs' AND o.record_id<>c.record_id
         AND json_extract(c.payload,'$.result_status')='corrected'
         AND lower(json_extract(o.payload,'$.name'))=lower(json_extract(c.payload,'$.name'))
         AND lower(json_extract(c.payload,'$.name'))='egfr'
         AND o.available_date<=c.available_date AND c.available_date<=:cutoff""", True)

HEADERS = Operation('claim_headers_in_window', 'Count received medical claim headers by service start and show recorded statuses.',
    ('payer_medical_claims',), ('Claim header', 'Service start', 'Recorded status'),
    """SELECT record_id,json_extract(payload,'$.service_from'),json_extract(payload,'$.claim_status')
       FROM source_records WHERE patient_id=:patient AND stream='payer_medical_claims'
         AND available_date<=:cutoff AND json_extract(payload,'$.service_from') BETWEEN :start AND :end
       ORDER BY 2,1""")

LINES = Operation('claim_lines_in_window', 'Count received medical claim lines for the supplied CPTs by service date.',
    ('payer_medical_claim_lines',), ('Claim line', 'Service date', 'CPT'),
    """SELECT record_id,json_extract(payload,'$.service_date'),json_extract(payload,'$.procedure_code')
       FROM record WHERE patient_id=:patient AND stream='payer_medical_claim_lines'
         AND available_date<=:cutoff AND json_extract(payload,'$.service_date') BETWEEN :start AND :end
         AND json_extract(payload,'$.procedure_code') IN (SELECT value FROM json_each(:codes))
       ORDER BY 2,1""")

ORDER = Operation('medication_order', 'Medication name on the exact order.',
    ('medication_orders',), ('Medication order', 'Medication'),
    """SELECT record_id,json_extract(payload,'$.medication_name') FROM record
       WHERE patient_id=:patient AND record_id=:anchor AND stream='medication_orders'
         AND available_date<=:cutoff""", True)

DISPENSE = Operation('dispensing_events', 'Recorded dispensing events for the exact order and fill.',
    ('pharmacy_dispenses',), ('Dispensing record', 'Event date', 'Dispensing status'),
    """SELECT record_id,event_date,json_extract(payload,'$.status') FROM record
       WHERE patient_id=:patient AND stream='pharmacy_dispenses' AND available_date<=:cutoff
         AND json_extract(payload,'$.medication_order_record_id')=:anchor
         AND json_extract(payload,'$.fill_id')=:fill ORDER BY event_date,record_id""")

TRANSACTIONS = Operation('pharmacy_transactions', 'Recorded payer transactions and signed payment deltas for the exact order and fill.',
    ('pharmacy_claim_transactions',), ('Transaction record', 'Event date', 'Transaction status', 'Signed payer-paid cents'),
    """SELECT record_id,event_date,json_extract(payload,'$.transaction_status'),
              json_extract(payload,'$.payer_paid_delta_cents') FROM record
       WHERE patient_id=:patient AND stream='pharmacy_claim_transactions' AND available_date<=:cutoff
         AND json_extract(payload,'$.medication_order_record_id')=:anchor
         AND json_extract(payload,'$.claim_id')=:fill ORDER BY event_date,record_id""")


@dataclass(frozen=True)
class ChartCapability:
    operations: tuple
    anchor: str
    required_language: str
    vocabulary: str


CHART_CAPABILITIES = (
    ChartCapability((REFERRAL,), rf'\breferral\s+(?:record\s+)?({ID})\b',
                    r'\bcompleted\b', 'referral specialty completed completion visit update'),
    ChartCapability((LAB,), rf'\b(?:correction|corrected (?:observation|result))\s+(?:at\s+)?(?:record\s+)?({ID})\b',
                    r'\begfr\b', 'egfr laboratory lab result correction corrected observation values value units unit'),
    ChartCapability((ORDER, DISPENSE, TRANSACTIONS), rf'\b(?:medication\s+)?order\s+(?:record\s+)?({ID})\b',
                    r'\b(?:payer|pharmacy)\b.*\btransactions?\b',
                    'medication order fill identifier dispensing dispensed pharmacy transaction transactions paid cents delta deltas sum reversals reversal events'),
)
CLAIMS_VOCABULARY = ('ehr service date dates headers header claim claims payer medical status statuses '
                     'window source sources link establishes available recorded count matching cpt cpts '
                     'procedure code codes lines billing')


def unique(pattern, question):
    items = set(re.findall(pattern, question, re.I))
    return next(iter(items)) if len(items) == 1 else None


def claim_scope(question):
    """Recognize a bound chart-plus-claims request even when a qualifier is unsupported."""
    patient = unique(PERSON.pattern, question)
    cutoff = unique(CUTOFF.pattern, question)
    window = unique(WINDOW.pattern, question)
    anchors = [record for capability in CHART_CAPABILITIES[:2]
               if (record := unique(capability.anchor, question))]
    if not (patient and cutoff and window and len(anchors) == 1
            and re.search(r'\b(?:claim headers?|claim lines?|medical claims?)\b', question, re.I)):
        return None
    return dict(patient=patient, anchor=anchors[0], cutoff=cutoff, start=window[0], end=window[1])


def unresolved_scope(question, bindings, reason):
    result = primary_findings.deliver(question, [bindings['patient']], 'source_composition', {}, None,
        'The requested patient and claims period were retained. The requested calculation could not be verified.',
        [], 'Patient, service dates and availability cutoff stay bound to the original request.', unmet=[reason])
    result['planner_receipt']['source_bindings'] = bindings
    return result


def plan(question, as_of):
    patient = unique(PERSON.pattern, question)
    cutoff = unique(CUTOFF.pattern, question)
    coverage_question = INDEPENDENCE.sub('', question)
    if not patient or not cutoff or EXTRAS.search(coverage_question):
        return None
    matches = [(capability, record) for capability in CHART_CAPABILITIES
               if re.search(capability.required_language, question, re.I | re.S)
               and (record := unique(capability.anchor, question))]
    if len(matches) != 1:
        return None
    capability, anchor = matches[0]
    operations = capability.operations
    bindings = dict(patient=patient, anchor=anchor, cutoff=cutoff)
    if operations[0] is ORDER:
        fill = unique(rf'\bfill\s+(?:identifier\s+|id\s+)?({ID})\b', question)
        if not fill or not re.search(r'\bdispens\w*\b', question, re.I):
            return None
        bindings['fill'] = fill
    headers = bool(re.search(r'\bclaim headers?\b', question, re.I))
    lines = bool(re.search(r'\bclaim lines?\b', question, re.I))
    if headers and lines or (not headers and not lines and operations[0] is not ORDER):
        return None
    if headers or lines:
        window = unique(WINDOW.pattern, question)
        if not window:
            return None
        bindings['start'], bindings['end'] = window
        operations = (*operations, HEADERS if headers else LINES)
    if lines:
        cpts = sorted(set(re.findall(r'\b\d{5}\b', question)))
        if not cpts or not re.search(r'\bcpts?\b', question, re.I):
            return None
        bindings['codes'] = json.dumps(cpts)
    calendar = re.findall(DAY, question)
    if set(calendar) != {bindings[x] for x in ('start', 'end', 'cutoff') if x in bindings}:
        return None
    if (any(date.fromisoformat(day).isoformat() != day for day in calendar)
            or cutoff > as_of or not bindings.get('start', cutoff) <= bindings.get('end', cutoff) <= cutoff):
        return None
    literals = [value for key, value in bindings.items() if key != 'codes']
    literals.extend(json.loads(bindings.get('codes', '[]')))
    for value in literals:
        coverage_question = coverage_question.replace(value, ' ')
    if re.search(r'\d', coverage_question):
        return None
    vocabulary = f'{COMMON} {CLAIMS_VOCABULARY} {capability.vocabulary}'
    return operations, bindings, not primary_findings.covers(coverage_question, vocabulary)


def confirm(question, operations, bindings, ledger):
    """Ask for fit of this concrete plan, never permission to widen its inputs."""
    fields = {'coverage': {'type': 'choice',
        'instructions': 'Does this bounded plan cover every requested result, source relationship, filter and scope? '
                        'Select uncovered if it misses any qualifier or the question is ambiguous.',
        'criteria': {'complete': 'The plan satisfies the entire request.',
                     'uncovered': 'At least one requested result, condition or scope is unsupported.',
                     'unknown': 'The wording or proposed operations leave coverage uncertain.'}}}
    field, accepted = 'coverage', 'complete'
    # When one term is the only unresolved part, ask that one judgment. The
    # ordered chart and claims operations were already bound without the model.
    known_form = ADJUDICATION.sub('claim status', question)
    if (HEADERS in operations and known_form != question
            and plan(known_form, bindings['cutoff']) == (operations, bindings, False)):
        field, accepted = 'claim_status_meaning', 'recorded_status'
        fields = {field: {'type': 'choice',
            'instructions': 'What claims status evidence does the user request when they ask for each header’s adjudication status?',
            'criteria': {'recorded_status': 'The adjudication disposition recorded on each received header, such as paid or denied.',
                         'adjudication_history': 'The adjudication events, changes in disposition, or separate details about processing.',
                         'unknown': 'The user’s intended status evidence cannot be determined.'}}}
    plan_text = json.dumps({'bindings': bindings, 'operations': [op.description for op in operations]})
    state = [{'id': 'proposed-plan', 'text': plan_text}]
    result = system_one.judge_fields(question, fields, state, as_of=bindings['cutoff'], ledger=ledger,
                                     threshold=models.s1_threshold('exact_fit'))
    decision = result['judgments'][field]
    steps = []
    for step in result['steps']:
        cost = step.get('cost_usd')
        cached = bool(step.get('cache_hit'))
        priced = cost is not None
        steps.append({'tier': 'system1', 'check': field, 'model': step['provider'],
                      'usd': cost or 0.0, 'priced': priced, 'cache_hit': cached,
                      'paid_calls': int(not cached and (bool(cost) or step['status'] in ('answered', 'partial'))),
                      'outcome': step['status'], 'request_hash': step.get('request_hash'),
                      'label': decision.get('label'), 'confidence': decision.get('probability'),
                      **({'error': step['error']} if step.get('error') else {})})
    return bool(decision.get('decided_by') and decision.get('label') == accepted), steps


def observation(db, operation, bindings):
    if any(not db.execute('SELECT 1 FROM record WHERE stream=? LIMIT 1', (stream,)).fetchone()
           for stream in operation.streams):
        return None, 'Source stream unavailable'
    try:
        sql = operation.sql
        if operation in (LAB, HEADERS):
            columns = 'record_id,patient_id,stream,event_date,available_date,payload'
            available = f'SELECT {columns} FROM record WHERE patient_id=:patient'
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='retired_source_record'").fetchone():
                available += f' UNION ALL SELECT {columns} FROM retired_source_record WHERE patient_id=:patient'
            sql = f'WITH source_records AS ({available}) ' + sql
        rows = primary_findings.read(db, sql, bindings)
    except (OverflowError, sqlite3.Error):
        return None, 'Complete source results could not be read within the request limits'
    if operation.anchor and not rows:
        return None, 'No available exact source binding'
    if operation is REFERRAL:
        completed = [row for row in rows if row[1] and row[4]=='completed'
                     and isinstance(row[3], str) and re.fullmatch(DAY, row[3]) and row[3]<=bindings['cutoff']]
        if completed:
            if len({row[3] for row in completed})>1:
                return completed, 'Multiple completed visit dates are documented'
            return completed, None
        if any(row[4]=='completed' for row in rows):
            return rows, 'A completion status is recorded, but its visit date could not be verified by the cutoff'
        return rows, None
    if any(any(value is None or value == '' for value in row) for row in rows):
        return rows, 'At least one requested source value is missing'
    if operation is TRANSACTIONS and any(type(row[-1]) is not int for row in rows):
        return rows, 'A recorded payment delta is not an integer number of cents'
    return rows, None


def summarize(operation, rows, problem):
    suffix = f' {problem}.' if problem else ''
    if rows is None:
        return operation.description + suffix
    if operation is REFERRAL and rows and not problem:
        _, _, specialty, completed, status, appointment = rows[-1]
        subject = f'The {specialty} referral' if specialty else 'The referral'
        if completed and status=='completed':
            return f'{subject} documents a completed visit on {completed}.'
        detail = f' The latest available status is {status.replace("_"," ")}' if isinstance(status, str) and status else ''
        if detail and appointment:
            detail += f', with an appointment recorded for {appointment}'
        return f'{subject} has no documented completed visit in the records available by the cutoff.' + (
            detail + '.' if detail else '')
    if operation is LAB and rows and not problem:
        return f'Original eGFR was {rows[0][2]} {rows[0][3]}. Corrected eGFR was {rows[0][4]} {rows[0][5]}.'
    if operation is ORDER and rows and not problem:
        return f'The order is for {rows[0][1]}.'
    if operation in (LINES, HEADERS):
        labels = ', '.join(dict.fromkeys(str(row[-1]) for row in rows if row[-1] is not None))
        level = 'claim lines' if operation is LINES else 'claim headers'
        qualifier = ' Matching CPTs: ' if operation is LINES else ' Recorded statuses: '
        return f'{len(rows)} received payer medical {level} in the requested window.' + (qualifier + labels + '.' if labels else '') + suffix
    if operation is DISPENSE:
        statuses = ', '.join(dict.fromkeys(str(row[-1]) for row in rows if row[-1] is not None))
        return (f'Dispensing events record {statuses}.' if statuses else 'No dispensing event was found for this fill.') + suffix
    if operation is TRANSACTIONS:
        if problem:
            return 'Payer transaction evidence is available.' + suffix
        if not rows:
            return 'No payer transaction was found for this fill. Net payer payment is unconfirmed.'
        statuses = ', '.join(dict.fromkeys(row[2] for row in rows))
        return f'Payer transaction statuses are {statuses}. Net payer-paid cents are {sum(row[-1] for row in rows)}.'
    return operation.description + suffix


def opted_in_candidate(question):
    """Allow the standalone launcher's explicit opt-in on its bound warehouse."""
    if os.environ.get('AGERE_SYNTHETIC_SOURCE_COMPOSITION') != 'on' or phi_route.phi_flagged():
        return False
    configured = Path(os.environ.get('AGERE_TIERED_DB') or store.DEFAULT_DB)
    if store.path().resolve() != configured.resolve():
        return False
    try:
        return plan(question, '9999-12-31') is not None
    except ValueError:
        return False


def answer(question, s1_ledger=None, steps=None, *, native_lab_only=False):
    """Execute admitted operations once and retain checked evidence independently."""
    if phi_route.phi_flagged() or not PERSON.search(question) or not re.search(r'\b(?:claims?|payer)\b', question, re.I):
        return None
    scoped = claim_scope(question)
    if native_lab_only and (not scoped or not re.search(r'\begfr\b', question, re.I)
                            or not unique(CHART_CAPABILITIES[1].anchor, question)):
        return None
    if store.mapping():
        return (unresolved_scope(question, scoped, 'The received record contract required for this join is unavailable.')
                if scoped and not native_lab_only else None)
    steps = steps if steps is not None else []
    try:
        with closing(store.connect()) as db:
            proposed = plan(question, store.as_of(db))
            if not proposed:
                if native_lab_only:
                    return None
                return unresolved_scope(question, scoped, 'A requested date, evidence grain or qualifier could not be bound.') if scoped else None
            operations, bindings, needs_judgment = proposed
            if native_lab_only and (operations[0] is not LAB or needs_judgment):
                return None
            issues = ask_context.bind_execution_scope(
                'cross_source_composition', **bindings, evidence_grains=[op.name for op in operations])
            if issues:
                return unresolved_scope(question, bindings, ' '.join(issues))
            anchor_rows, anchor_problem = observation(db, operations[0], bindings)
            if anchor_rows is None:
                return unresolved_scope(question, scoped, anchor_problem) if scoped else None
            if needs_judgment:
                approved, judgment = confirm(question, operations, bindings, s1_ledger)
                steps.extend(judgment)
                if not approved:
                    return unresolved_scope(question, scoped, 'An additional requirement could not be verified within the scoped plan.') if scoped else None
            evidence, findings, citations, uncovered, trace = [], [], [], [], []
            for index, op in enumerate(operations):
                records, problem = (anchor_rows, anchor_problem) if not index else observation(db, op, bindings)
                if problem:
                    uncovered.append(f'{op.description} {problem}.')
                if records is not None:
                    evidence.append(primary_findings.table(op.description, op.columns, records))
                    for row in records:
                        citations.extend(row[:2] if op in (REFERRAL, LAB) else row[:1])
                findings.append(summarize(op, records, problem))
                trace.append({'operation': op.name, 'component': 'native_sql', 'rows': len(records or ()),
                              'coverage': 'unresolved' if problem else 'checked', 'streams': list(op.streams)})
    except (ValueError, OverflowError, sqlite3.Error, store.RecipeError):
        return unresolved_scope(question, scoped, 'The available records could not be checked for this scope.') if scoped else None
    if operations[-1] in (HEADERS, LINES):
        findings.append('The claims window compares clinical and billing evidence. It does not establish a direct link.')
    result = primary_findings.deliver(question, None, 'source_composition', {}, None, ' '.join(findings), evidence,
        'Read-only operations use the same patient and availability cutoff, retaining exact original record identifiers.',
        unmet=uncovered)
    result['answer']['sources'] = list(dict.fromkeys(ref for ref in citations if ref))
    result['planner_receipt'].update(capabilities=trace, source_bindings=bindings)
    result['graph']['nodes'] = [{'id': row['operation'], **row} for row in trace]
    ask_context.remember('source_composition', {'operations': trace, 'bindings': bindings})
    return result
