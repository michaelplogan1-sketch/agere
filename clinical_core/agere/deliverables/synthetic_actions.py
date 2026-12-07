"""Local demo agents over saved cohorts, using the existing counterparty and work store.

Simulation receipts never alter source evidence or establish clinical eligibility.
One click advances one step; optimistic revisions make duplicate clicks harmless.
"""
from contextlib import closing
import json
from . import answer_context as A
from ..plans import catalog
from ..plans.counterparty import SimulatedCounterparty

STEPS = {
    'pharmd': ('chart_review', 'patient_outreach', 'consent', 'eligibility_check', 'enrollment', 'schedule_first_visit', 'first_visit'),
    'rpm': ('chart_review', 'patient_outreach', 'consent', 'eligibility_check', 'enrollment', 'device_shipment', 'device_activation'),
    'home_a1c': ('chart_review', 'patient_outreach', 'consent', 'a1c_clinician_approval',
                 'a1c_kit_delivery', 'a1c_result_receipt', 'a1c_pcp_handoff', 'a1c_pcp_disposition'),
    'hf_lab': ('chart_review', 'patient_outreach', 'consent', 'hf_lab_plan_review', 'hf_lab_result_receipt'),
    'hf_device': ('chart_review', 'patient_outreach', 'consent', 'hf_device_review_request', 'hf_device_disposition'),
    'custom': ('chart_review', 'patient_outreach', 'consent', 'schedule_first_visit', 'first_visit'),
}
SUCCESS = {'reviewed', 'reached', 'consented', 'eligible', 'enrolled', 'scheduled', 'attended', 'delivered',
           'activated', 'approved', 'result_received', 'acknowledged', 'disposition_recorded'}
SCENARIOS = ('happy_path', 'records_needed', 'patient_declines')


def advance(path, request):
    if 'pilot_action' in request:
        from .hf_lab_to_dose import advance as advance_hf_loop
        return advance_hf_loop(path, request)
    if set(request) != {'context_id', 'item_id', 'revision', 'scenario'} or request['scenario'] not in SCENARIOS:
        raise ValueError('Choose a saved work item, its revision and a supported demo scenario')
    c = A.load(path, request['context_id'], current=True)
    db = A._db(path, c)
    try:
        with db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT revision,payload FROM work_items WHERE id=?', (request['item_id'],)).fetchone()
            if not row:
                raise ValueError('Work item is absent from this answer context')
            if type(request['revision']) is not int or row[0] != request['revision']:
                raise ValueError('Work changed in another window. Reload before advancing.')
            item = json.loads(row[1])
            if item['program'] not in STEPS:
                raise ValueError('Evidence review has no care simulation; record source review progress instead')
            if item['patient_id'] not in c['patient_ids'] or item['state'] not in ('needs_review', 'in_review'):
                raise ValueError('Select active work within this saved cohort')
            _advance_step(path, c, db, item, request['scenario'], _base_program())
            A.load(path, c['id'], current=True)
    finally:
        db.close()
    return A.inspect(path, c['id'])


def _base_program():
    return next(p for p in catalog.load()['programs'] if p['id'] == 'pharmacy_gdmt_titration')


def _advance_step(path, c, db, item, scenario, base_program):
    sim = item.get('simulation') or {'scenario': scenario, 'receipts': [], 'status': 'running',
            'synthetic': True, 'model_calls': 0, 'api_cost_usd': 0,
            'basis': 'Scripted demonstration using simulated counterparties; not a prediction or clinical decision.'}
    if sim['scenario'] != scenario:
        raise ValueError('A started simulation keeps its scenario and history')
    if sim['status'] != 'running':
        return item
    steps = STEPS[item['program']]
    step = steps[len(sim['receipts'])]
    # Named scenarios are deliberately scripted, not claimed as observed success rates.
    program = dict(base_program)
    program['id'] = 'answer_demo_' + item['program']
    program['name'] = A.PROGRAMS[item['program']]['label'] + ' demo agent'
    program['counterparty'] = {'outreach': {'p_reach': 1}, 'p_decline': int(sim['scenario'] == 'patient_declines'),
        'chart_review': {'p_records_needed': int(sim['scenario'] == 'records_needed')},
        'p_eligibility_denied': 0, 'p_coverage_denied': 0, 'p_scheduling_failed': 0,
        'p_rescheduled': 0, 'p_no_show': 0, 'p_shipping_failed': 0, 'p_not_activated': 0}
    cp = SimulatedCounterparty(program, None, workspace=c['id'], patient_id=item['patient_id'],
                               as_of=c['source']['as_of'], scenario=sim['scenario'])
    rid = item['id'] + ':demo:' + str(len(sim['receipts']) + 1)
    attempt = {'request_id': rid, 'step': step, 'day': len(sim['receipts']),
               'attempt': 1, 'not_before': sim['receipts'][-1]['at'] if sim['receipts'] else None}
    if item['program'] == 'home_a1c' and step in ('a1c_pcp_handoff', 'a1c_pcp_disposition'):
        from ..clinical.safety_data import connect
        with closing(connect(path)) as source:
            clinician = source.execute(
                'SELECT pcp_clinician_id FROM patient WHERE patient_id=?', (item['patient_id'],)
            ).fetchone()
        attempt['to'] = clinician[0] if clinician else None
    receipt = cp.submit(attempt)
    if step == 'chart_review' and receipt['outcome'] == 'reviewed':
        receipt['reason'] = {'pharmd': 'Simulated pharmacist review of therapy evidence',
                             'rpm': 'Simulated monitoring-team review of monitoring evidence',
                             'home_a1c': 'Simulated care-team review of repeat testing and the latest A1c.',
                             'hf_lab': 'Simulated review of received laboratory evidence and open orders.',
                             'hf_device': 'Simulated review of device evidence and unresolved screening inputs.',
                             'custom': 'Simulated care-team review of the selected evidence'}[item['program']]
    receipt['clinical_eligibility_established'] = False
    receipt['external_dispatch_performed'] = False
    sim['receipts'].append(receipt)
    sim['status'] = ('complete' if len(sim['receipts']) == len(steps) else 'running') if receipt['outcome'] in SUCCESS else 'needs_attention'
    sim['next_step'] = steps[len(sim['receipts'])] if sim['status'] == 'running' else None
    sim['follow_up'] = ('Confirm the responsible clinician' if receipt['outcome'] == 'records_needed'
                       and (c.get('planner_receipt') or {}).get('route') == 'registered_hf_care_review' else
                       'Request missing source records' if receipt['outcome'] == 'records_needed' else
                        'Return to the care team; preserve the patient preference' if receipt['outcome'] == 'declined' else
                        'Confirm the responsible clinician before sending a handoff' if receipt['outcome'] == 'pcp_missing' else
                        'Review the simulated exception') if sim['status'] == 'needs_attention' else None
    item.update(simulation=sim, revision=item['revision'] + 1, updated_at=A.now())
    db.execute('INSERT INTO work_requests VALUES (?,?,?)', (rid, A.fingerprint([c['id'], item['id'], step]), json.dumps(receipt)))
    db.execute('UPDATE work_items SET revision=?,payload=? WHERE id=?', (item['revision'], json.dumps(item), item['id']))
    db.execute('INSERT INTO work_events VALUES (?,?,?)', (item['id'], item['revision'], json.dumps({'action': 'simulated_agent_step', 'item': item})))
    return item


def start_hf_agents(path, context, *, program, patient_ids):
    """Start registered synthetic tasks and stop before consent or any clinical decision."""
    if (program not in ('pharmd', 'hf_lab', 'hf_device')
            or (context.get('planner_receipt') or {}).get('route') != 'registered_hf_care_review'):
        raise ValueError('HF startup requires a registered review context and lane')
    scope = {row['patient_id']: row['recorded_pcp'] for row in context['answer']['table']}
    selected = set(patient_ids)
    if not selected <= scope.keys():
        raise ValueError('HF startup cannot act outside the saved review scope')
    counts = {'agents_started': 0, 'simulated_reached': 0, 'needs_attention': 0,
              'external_dispatch_performed': False}
    base_program = _base_program()
    with closing(A._db(path, context)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        for payload, in db.execute('SELECT payload FROM work_items ORDER BY id').fetchall():
            item = json.loads(payload)
            pid = item['patient_id']
            if item['program'] != program or pid not in selected or item['context_id'] != context['id']:
                continue
            if not item.get('simulation') and item['state'] in ('needs_review', 'in_review'):
                scenario = 'happy_path' if scope[pid] else 'records_needed'
                _advance_step(path, context, db, item, scenario, base_program)
                if item['simulation']['next_step'] == 'patient_outreach':
                    _advance_step(path, context, db, item, scenario, base_program)
            sim = item.get('simulation') or {}
            receipts = sim.get('receipts') or []
            counts['agents_started'] += bool(receipts)
            counts['simulated_reached'] += any(r['step'] == 'patient_outreach' and r['outcome'] == 'reached'
                                               for r in receipts)
            counts['needs_attention'] += sim.get('status') == 'needs_attention'
        fresh = A.load(path, context['id'], current=True)
        if A.source_disposition_identity(fresh) != A.source_disposition_identity(context):
            raise ValueError('Source-reading status changed during simulated HF startup. Reload before retrying.')
    return counts
