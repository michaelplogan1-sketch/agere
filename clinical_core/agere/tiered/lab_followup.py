"""Received laboratory follow-up after claim-defined inpatient discharges."""
from contextlib import closing
from datetime import date, timedelta
import os
from pathlib import Path
import re

from . import read, store

RECIPE = 'aki_claim_creatinine_followup'
COUNT = re.compile(
    r'among patients with a (?P<year>20\d{2}) inpatient discharge claim listing '
    r'(?:acute kidney injury|aki) as the principal diagnosis, how many had an observed creatinine result '
    r'in the next (?P<days>\d{1,3}) days[?.]?', re.I)
FOLLOWUP = re.compile(
    r'for (?:those(?: same)?|the saved) patients, show their discharge claims without an observed creatinine result '
    r'in the next (?P<days>\d{1,3}) days, the received lab orders, any documented creatinine follow[- ]up plans '
    r'in signed notes, and coverage gaps[?.]?', re.I)
ANCHOR_SQL = """SELECT record_id,payer_claim_id,patient_id,discharge_date,principal_diagnosis
FROM payer_claim WHERE claim_type='institutional' AND substr(ltrim(type_of_bill,'0'),1,2)='11'
  AND counts_in_metrics=1 AND substr(principal_diagnosis,1,3)='N17'
  AND discharge_date BETWEEN :start AND :end AND last_available_date<=:as_of
ORDER BY patient_id,discharge_date,record_id"""
RESULT_SQL = """SELECT record_id,event_date,available_date,value,unit,result_status
FROM measurement WHERE patient_id=:patient AND concept='creatinine' AND event_date>:anchor
  AND event_date<=:end AND available_date<=:as_of AND result_current=1 AND value IS NOT NULL
  AND (result_status IS NULL OR result_status IN ('final','corrected'))
ORDER BY event_date,record_id"""
ORDERS_SQL = """SELECT record_id,event_date,available_date,json_extract(payload,'$.laboratory_order_id') AS order_id,
  json_extract(payload,'$.status') AS order_status,json_extract(payload,'$.panel') AS ordered_panel,
  json_extract(payload,'$.requested_tests_local') AS requested_tests
FROM record WHERE patient_id=:patient AND stream='laboratory_orders' AND event_date>:anchor
  AND event_date<=:end AND available_date<=:as_of
ORDER BY event_date,record_id"""


def _rows(cursor):
    names = [column[0] for column in cursor.description]
    return [dict(zip(names,row)) for row in cursor]


def _observe(db, claim, params):
    day = claim['discharge_date']
    end = (date.fromisoformat(day) + timedelta(days=params['days'])).isoformat()
    binding = {'patient':claim['patient_id'],'anchor':day,'end':end,'as_of':params['as_of']}
    cols, rows = store.run(RESULT_SQL,binding,db)
    return {**claim,'window_end':end,'window_seen_through_snapshot':end<=params['as_of'],
            'lab_results':[dict(zip(cols,row)) for row in rows]}


def _review(db, cases, params, stack):
    notes, steps, missing = {}, [], []
    for case in cases:
        # This adapter projects the recorded order fields. It does not expose
        # source payloads to the SQL planner or infer the contents of a panel.
        binding = {'patient':case['patient_id'],'anchor':case['discharge_date'],'end':case['window_end'],'as_of':params['as_of']}
        case['orders'] = _rows(db.execute(ORDERS_SQL,binding))
        case['notes'] = store.signed_note_window(db,case['patient_id'],case['discharge_date'],case['window_end'],params['as_of'])
        notes.update((row['record_id'],row) for row in case['notes'])
    texts = store.texts(notes,db)
    for rid, note in notes.items():
        note['text'] = (texts.get(rid) or {}).get('text','')
    reviewed = {}
    if notes and getattr(stack,'allow_live',False):
        ledger = getattr(getattr(stack,'ledger',None),'path',None) or os.environ.get('AGERE_TIERED_S1_LEDGER')
        reviewed, steps = read.scoped_note_findings(
            notes,'The signed note explicitly documents a plan to repeat creatinine after discharge. '
                  'A historic result or a generic request for labs does not specify a creatinine follow-up.',
            as_of=params['as_of'],ledger=ledger)
    for case in cases:
        for note in case['notes']:
            note.pop('text',None)
            note.update(reviewed.get(note['record_id']) or {'status':'review_pending'})
            if note['status']!='no_qualifying_statement':
                missing.append(f"{case['patient_id']}: signed note {note['record_id']} awaits interpretation or confirmation.")
    return steps,missing


def ask(stack, question, version, *, parent=None, context_id=None, selected_scope=None):
    from ..deliverables.answer_context import source_identity
    from .app import _not_answered

    if os.environ.get('AGERE_TIERED_LAB_FOLLOWUP')!='on' or store.mapping() or store.foreign():
        return None
    text = ' '.join(question.split())
    if parent is None:
        if not (match := COUNT.fullmatch(text)) or not int(match['days']):
            return None
        params = {'year':int(match['year']),'days':int(match['days'])}
    else:
        if not (match := FOLLOWUP.fullmatch(text)):
            return None
        prior = parent.get('planner_receipt') or {}
        if (prior.get('recipe') or {}).get('recipe_id')!=RECIPE or not (selection := prior.get('lab_selection')):
            return None
        params = selection['params']
        if int(match['days'])!=params['days']:
            return None
        people = set(parent['patient_ids'])
        anchors = [row for row in selection['cases'] if row['patient_id'] in people]
        if {row['patient_id'] for row in anchors}!=people:
            return None

    path = Path(stack.path)
    snapshot = source_identity(path)
    steps, missing = [], []
    with store.bind_stack(path),closing(store.connect()) as db:
        if parent is None:
            year, as_of = params['year'],store.as_of(db)
            end = f'{year}-12-31'
            if end > as_of:
                return _not_answered(question,'The requested discharge year extends past the warehouse snapshot.')
            params = {**params,'as_of':as_of}
            claims = _rows(db.execute(ANCHOR_SQL,{'start':f'{year}-01-01','end':end,'as_of':as_of}))
            anchors = [_observe(db,row,params) for row in claims]
        # Every unresolved claim remains separate from any other discharge of the same patient.
        cases = anchors if parent is None else [row for row in anchors if not row['lab_results']]
        if parent is not None:
            steps,missing = _review(db,cases,params,stack)
    if snapshot!=source_identity(path):
        raise ValueError('The warehouse changed during the laboratory follow-up.')
    missing.extend(f"{row['payer_claim_id']}: the snapshot ends inside the follow-up window."
                   for row in cases if not row['window_seen_through_snapshot'])
    people = sorted({case['patient_id'] for case in anchors})
    measured = {case['patient_id'] for case in anchors if case['lab_results']}
    found = {case['patient_id'] for case in cases}
    table = []
    for row in cases:
        line = {key:row[key] for key in ('patient_id','payer_claim_id','record_id','discharge_date','window_end')}
        line['claim_diagnosis'] = row['principal_diagnosis']
        line['observed_creatinine_records'] = ', '.join(x['record_id'] for x in row['lab_results']) or 'No qualifying result observed.'
        if parent is not None:
            line['received_lab_orders'] = ', '.join(x['record_id'] for x in row['orders']) or 'No order observed in the received feed.'
            line['signed_note_review'] = ', '.join(f"{x['record_id']} ({x['status'].replace('_',' ')})" for x in row['notes']) or 'No eligible received signed note.'
            line['documented_plan_draft'] = '\n'.join(n['quote'] for n in row['notes'] if n.get('quote'))
        table.append(line)
    if parent is None:
        headline = f'{len(measured)} of {len(people)} patients had an observed creatinine result after at least one of their {len(anchors)} qualifying inpatient discharge claims.'
    else:
        headline = f'{len(cases)} discharge claims across {len(found)} saved patients had no qualifying creatinine result observed in their {params["days"]}-day window.'
    answer = {'status':'partial' if missing else 'answered','verification':'unverified' if missing else 'checked',
              'answer_type':'count' if parent is None else 'table','unit':'patients','count':len(measured) if parent is None else len(found),
              'headline':headline,'table':table,'patient_ids':people if parent is None else sorted(found),'sources':[],
              'lab_followup':cases,'missing':missing,
              'limitations':['Index stays are identified by received inpatient claims with a principal acute kidney injury code.',
                             'Laboratory results, order observations, and signed notes use patient identity and dates. They do not establish an order-result or encounter link.',
                             'Laboratory results outside the contributing feeds may be missing. Current results are evaluated at the snapshot.']}
    calls=sum(step['paid_calls'] for step in steps)
    known=all(step['usd'] is not None or not step['paid_calls'] for step in steps)
    usd=sum(step['usd'] or 0.0 for step in steps)
    result={'question':question,'route':'tiered_core','answer':answer,'workflow':[],'results':[],
            'execution_snapshot':snapshot,'clinical_execution_authorized':False,'new_paid_api_calls':calls,
            'graph':{'interpretation':question,'coverage':'partial' if missing else 'supported_observation',
                     'unmet_requirements':missing,'nodes':[{'id':'followup','operation':RECIPE,'parameters':params}]},
            'planner_receipt':{'route':'tiered_core','version':version,'final_tier':'recipes',
                               'recipe':{'recipe_id':RECIPE,'version':'aki-claim-creatinine/1'},
                               'lab_selection':{'params':params,'cases':anchors} if parent is None else None,
                               'steps':steps,'new_paid_api_calls':calls,'known_api_estimate_usd':usd,
                               'api_cost_known':known,'frontier_called':any(s['stage']=='note_frontier' and s['paid_calls'] for s in steps)},
            'planning_economics':{'new_api_estimate_usd':usd if known else None,'known_api_estimate_usd':usd,
                                  'total_cost_known':known,'scope':'Tiered core model calls.'},
            'tiered_core':{'final_tier':'recipes','escalations':[]}}
    if parent is not None:
        answer['inherited_evidence_context']={'id':context_id,'source':parent['source']}
        result['cohort_transform']={'parent_context_id':context_id,'scope':selected_scope,'input_patient_ids':people,
                                    'operations':['Review only discharge claims without an observed creatinine result.']}
    return result
