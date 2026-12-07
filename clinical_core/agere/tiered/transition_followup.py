"""Follow surgical returns and missed post-acute appointments on received evidence."""
from contextlib import closing
from datetime import date, timedelta
import json
import os
from pathlib import Path
import re

from . import read, store

SURGERY = 'joint_replacement_return'
ACCESS = 'post_acute_appointment_access'
COUNT = {
    SURGERY: re.compile(r'how many (?P<year>20\d{2}) elective joint replacement inpatient discharge claims '
                        r'had an observed ed or inpatient return within (?P<days>\d{1,3}) days[?.]?', re.I),
    ACCESS: re.compile(r'how many patients missed a post-acute follow-up appointment scheduled in (?P<year>20\d{2}) '
                       r'and explicitly linked to an inpatient discharge[?.]?', re.I),
}
FOLLOWUP = {
    SURGERY: re.compile(r'for those same patients, show the joint replacement claims with a return, first return sources, '
                         r'rehabilitation visits and signed notes about follow-up gaps[?.]?', re.I),
    ACCESS: re.compile(r'for those same patients, show the missed appointments, any recorded rescheduling or completed encounters, '
                        r'and transport or scheduling barriers in signed notes[?.]?', re.I),
}
SURGERY_SQL = """SELECT p.record_id,p.payer_claim_id AS case_id,p.patient_id,p.discharge_date AS anchor,p.drg
FROM payer_claim p JOIN record r ON p.record_id=r.record_id AND p.patient_id=r.patient_id
WHERE p.claim_type='institutional' AND substr(ltrim(p.type_of_bill,'0'),1,2)='11'
  AND p.drg IN ('469','470') AND p.counts_in_metrics=1
  AND p.discharge_date BETWEEN :start AND :end AND p.last_available_date<=:as_of
  AND CAST(json_extract(r.payload,'$.admission_type') AS TEXT)='3'
ORDER BY p.patient_id,p.discharge_date,p.record_id"""
RETURN_SQL = """SELECT record_id,kind,event_date,sources,source_records
FROM utilization_event WHERE patient_id=:patient AND kind IN ('ed_visit','inpatient')
  AND date(event_date)>:anchor AND date(event_date)<=:end
ORDER BY event_date,kind,record_id"""
REHAB_SQL = """SELECT v.encounter_id,v.event_date,v.organization_id FROM visit v
JOIN organization o ON o.organization_id=v.organization_id
WHERE v.patient_id=:patient AND v.event_date>:anchor AND v.event_date<=:end AND v.available_date<=:as_of
  AND v.status='completed' AND o.organization_type='independent_outpatient_rehabilitation'
ORDER BY v.event_date,v.encounter_id"""
ACCESS_SQL = """SELECT a.appointment_id AS case_id,a.patient_id,a.scheduled_date AS anchor,a.organization_id,a.ever_rescheduled
FROM appointment a WHERE a.purpose='post_acute_followup' AND a.final_status='no_show'
  AND a.scheduled_date BETWEEN :start AND :end
ORDER BY a.patient_id,a.scheduled_date,a.appointment_id"""
APPOINTMENT_VERSION_SQL = """SELECT record_id,json_extract(payload,'$.referring_encounter_id') AS discharge_id,
    json_extract(payload,'$.completed_encounter_id') AS completion_id,
    json_extract(payload,'$.previous_scheduled_date') AS previous_scheduled_date
FROM record WHERE stream='appointments' AND patient_id=:patient AND available_date<=:as_of
  AND json_extract(payload,'$.appointment_id')=:case
ORDER BY record_id"""


def _rows(db, sql, params):
    cursor = db.execute(sql, params)
    columns = [col[0] for col in cursor.description]
    return [dict(zip(columns,row)) for row in cursor]


def _window(case, params):
    day = (date.fromisoformat(case['anchor'])+timedelta(days=params['days'])).isoformat()
    return {'patient':case['patient_id'],'anchor':case['anchor'],'end':min(day,params['as_of']),
            'as_of':params['as_of']}


def _select(db, recipe, params):
    scope = {'start':f"{params['year']}-01-01",'end':f"{params['year']}-12-31",'as_of':params['as_of']}
    if recipe == SURGERY:
        cases = _rows(db,SURGERY_SQL,scope)
        for case in cases:
            events = _rows(db,RETURN_SQL,_window(case,params))
            case['first_return_events'] = [row for row in events if row['event_date'][:10]==events[0]['event_date'][:10]]
        return cases
    cases = []
    for case in _rows(db,ACCESS_SQL,scope):
        bind = {'patient':case['patient_id'],'case':case['case_id'],'as_of':params['as_of']}
        versions = _rows(db,APPOINTMENT_VERSION_SQL,bind)
        discharge_ids = {v['discharge_id'] for v in versions if v['discharge_id']}
        if len(discharge_ids)!=1:
            continue
        discharge, = discharge_ids
        linked = _rows(db,"""SELECT encounter_id,date(end_date) AS discharge_date FROM visit
            WHERE encounter_id=:visit AND patient_id=:patient AND setting='inpatient' AND status='completed'
              AND date(end_date)<:scheduled AND available_date<=:as_of""",
            {**bind,'visit':discharge,'scheduled':case['anchor']})
        if len(linked)==1:
            cases.append({**case,'discharge_id':discharge,'discharge_date':linked[0]['discharge_date'],
                          'appointment_versions':versions})
    return cases


def _details(db, cases, recipe, params, stack):
    notes = {}
    for case in cases:
        bound = _window(case,params)
        if recipe == SURGERY:
            case['rehabilitation_visits'] = _rows(db,REHAB_SQL,bound)
        else:
            candidates = {v['completion_id'] for v in case['appointment_versions'] if v['completion_id']}
            case['completed_encounters'] = _rows(db,"""SELECT encounter_id,event_date,organization_id
                FROM visit WHERE patient_id=:patient AND available_date<=:as_of AND status='completed'
                  AND encounter_id IN (SELECT value FROM json_each(:ids)) ORDER BY event_date,encounter_id""",
                {**bound,'ids':json.dumps(sorted(candidates))})
        case['notes'] = store.signed_note_window(db,case['patient_id'],case['anchor'],bound['end'],params['as_of'])
        notes.update((n['record_id'],n) for n in case['notes'])
    readable = store.texts(notes,db)
    for rid,note in notes.items():
        note['text'] = (readable.get(rid) or {}).get('text','')
    results, steps = {}, []
    if notes and getattr(stack,'allow_live',False):
        ledger = getattr(getattr(stack,'ledger',None),'path',None) or os.environ.get('AGERE_TIERED_S1_LEDGER')
        criterion = ('This note explicitly documents a follow-up or rehabilitation gap after the joint replacement.' if recipe == SURGERY else
                     'This note explicitly documents a transport or scheduling barrier to the post-acute follow-up.')
        results, steps = read.scoped_note_findings(notes,criterion,as_of=params['as_of'],ledger=ledger)
    missing = []
    for case in cases:
        for note in case['notes']:
            note.pop('text',None)
            note.update(results.get(note['record_id']) or {'status':'review_pending'})
            if note['status']!='no_qualifying_statement':
                missing.append(f"{case['case_id']}: signed note {note['record_id']} awaits interpretation or confirmation.")
    return steps, missing


def ask(stack, question, version, *, parent=None, context_id=None, selected_scope=None):
    from ..deliverables.answer_context import source_identity
    from .app import _not_answered

    if os.environ.get('AGERE_TIERED_TRANSITION_FOLLOWUP')!='on' or store.mapping() or store.foreign():
        return None
    text = ' '.join(question.split())
    if parent is None:
        selected = next(((key,m) for key,pattern in COUNT.items() if (m := pattern.fullmatch(text))),None)
        if selected is None:
            return None
        recipe, match = selected
        params = {'year':int(match['year']),'days':int(match.groupdict().get('days',30))}
        if not params['days']:
            return None
    else:
        receipt = parent.get('planner_receipt') or {}
        recipe = (receipt.get('recipe') or {}).get('recipe_id')
        selection = receipt.get('transition_selection')
        if recipe not in FOLLOWUP or not selection or not FOLLOWUP[recipe].fullmatch(text):
            return None
        params = selection['params']
        allowed = set(parent['patient_ids'])
        anchors = [row for row in selection['cases'] if row['patient_id'] in allowed]
        if {row['patient_id'] for row in anchors}!=allowed:
            return None
    path = Path(stack.path)
    snapshot = source_identity(path)
    steps, missing = [], []
    with store.bind_stack(path),closing(store.connect()) as db:
        if parent is None:
            params = {**params,'as_of':store.as_of(db)}
            if f"{params['year']}-12-31">params['as_of']:
                return _not_answered(question,'The requested calendar year extends beyond the warehouse snapshot.')
            anchors = _select(db,recipe,params)
        cases = [row for row in anchors if row['first_return_events']] if parent is not None and recipe==SURGERY else anchors
        if parent is not None:
            steps,missing = _details(db,cases,recipe,params,stack)
    if source_identity(path)!=snapshot:
        raise ValueError('Warehouse changed during transition review.')
    input_people = sorted({row['patient_id'] for row in anchors})
    people = sorted({row['patient_id'] for row in cases})
    if recipe==SURGERY:
        count = sum(bool(row['first_return_events']) for row in anchors)
        headline = f"{count} of {len(anchors)} eligible elective joint replacement discharge claims had a received ED or inpatient return."
        unit = 'discharge claims'
    else:
        count = len(input_people)
        headline = f"{count} patients had {len(anchors)} missed post-acute appointments explicitly linked to completed inpatient discharges."
        unit = 'patients'
    table = []
    for case in cases:
        row = {'patient_id':case['patient_id'],'case_id':case['case_id'],'anchor_date':case['anchor']}
        if recipe==SURGERY:
            row['index_claim_record'] = case['record_id']
            row['first_observed_return'] = '\n'.join(f"{item['event_date']} {item['kind']} [{item['record_id']}] ({item['sources']})"
                                                    for item in case['first_return_events']) or 'No qualifying observed return.'
            if parent is not None:
                row['received_rehabilitation_visits'] = ', '.join(v['encounter_id'] for v in case['rehabilitation_visits']) or 'No qualifying visit observed.'
        else:
            row['linked_discharge'] = case['discharge_id']
            row['rescheduling'] = 'Recorded' if case['ever_rescheduled'] else 'No rescheduling recorded.'
            if parent is not None:
                row['completed_encounters'] = ', '.join(v['encounter_id'] for v in case['completed_encounters']) or 'No completed encounter linked.'
        if parent is not None:
            row['signed_note_coverage'] = ', '.join(f"{n['record_id']} ({n['status'].replace('_',' ')})"
                                                   for n in case['notes']) or 'No eligible signed note received.'
            row['documented_evidence_draft'] = '\n'.join(n['quote'] for n in case['notes'] if n.get('quote'))
        table.append(row)
    coverage_open = [row['case_id'] for row in anchors
                     if (date.fromisoformat(row['anchor'])+timedelta(days=params['days'])).isoformat()>params['as_of']]
    missing.extend(f'{key}: the warehouse snapshot ends inside the follow-up window.' for key in coverage_open
                   if recipe==SURGERY or parent is not None)
    answer={'answer_type':'count' if parent is None else 'table','count':count,'unit':unit,
            'status':'partial' if missing else 'answered','verification':'unverified' if missing else 'checked',
            'headline':headline,'table':table,'patient_ids':people,'transition_review':cases,'missing':missing,'sources':[],
            'limitations':(['Eligible index claims are received institutional bills coded as elective with MS-DRG 469 or 470.',
                            'Returns come from the warehouse utilization view. Source names are shown for observed events.']
                           if recipe==SURGERY else ['The referring encounter must be linked by the received appointment record and match the same patient.',
                                                   'Completion requires an explicit completed-encounter reference and a completed visit.'])+
                           ['Notes are drawn from the received signed records for the patient and date window. A date match alone does not establish a cause.']}
    calls=sum(s['paid_calls'] for s in steps)
    known=all(s['usd'] is not None or not s['paid_calls'] for s in steps)
    usd=sum(s['usd'] or 0 for s in steps)
    result={'question':question,'route':'tiered_core','answer':answer,'results':[],'workflow':[],
            'execution_snapshot':snapshot,'clinical_execution_authorized':False,'new_paid_api_calls':calls,
            'graph':{'interpretation':question,'coverage':'partial' if missing else 'supported_observation',
                     'unmet_requirements':missing,'nodes':[{'id':'followup','operation':recipe,'parameters':params}]},
            'planner_receipt':{'route':'tiered_core','version':version,'final_tier':'recipes',
                               'recipe':{'recipe_id':recipe,'version':'transition-followup/1'},
                               'transition_selection':{'params':params,'cases':anchors} if parent is None else None,
                               'steps':steps,'new_paid_api_calls':calls,'known_api_estimate_usd':usd,'api_cost_known':known,
                               'frontier_called':any(s['stage']=='note_frontier' and s['paid_calls'] for s in steps)},
            'planning_economics':{'new_api_estimate_usd':usd if known else None,'known_api_estimate_usd':usd,
                                  'total_cost_known':known,'scope':'Tiered core model calls.'},
            'tiered_core':{'final_tier':'recipes','escalations':[]}}
    if parent is not None:
        answer['inherited_evidence_context']={'id':context_id,'source':parent['source']}
        result['cohort_transform']={'parent_context_id':context_id,'scope':selected_scope,'input_patient_ids':input_people,
                                    'operations':['Inspect evidence from the original saved transition events.']}
    return result
