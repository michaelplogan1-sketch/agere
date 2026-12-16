"""Reusable, typed retrieval for verified encounter plans.

Only the SQL projection is persisted. The request, time relationships, note
ranking, source checks and answer are always computed again. No chart text,
answers or previous patient IDs are saved as recipe parameters.
"""
from contextlib import closing
import os
from pathlib import Path
import sqlite3

from . import bottles, fhir_visit_evidence as visit, primary_findings, store, structured_workflows


STREAMS = {
    'compound':('encounters','notes','labs','diagnostic_test_reports','service_requests',
                'medication_orders','medication_lists','vitals','immunizations','medication_administrations'),
    'lab': ('labs', 'medication_administrations'),
    'vital': ('vitals', 'notes'),
    'report': ('diagnostic_test_reports',),
    'exam': ('labs',),
    'consult': ('notes',),
    'note': ('notes',),
    'service': ('service_requests', 'labs'),
    'referral': ('service_requests',),
    'immunization': ('immunizations',),
    'administration': ('medication_administrations', 'notes'),
    'prescription': ('medication_orders', 'medication_lists'),
    'disposition': ('service_requests', 'notes'),
    'handoff': ('notes',),
    'discharge': ('notes',),
}
TEMPLATE = 'Read FHIR encounter evidence for {patient}'
GRAIN = ('record_id',)


def compile_read(kinds,patient):
    streams={'encounters'}
    for kind in kinds:
        streams.update(STREAMS[kind])
    # Only module constants are interpolated. The target patient is always bound.
    projection=','.join("'"+s+"'" for s in sorted(streams))
    sql=visit.SQL+' AND stream IN ('+projection+')'
    name='fhir_encounter_v1_'+'_'.join(sorted(set(kinds)))
    return structured_workflows.Workflow(name,sql,{'patient':patient},GRAIN),streams


def eligible(path):
    return (path is not None and os.environ.get('AGERE_BOTTLED','on')=='on'
            and (Path(path)/'semantic.sqlite3').resolve()==store.path().resolve())


# These two typed projections each preserved every cited field on independent
# reviewed, local-only encounters. Only the stream signature is portable.
# SQL, patient binding and the existing bottle are always local to the source.
REVIEWED_PROJECTIONS = frozenset({('administration','lab'),('lab','report')})


def projection(kinds, path, requirements=()):
    signature=tuple(sorted(set(kinds)))
    # Only a fully typed patient-reported frequency has an exclusively
    # narrative authority. Do not narrow a mixed, order or MAR request.
    if (len(requirements)==1 and set(signature)<= {'note'} and eligible(path)
            and requirements[0].relation=='reported_use' and requirements[0].qualifier in ('prior','current')
            and requirements[0].subject):
        return ('note',)
    if signature in REVIEWED_PROJECTIONS and eligible(path):
        return signature
    return ('compound',)


def retrieve(db,needs,patient,path,*,projected=False):
    kinds=sorted({n.kind for n in needs})
    def read(sql,params):
        return primary_findings.read(db,sql,params,[patient])
    if not eligible(path) or set(kinds)-STREAMS.keys():
        return read(visit.SQL,{'patient':patient}),None
    workflow,streams=compile_read(kinds,patient)
    try:
        with closing((book:=bottles.Bottles()).db):
            match=book.match(TEMPLATE.format_map(workflow.params),statuses=('validated_native',),
                             native_workflow=workflow)
    except (OSError,sqlite3.Error,ValueError,KeyError,TypeError):
        return read(visit.SQL,workflow.params),None
    if match:
        recipe,params=match
        return read(recipe['sql'],params),dict(kinds=kinds,id=recipe['id'])
    # A cold run checks the narrow query against the whole authorized chart.
    complete=read(visit.SQL,workflow.params)
    narrow=read(workflow.sql,workflow.params)
    expected={tuple(row) for row in complete if row[1] in streams}
    if len(narrow)!=len(expected) or {tuple(row) for row in narrow}!=expected:
        return complete,None
    if projected and tuple(kinds) in REVIEWED_PROJECTIONS:
        return narrow,dict(kinds=kinds,id=None)
    return complete,dict(kinds=kinds,id=None)


def after_release(result,path):
    """Finalize only from the recomputed evidence contract, after Ask's public check."""
    receipt=result.get('planner_receipt',{})
    binding=receipt.pop('fhir_retrieval',None)
    if not binding or not eligible(path):
        return
    contract=result.get('evidence_contract') or {}
    if (receipt.get('selection_requires_review') or contract.get('conflicts')
            or contract.get('open_requirements') or result.get('answer',{}).get('missing')):
        return
    plan=(contract.get('source_findings') or {}).get('fhir_request_plan') or {}
    items=plan.get('items') or []
    if (not items or contract.get('completion_status')!='verified'
            or result.get('answer',{}).get('status')!='answered'
            or any(i.get('status')!='resolved' for i in items)):
        return
    kinds=sorted({i['id'].rsplit('_',1)[0] for i in items})
    if all('part' in i for i in items):
        if (contract.get('note_evidence_review') or {}).get('passed') is not True:return
        if binding.get('reviewed_projection'):
            # Only validate the exact set actually used to support this answer.
            if tuple(kinds)==('note',):
                spec=items[0].get('note_requirement') or {}
                if (len(items)!=1 or spec.get('relation')!='reported_use'
                        or spec.get('qualifier') not in ('current','prior') or not spec.get('subject')):
                    return
            elif tuple(kinds) not in REVIEWED_PROJECTIONS:return
        else:
            kinds=['compound']
    patient=plan['scope']['patient']
    if kinds!=binding['kinds'] or set(kinds)-STREAMS.keys() or not patient:
        return
    workflow,_=compile_read(kinds,patient)
    event=dict(component='bottling',operation=workflow.name,paid_calls=0)
    try:
        with closing((book:=bottles.Bottles()).db):
            bid=binding['id']
            if bid is None:
                sample=TEMPLATE.format(patient='subject')
                recipe=dict(question_template=TEMPLATE,params={'patient':dict(type='text',value='subject')},
                            rebind=['patient'],sql=workflow.sql,grain=GRAIN)
                provenance=dict(native_workflow_source=str(store.path().resolve()),native_workflow=workflow.name,
                                question=sample,model='fhir_source_projection_v1')
                bid,reason=book.add(sample,recipe,dict(ok=True,method='projection_parity_and_release_check'),
                                    provenance,status='validated_native')
                event.update(status='validated_native' if bid else 'not_saved',bottle_id=bid,reason=reason)
            else:
                book.used(bid,workflow.name,{})
                event.update(status='reused',bottle_id=bid)
    except (OSError,sqlite3.Error,ValueError,KeyError,TypeError) as error:
        event.update(status='unavailable',error_type=type(error).__name__)
    receipt.setdefault('steps',[]).append(event)
    result.setdefault('local_evidence_readers',[]).append(event)
