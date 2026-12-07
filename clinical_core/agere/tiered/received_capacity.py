"""Point-in-time census and staffed capacity from named bed inventory and event feeds."""
from contextlib import closing
from datetime import datetime, timezone
import json
import os
import re
import sqlite3

from ...contracts import digest
from ..clinical import ask_context, evaluation
from . import ledger, primary_findings, store
from .versioned_evidence import Plan


OPERATION='received_capacity'
KEY=r'[A-Z][A-Z0-9-]{1,49}'
INSTANT=r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z'
CITATION=r'(?:(?:\. |\? )cite (?:the )?exact (?:original )?(?:source )?records)?'
QUESTIONS=tuple(re.compile(form+CITATION,re.I) for form in (
    rf'at (?P<time>{INSTANT}), (?:for|in) (?P<facility>{KEY}) unit (?P<unit>{KEY}), '
    r'(?:show|report) (?:the )?(?:observed )?bed occupancy, staffed capacity, (?:and )?available beds',
    rf'how many (?:beds were )?(?:occupied, staffed, (?:and )?ready|occupied beds, staffed beds, (?:and )?ready beds) '
    rf'(?:were there )?(?:in|at) (?P<facility>{KEY}) unit (?P<unit>{KEY}) at (?P<time>{INSTANT})',
))
STATES={'occupied','ready','reserved','cleaning','blocked','out_of_service'}

INVENTORY_CTE="""
WITH chosen AS (
  SELECT b.* FROM received_bed_inventory b
  JOIN record r ON r.record_id=b.record_id AND r.patient_id=b.facility_id
  WHERE b.facility_id=:facility AND b.unit_id=:unit AND b.as_of=:instant AND b.available_at<=:instant
    AND r.event_date<=substr(:instant,1,10) AND r.available_date<=substr(:instant,1,10)
)
"""
INVENTORY=INVENTORY_CTE+"SELECT * FROM chosen"
EVENTS=INVENTORY_CTE+"""
SELECT m.record_id,m.bed_id,m.kind,m.effective_at,m.available_at,m.status,m.staffed,m.staffed_type,
       r.event_date,r.available_date
FROM chosen b
JOIN received_bed_movement m ON m.facility_id=b.facility_id AND m.unit_id=b.unit_id
  AND m.inventory_version=b.version AND m.source_system=b.feed
JOIN record r ON r.record_id=m.record_id AND r.patient_id=b.facility_id
WHERE m.bed_id IN (SELECT value FROM json_each(b.bed_ids))
  AND m.effective_at<=:instant AND m.available_at<=:instant
  AND r.event_date<=substr(:instant,1,10) AND r.available_date<=substr(:instant,1,10)
ORDER BY m.bed_id,m.kind,m.effective_at,m.record_id
"""

def _clock(value):
    if not isinstance(value,str) or re.fullmatch(INSTANT,value) is None:
        return None
    try:
        return datetime.fromisoformat(value).astimezone(timezone.utc)
    except ValueError:
        return None


def request(question):
    text=' '.join(question.strip().rstrip('?.').split())
    match=next((m for form in QUESTIONS if (m:=form.fullmatch(text))),None)
    if not match:
        return None
    instant=match['time'].upper()
    if _clock(instant) is None:
        return None
    return {'facility':match['facility'].upper(),'unit':match['unit'].upper(),'instant':instant}


def _inventory(db,scope):
    cursor=db.execute(INVENTORY,scope)
    declarations=cursor.fetchall()
    if len(declarations)!=1:
        return None
    inventory=dict(zip((column[0] for column in cursor.description),declarations[0]))
    beds=json.loads(inventory['bed_ids'])
    if (inventory['complete'] not in (0,1) or _clock(inventory['available_at']) is None or not isinstance(beds,list)
            or not all(isinstance(b,str) and re.fullmatch(KEY,b) for b in beds) or len(set(beds))!=len(beds)
            or not isinstance(inventory.get('feed'),str) or not inventory['feed']
            or not isinstance(inventory.get('version'),str) or not inventory['version']):
        return None
    inventory.update(complete=bool(inventory['complete']),bed_ids=beds)
    return inventory['record_id'],inventory

def _values(rows,beds,complete,instant):
    groups={}
    for row in rows:
        kind=row['kind']
        if kind not in ('state','staffing') or _clock(row['effective_at']) is None or _clock(row['available_at']) is None:
            return None
        if (row['effective_at']>instant or row['available_at']>instant or
                row['effective_at'][:10]!=row['event_date'] or row['available_at'][:10]!=row['available_date']):
            return None
        key=row['bed_id'],kind
        # Keep every record at the latest observation time. Contradictions
        # at this time represent an unknown state until a newer record resolves it.
        group=groups.get(key,[])
        if not group or row['effective_at']>group[0]['effective_at']:
            groups[key]=[row]
        elif row['effective_at']==group[0]['effective_at']:
            group.append(row)
    details=[]
    for bed in sorted(beds):
        states=groups.get((bed,'state'),[])
        staff=groups.get((bed,'staffing'),[])
        statuses={r['status'] if r['status'] in STATES else None for r in states}
        staffing={bool(r['staffed']) if r['staffed_type']=='boolean' else None for r in staff}
        details.append({'bed_id':bed,'status':next(iter(statuses)) if len(statuses)==1 else None,
            'staffed':next(iter(staffing)) if len(staffing)==1 else None,
            'state_record_ids':[r['record_id'] for r in states],'staffing_record_ids':[r['record_id'] for r in staff]})
    observed=sum(r['status']=='occupied' for r in details)
    numbered=sum(r['staffed'] is True for r in details)
    staffed_occupied=sum(r['staffed'] is True and r['status']=='occupied' for r in details)
    available=sum(r['staffed'] is True and r['status']=='ready' for r in details)
    state_known=complete and all(r['status'] is not None for r in details)
    staff_known=complete and all(r['staffed'] is not None for r in details)
    staffed_state_known=staff_known and all(r['status'] is not None for r in details if r['staffed'])
    return details,{'inventory_complete':complete,'occupied_beds':observed if state_known else None,
        'staffed_beds':numbered if staff_known else None,'staffed_occupied_beds':staffed_occupied if staffed_state_known else None,
        'ready_staffed_beds':available if staffed_state_known else None,'observed_occupied_beds':observed,
        'observed_staffed_beds':numbered,'observed_ready_staffed_beds':available,
        'staffed_occupancy_percent':round(100*staffed_occupied/numbered,2) if staffed_state_known and numbered else None}


def _unverified(question,scope):
    reason='The original bed inventory and source clocks could not be verified for this unit and instant.'
    checklist=ask_context.evidence_checklist(OPERATION,scope,
        [{'id':'inventory','request':reason,'kind':'source','status':'open','evidence_ids':[]}])
    result=primary_findings.deliver(question,None,OPERATION,{},None,reason,[],'Original bed inventory',unmet=(reason,))
    result['planner_receipt'].update(final_tier='native_sql',evidence_checklist=checklist)
    result['tiered_core']['final_tier']='native_sql'
    return result


def answer(question,bottles):
    scope=request(question)
    if scope is None:
        return None
    reuse=os.environ.get('AGERE_BOTTLED','on')=='on'
    try:
        with closing(store.connect()) as db:
            intake=_inventory(db,scope) if store.as_of(db)>=scope['instant'][:10] else None
            if intake is None:
                return _unverified(question,scope)
            original,inventory=intake
            params=scope
            binding=digest([OPERATION,'1',inventory['feed'],inventory['version']])
            workflow=Plan(OPERATION+'/'+binding,EVENTS,params,('bed_id','kind','record_id'))
            canonical=f'{OPERATION} {scope["facility"]} {scope["unit"]} {scope["instant"]}'
            hit=bottles.match(canonical,statuses=('validated_native',),native_workflow=workflow) if reuse else None
            recipe,bound=hit if hit else ({'sql':EVENTS},params)
            columns,values=store.run(recipe['sql'],bound,db)
            rows=[dict(zip(columns,row)) for row in values]
            output=_values(rows,inventory['bed_ids'],inventory['complete'],scope['instant'])
    except sqlite3.OperationalError as exc:
        if str(exc).lower().startswith(('no such column:', 'no such table:')):
            return _unverified(question,scope)
        raise
    except (TypeError,ValueError):
        return _unverified(question,scope)
    if output is None:
        return _unverified(question,scope)
    details,facts=output
    items=[{'id':'inventory','request':'Original bed inventory and completeness','kind':'source','status':'confirmed',
            'finding':inventory['complete'],'evidence_ids':[original]}]
    for identifier,field,record_field,request_text in (
            ('occupancy','occupied_beds','state_record_ids','Observed occupied beds'),
            ('staffing','staffed_beds','staffing_record_ids','Documented staffed beds'),
            ('ready','ready_staffed_beds',None,'Ready staffed beds')):
        records=[r for bed in details for key in ((record_field,) if record_field else ('state_record_ids','staffing_record_ids'))
                 for r in bed[key]]
        requirements=[]
        if facts[field] is None:
            if not inventory['complete']:
                requirements.append({'field':'inventory','request':'Obtain the complete bed roster for this unit and instant.',
                                     'record_ids':[original]})
            for bed in details:
                keys=('status',) if identifier=='occupancy' else ('staffed',) if identifier=='staffing' else ('staffed','status')
                for key in keys:
                    if bed[key] is not None or (identifier=='ready' and key=='status' and bed['staffed'] is not True):
                        continue
                    links=bed['state_record_ids'] if key=='status' else bed['staffing_record_ids']
                    label='bed status' if key=='status' else 'staffing status'
                    action='Verify the recorded' if links else 'Obtain the missing'
                    requirements.append({'field':key,'subject_id':bed['bed_id'],
                                         'request':f'{action} {label} for bed {bed["bed_id"]}.','record_ids':links})
        items.append({'id':identifier,'request':request_text,'kind':'source',
            'status':'confirmed' if facts[field] is not None else 'open','finding':facts[field],
            'evidence_ids':list(dict.fromkeys([original,*records])),**({'dependencies':requirements} if requirements else {})})
    received_versions={row['record_id']:digest(row) for row in rows}
    received_versions[original]=digest(inventory)
    checklist=ask_context.evidence_checklist(OPERATION,scope,items,source_versions=received_versions)
    ask_context.query_result(recipe['sql'],bound,columns,values,None)
    def report(field, observed, label):
        if facts[field] is None:
            return f'{facts[observed]} {label} were documented, with the full count unconfirmed.'
        return f'{facts[field]} {label}.'

    text=(' '.join(report(*args) for args in
          [('occupied_beds','observed_occupied_beds','occupied beds'),('staffed_beds','observed_staffed_beds','staffed beds'),
           ('ready_staffed_beds','observed_ready_staffed_beds','ready staffed beds')]))
    if facts['staffed_occupancy_percent'] is not None:
        text+=f' {facts["staffed_occupancy_percent"]:g}% of staffed beds were occupied.'
    result=primary_findings.deliver(question,None,OPERATION,facts,None,text,[],
                                  'Original bed inventory and latest visible state and staffing events',rows=details)
    result['answer']['facts'].update(facts)
    result['answer']['sources']=list(dict.fromkeys(r for item in items for r in item['evidence_ids']))
    tier='bottles' if hit else 'native_sql'
    result['tiered_core']['final_tier']=tier
    validation={'ok':True,'checks':[{'name':'same_unit_and_timestamp_record_bindings','ok':True}]}
    receipt=result['planner_receipt']
    receipt.update(final_tier=tier,evidence_checklist=checklist,validation=validation,
                   recipe={'sql':recipe['sql'],'params':bound,**({'bottle_id':recipe['id']} if hit else {})})
    if reuse and not evaluation.active() and not ledger.hosted():
        if hit:
            bottles.used(recipe['id'],question,bound)
        else:
            specs={k:{'type':'instant' if k=='instant' else 'text','value':v} for k,v in params.items()}
            bid,_=bottles.add(canonical,{'sql':EVENTS,'params':specs,'rebind':('unit','facility','instant'),
                'grain':list(workflow.grain)},validation,{'question':canonical,'original_question':question,
                'model':OPERATION,'native_workflow':workflow.name,'native_workflow_source':str(store.path().resolve())},
                status='validated_native')
            if bid is not None:
                receipt['saved_bottle']=bid
    return result
