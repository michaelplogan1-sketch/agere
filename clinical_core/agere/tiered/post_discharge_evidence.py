"""Reconcile medication, corrected lab and visit evidence on one received chart."""
from contextlib import closing
import json
import os
import re
import sqlite3

from ..clinical import ask_context, evidence_contract, evaluation, follow_up_intent, patient_ids
from . import bottles, clinical_note_evidence, ledger, primary_findings, research_intent, store, structured_workflows

WORKFLOW='received_post_discharge_evidence/1'
OPERATION='native_post_discharge_evidence'
TEMPLATE=('post discharge evidence patient {patient} stay {stay} order {order} observation {observation} '
          'referral {referral} note {note} cutoff {cutoff}')
GRAIN=('stream','record_id')
REFS={name:re.compile(rf'\b{kind}/([a-z0-9][a-z0-9.-]{{0,62}}[a-z0-9]|[a-z0-9])\b',re.I)
      for name,kind in (('stay','Encounter'),('order','MedicationRequest'),('observation','Observation'),
                        ('referral','ServiceRequest'),('note','DocumentReference'))}
REQUIREMENTS={
    'medication':r'\b(?:medication|dose|prescription)\b',
    'lab':r'\b(?:lab|result|observation|potassium|creatinine)\b',
    'administration':r'\b(?:start|started|given|held|administered|taken)\b',
    'visit':r'\b(?:follow[- ]up )?(?:visit|appointment|referral)\b',
}
VOCABULARY=('post discharge follow up review check medication dose prescription started given held administered taken '
            'administration documented clinic chart note quote source evidence exact original records record IDs '
            'lab result results value values corrected correction units lab followed observation '
            'appointment referral attendance encounter kept completed planned occurred happen happened took place '
            'proven verify timeline aftercare use cutoff received available show report reconcile status '
            'discharged discharge link separate scope started actually actual changes changed initial updated from held quote never visit using cite whether start')


SQL="""
WITH bound AS (
  SELECT record_id,stream,event_date,available_date,payload FROM record
  WHERE patient_id=:patient AND available_date<=:cutoff
    AND stream IN ('encounters','appointments','medication_orders','medication_administrations','labs','service_requests','notes')
  UNION ALL
  SELECT record_id,stream,event_date,available_date,payload FROM retired_source_record
  WHERE patient_id=:patient AND available_date<=:cutoff
    AND stream IN ('encounters','appointments','medication_orders','medication_administrations','labs','service_requests','notes')
), anchor AS (
  SELECT record_id,stream,event_date,available_date,payload,
         json_extract(payload,'$.source_system') source_system,
         json_extract(payload,'$.encounter_id') encounter_id FROM bound
  WHERE stream='encounters' AND lower(json_extract(payload,'$.source_fhir_reference'))='encounter/'||:stay
    AND json_extract(payload,'$.type')='inpatient'
)
SELECT DISTINCT b.* FROM bound b JOIN anchor a
ON a.source_system=json_extract(b.payload,'$.source_system')
WHERE (
  (b.stream='encounters' AND lower(json_extract(b.payload,'$.source_fhir_reference'))='encounter/'||:stay)
  OR (b.stream='medication_orders' AND lower(json_extract(b.payload,'$.prescription_id'))=lower(a.source_system)||':'||:order)
  OR (b.stream='medication_administrations' AND EXISTS (
      SELECT 1 FROM json_each(b.payload,'$.source_fhir_links.request') link
      WHERE lower(link.value)='medicationrequest/'||:order))
  OR (b.stream='labs' AND lower(json_extract(b.payload,'$.source_observation_id'))='observation/'||:observation)
  OR (b.stream='service_requests' AND lower(json_extract(b.payload,'$.source_fhir_reference'))='servicerequest/'||:referral)
  OR (b.stream IN ('appointments','encounters') AND EXISTS (
      SELECT 1 FROM json_each(b.payload,'$.source_fhir_links.basedOn') link
      WHERE lower(link.value)='servicerequest/'||:referral))
  OR (b.stream='notes' AND :note<>'none' AND json_extract(b.payload,'$.encounter_id')=a.encounter_id
      AND lower(json_extract(b.payload,'$.source_document_id'))='documentreference/'||:note)
)
ORDER BY available_date,event_date,record_id
"""


def bind(question):
    people=list(patient_ids.NAMED_FORMAT.finditer(question))
    cutoffs=list(follow_up_intent.CUTOFF.finditer(question))
    refs={key:list(pattern.finditer(question)) for key,pattern in REFS.items()}
    if (len(people)!=1 or len(cutoffs)!=1 or len(refs['note'])>1
            or any(len(refs[k])!=1 for k in ('stay','order','observation','referral'))):
        return None
    cutoff=cutoffs[0][1]
    if not evidence_contract.valid_day(cutoff) or follow_up_intent.DATE.findall(question)!=[cutoff]:
        return None
    matches=[*people,*cutoffs,*(m for group in refs.values() for m in group)]
    rest=question
    for match in sorted(matches,key=lambda m:m.start(),reverse=True):
        rest=rest[:match.start()]+' '+rest[match.end():]
    if not all(re.search(expr,rest,re.I|re.S) for expr in REQUIREMENTS.values()):
        return None
    if re.search(r'\d',rest) or not primary_findings.covers(rest,VOCABULARY):
        return None
    return dict(patient=people[0].group(),cutoff=cutoff,
                **{key:items[0][1].casefold() if items else 'none' for key,items in refs.items()})


def _latest(rows):
    if not rows:
        return None
    ordered=sorted(rows,key=_version,reverse=True)
    return ordered[0] if len(ordered)==1 or _version(ordered[0])>_version(ordered[1]) else None


def _version(record):
    body=record['body']
    return (record['available'],body.get('recorded_time') or body.get('signed_time') or '',
            body.get('version_seq') or 0)


def _ref(row):
    body=row['body']
    return (body.get('source_fhir_reference') or body.get('source_observation_id')
            or body.get('source_document_id') or row['id'])


def _citation(row,field,value,reference=None):
    return {'record_id':row['id'],'source_id':reference or _ref(row),'title':reference or _ref(row),
            'field':field,'excerpt':value,'date':row['event'],'available_date':row['available']}


def _by_reference(rows):
    keys={}
    for row in rows:
        keys.setdefault(_ref(row),[]).append(row)
    return [_latest(items) for items in keys.values()]


def _render(question,params,rows,hit,sql):
    group={}
    for rid,stream,event,available,payload in rows:
        group.setdefault(stream,[]).append({'id':rid,'event':event,'available':available,'body':json.loads(payload)})
    stays=[row for row in group.get('encounters',[]) if _ref(row).casefold()=='encounter/'+params['stay']]
    stay=_latest(stays) if len({r['body'].get('source_system') for r in stays})==1 else None
    discharge=(stay['body'].get('end_time') or '')[:10] if stay else ''
    who=params['patient']
    if not stay or stay['body'].get('status')!='completed' or not evidence_contract.valid_day(discharge) or discharge>params['cutoff']:
        issue='A unique completed discharge could not be verified for the specified encounter and cutoff.'
        return primary_findings.deliver(question,[who],OPERATION,{},None,issue,[],issue,unmet=[issue])
    data={'Patient':who,'As of':params['cutoff'],'Discharge':discharge}
    findings=[('discharge','The recorded discharge was on '+discharge+'.',[_citation(stay,'end_time',stay['body']['end_time'])],True)]
    steps=[{'component':'native_sql','operation':OPERATION,'outcome':'checked'}]
    # Ask local Qwen for a proposal on conversational intent. Exact patient,
    # references, time and all requested evidence remain bound by bind().
    if re.search(r'\b(?:did i|reconcile whether)\b',question,re.I):
        suggestion=research_intent.propose_post_discharge(question)
        if suggestion:
            accepted=suggestion['label']=='A' and suggestion['confidence']>=research_intent.MIN_CONFIDENCE
            steps.append({'component':'qwen','operation':'post_discharge_intent_proposal',
                          'accepted':accepted,'paid_calls':0,**suggestion})
    def after(row):
        return bool(row['event'] and discharge<row['event']<=params['cutoff'])

    order=_latest(group.get('medication_orders',[]))
    admin=_by_reference([row for row in group.get('medication_administrations',[]) if after(row)])
    statuses=[]
    med_refs=[]
    if order:
        body=order['body']
        med_refs=[_citation(order,'order_status',body.get('order_status'),f"MedicationRequest/{params['order']}")]
        for row in sorted((row for row in admin if row),key=lambda item:(item['event'],item['id'])):
            raw=row['body'].get('administration_status')
            if raw in ('completed','not-done','on-hold','stopped','in-progress','unknown'):
                statuses.append(raw)
                med_refs.append(_citation(row,'administration_status',raw))
    data.update({'Medication order status':order['body'].get('order_status') if order else None,
                 'Post-discharge administration statuses':statuses,
                 'Completed administration documented':True if 'completed' in statuses else None})
    med_text=('Recorded linked administration statuses after discharge are '+', '.join(statuses)+'.'
              if statuses else 'No linked administration was verified after discharge by the cutoff.')
    if 'completed' not in statuses:
        med_text+=' The received chart does not establish that the medication was started.'
    meds_ok=order is not None and None not in admin
    findings.append(('medication',med_text,med_refs,meds_ok))

    labs=[r for r in group.get('labs',[]) if after(r) and r['body'].get('result_status') in ('final','amended','corrected')]
    lab=_latest(labs)
    original=lab
    if lab and lab['body'].get('result_status') in ('amended','corrected'):
        previous=lab['body'].get('replaces_result_record_id')
        seen={lab['id']}
        while previous and previous not in seen:
            seen.add(previous)
            matches=[row for row in labs if row['id']==previous and _version(row)<_version(original)]
            if len(matches)!=1:
                original=None
                break
            original=matches[0]
            previous=original['body'].get('replaces_result_record_id')
        if not original or original is lab or previous:
            original=None
    usable=bool(lab and original and all(row['body'].get('value') is not None and row['body'].get('unit')
                                       for row in (original,lab)))
    def lab_value(row):
        return [row['body']['value'],row['body']['unit']] if usable else None
    data.update({'Original lab':lab_value(original),'Current lab':lab_value(lab),
                 'Correction received':bool(usable and original is not lab)})
    if usable:
        first,unit=lab_value(original)
        current,current_unit=lab_value(lab)
        refs=[_citation(original,'value',first)]
        if original is not lab:
            refs.append(_citation(lab,'value',current))
            lab_text=f'The original result was {first} {unit}. The corrected result is {current} {current_unit}.'
        else:
            lab_text=f'The received original result was {first} {unit}. No correction was verified by the cutoff.'
    else:
        refs=[]
        lab_text='The requested result and its version history could not be verified.'
    findings.append(('lab',lab_text,refs,usable))

    referral=_latest(group.get('service_requests',[]))
    event_rows=[row for row in group.get('encounters',[]) if _ref(row).casefold()!='encounter/'+params['stay'] and after(row)]
    events=_by_reference(event_rows)
    visits=[row for row in events if row and row['body'].get('source_fhir_status')=='finished']
    appointments=_by_reference(group.get('appointments',[]))
    present=[row for row in appointments if row]
    appt_status=[row['body'].get('source_fhir_status') for row in present]
    data.update({'Appointment statuses':appt_status if referral else [],
                 'Completed follow-up dates':[row['event'] for row in visits] if referral else []})
    if referral:
        sources=[_citation(referral,'source_fhir_status',referral['body'].get('source_fhir_status'))]
        sources.extend(_citation(row,'source_fhir_status',row['body'].get('source_fhir_status')) for row in (*present,*visits))
        text=('A completed linked follow-up visit was recorded on '+', '.join(row['event'] for row in visits)+'.'
              if visits else 'No completed linked follow-up visit was documented by the cutoff.')
        if appt_status:
            text+=' Linked appointment status: '+', '.join(value or 'unrecorded' for value in appt_status)+'.'
    else:
        sources=[]
        text='The requested follow-up referral could not be verified.'
    findings.append(('follow_up',text,sources,referral is not None and None not in (*events,*appointments)))

    if params['note']!='none':
        note=_latest(group.get('notes',[]))
        note_spans=[]
        note_refs=[]
        if note and after(note):
            row=(note['id'],note['event'],note['available'],json.dumps(note['body']))
            note_spans,_=clinical_note_evidence._read(row,'medication_use',steps)
            if order and order['body'].get('medication_name'):
                drug=order['body']['medication_name']
                note_spans=[span for span in note_spans if re.search(r'(?<!\w)'+re.escape(drug)+r'(?!\w)',span,re.I)]
            note_refs=[_citation(note,'text',span) for span in note_spans]
        data['Note wording']=note_spans
        findings.append(('note',' '.join(note_spans) or 'The requested note does not establish medication use by the cutoff.',
                         note_refs,True))

    cited=[]
    display=[]
    checklist=[]
    for key,text,refs,verified in findings:
        numbers=list(range(len(cited)+1,len(cited)+len(refs)+1))
        cited.extend({'number':number,**ref} for number,ref in zip(numbers,refs))
        display.append({'finding':text,'citations':numbers})
        checklist.append({'id':key,'request':text,'status':'resolved' if verified else 'unresolved',
                          'evidence_ids':[ref['record_id'] for ref in refs]})
    ask_context.evidence_checklist(OPERATION,params,checklist,cohort=[who],
                                   required=[item['id'] for item in checklist])
    headline=' '.join(item['finding']+''.join(f' [{n}]' for n in item['citations']) for item in display)
    missing=[item['request'] for item in checklist if item['status']=='unresolved']
    out=primary_findings.deliver(question,[who],OPERATION,{},None,headline,
        [primary_findings.table('Post-discharge evidence',tuple(data),[data.values()])],
        'Checked the patient, source links, received versions, and availability cutoff separately for each finding.',
        rows=[data],unmet=missing)
    out['answer']['sources']=list(dict.fromkeys(ref['record_id'] for ref in cited))
    out['record_citations']={'sources':cited,'findings':display}
    out['planner_receipt']['steps']=steps
    if hit:
        steps.append({'component':'bottling','outcome':'matched','bottle_id':hit['id']})
        out['planner_receipt']['recipe']={'bottle_id':hit['id'],'sql':sql,'params':params}
        if not missing:
            out['planner_receipt']['final_tier']='bottles'
            if not evaluation.active() and not ledger.hosted():
                with closing((book:=bottles.Bottles()).db):
                    book.used(hit['id'],question,params)
    return out


def answer(question):
    params=bind(question)
    if not params or store.mapping():
        return None
    try:
        with closing(store.connect()) as db:
            patients=patient_ids.find(db,question)
            if len(patients)!=1 or patients[0]['status']!='found' or params['cutoff']>store.as_of(db):
                issue='The requested chart patient or availability cutoff could not be verified.'
                return primary_findings.deliver(question,[],OPERATION,{},None,issue,[],issue,unmet=[issue])
            params['patient']=patients[0]['patient_id']
            if ask_context.bind_execution_scope(OPERATION,**params):
                return None
            hit=None
            if os.environ.get('AGERE_BOTTLED','on')=='on':
                workflow=structured_workflows.Workflow(WORKFLOW,SQL,params,GRAIN)
                with closing((book:=bottles.Bottles()).db):
                    match=book.match(TEMPLATE.format_map(params),statuses=('validated_native',),native_workflow=workflow)
                    if match and match[1]==params:
                        hit=match[0]
            sql=hit['sql'] if hit else SQL
            rows=primary_findings.read(db,sql,params,[params['patient']])
        return _render(question,params,rows,hit,sql)
    except (OverflowError,sqlite3.Error,ValueError):
        issue='The received post-discharge records could not be checked under this scope.'
        return primary_findings.deliver(question,[params['patient']],OPERATION,{},None,issue,[],issue,unmet=[issue])
