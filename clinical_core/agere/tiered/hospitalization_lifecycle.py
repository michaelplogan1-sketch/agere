"""Read one inpatient episode through its received chart and payer timelines."""
from calendar import monthrange
from contextlib import closing
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
import json
import os
import re
import sqlite3

from ..clinical import ask_context, evidence_contract, evaluation, follow_up_intent, patient_ids
from . import bottles, ledger, medgemma_evidence, note_sentences, primary_findings, store, structured_workflows

WORKFLOW='received_hospitalization_lifecycle/1'
OPERATION='native_hospitalization_lifecycle'
TEMPLATE='hospitalization for {patient} encounter {encounter} claim {claim} view {view} cutoff {cutoff}'
GRAIN=('stream','record_id')
ENCOUNTER=re.compile(r'\bEncounter/([a-z0-9][a-z0-9.-]*[a-z0-9]|[a-z0-9])\b',re.I)
CLAIM=re.compile(r'\b(?:payer |institutional |medical )?claim\s+(WHN-(?:P?CLM)-[0-9a-f]+)\b',re.I)
ANCHOR=re.compile(r'\b(?:hospitalization|inpatient (?:episode|stay)|hospital (?:episode|stay))\b',re.I)
FOLLOW_UP=re.compile(r'\b(?:follow[- ]up|follow up|outreach|appointment|phone call)\b',re.I)
TOPICS={
    'clinical':re.compile(r'\b(?:discharge (?:summary|note|plan)|documented follow[- ]up|post[- ]discharge follow[- ]up)\b',re.I),
    'billing':re.compile(r'\b(?:adjudication(?: history)?|denial|billed status|billing timeline|payment timeline|claim history)\b',re.I),
    'actuarial':re.compile(r'\b(?:member[- ]month|paid contribution|actuarial view)\b',re.I),
    'admin':re.compile(r'\b(?:reporting month|discharge denominator|operational count|discharge tally)\b',re.I),
}
# Phrases describe one of the existing bounded findings. Additional clinical
# tasks, metrics, comparisons, dates or identifiers remain with normal Ask.
REQUEST_WORDING=(
    'hospitalization inpatient episode stay hospital encounter clinical chart discharge summary note plan latest document '
    'documented post follow up happened recorded original prepared wording show signed '
    'billing adjudication history timeline denial payer paid payment signed net reversal reversals recoupment '
    'dollars cents amount claim status present version versions current before after reimbursement '
    'actuarial view episode contribution observed member month covered coverage enrollment denominator '
    'exposure time through by known using only records received cutoff '
    'admin administrative operational count inpatient reporting month disposition destination completed include included '
    'tally report use evidence exact cite source records record ids field references which month counts contribution '
    'what operating counted distinct stayed financial reconcile reconciled filed answer separate sequence first appears go gets quote per '
    'keeps remains remains remaining gives log actually review track about for'
)

SQL="""
WITH RECURSIVE received AS (
  SELECT record_id, stream, event_date, available_date, payload FROM record
  WHERE patient_id=:patient AND available_date<=:cutoff
    AND stream IN ('encounters','notes','payer_medical_claims','enrollment_spans')
  UNION ALL
  SELECT record_id, stream, event_date, available_date, payload FROM retired_source_record
  WHERE patient_id=:patient AND available_date<=:cutoff
    AND stream IN ('encounters','notes','payer_medical_claims','enrollment_spans')
), episode AS (
  SELECT * FROM received WHERE stream='encounters'
  AND lower(json_extract(payload,'$.source_fhir_reference'))='encounter/'||:encounter
  AND json_extract(payload,'$.type')='inpatient'
), episode_notes AS (
  SELECT r.* FROM received r WHERE :view='clinical' AND r.stream='notes'
    AND json_extract(r.payload,'$.loinc_document_code')='18842-5'
    AND EXISTS(SELECT 1 FROM episode e WHERE json_extract(e.payload,'$.encounter_id') =
               json_extract(r.payload,'$.encounter_id'))
), claim_ids(id) AS (
  SELECT :claim UNION SELECT upper(json_extract(r.payload,'$.payer_claim_id'))
  FROM received r JOIN claim_ids chain ON upper(json_extract(r.payload,'$.original_payer_claim_id'))=chain.id
  WHERE r.stream='payer_medical_claims' AND json_extract(r.payload,'$.payer_claim_id') IS NOT NULL
), claim_history AS (
  SELECT * FROM received WHERE :view IN ('billing','actuarial') AND stream='payer_medical_claims'
    AND upper(json_extract(payload,'$.payer_claim_id')) IN (SELECT id FROM claim_ids)
    AND json_extract(payload,'$.claim_type')='institutional'
)
SELECT * FROM episode UNION ALL SELECT * FROM episode_notes UNION ALL SELECT * FROM claim_history
UNION ALL SELECT r.* FROM received r WHERE :view='actuarial' AND r.stream='enrollment_spans'
  AND EXISTS (SELECT 1 FROM claim_history a WHERE json_extract(a.payload,'$.payer_id')=
              json_extract(r.payload,'$.payer_id'))
ORDER BY available_date,event_date,record_id
"""


def bind(question):
    anchor=ANCHOR.search(question)
    people=list(patient_ids.NAMED_FORMAT.finditer(question))
    encounters=list(ENCOUNTER.finditer(question))
    claims=list(CLAIM.finditer(question))
    cutoffs=list(follow_up_intent.CUTOFF.finditer(question))
    kinds=[kind for kind,pattern in TOPICS.items() if pattern.search(question)]
    if not anchor or len(people)!=1 or len(encounters)!=1 or len(cutoffs)!=1 or len(kinds)!=1:
        return None
    view,=kinds
    if len(claims)!=int(view in ('billing','actuarial')):
        return None
    cutoff=cutoffs[0][1]
    if not evidence_contract.valid_day(cutoff) or follow_up_intent.DATE.findall(question)!=[cutoff]:
        return None
    masked=question
    for match in sorted([*people,*encounters,*claims,*cutoffs],key=lambda item:item.start(),reverse=True):
        masked=masked[:match.start()]+' '+masked[match.end():]
    if re.search(r'\d',masked) or not primary_findings.covers(masked,REQUEST_WORDING):
        return None
    return dict(patient=people[0].group(),encounter=encounters[0][1].casefold(),
                claim=claims[0][1].upper() if claims else 'none',view=view,cutoff=cutoff)


def _pick_latest(rows, identity):
    grouped={}
    for row in rows:
        key=identity(row['body']) if callable(identity) else row['body'].get(identity)
        if not key:
            continue
        sort=(row['available'],row['body'].get('recorded_time') or row['body'].get('signed_time') or '')
        seen=grouped.get(key)
        if seen is None or sort>seen[0]:
            grouped[key]=(sort,[row])
        elif sort==seen[0]:
            seen[1].append(row)
    return [row for _,versions in grouped.values() for row in versions]


def _cite(row,field,excerpt,ref=None):
    return dict(record_id=row['id'],source_id=ref or row['id'],date=row['event'],available_date=row['available'],
                title=ref or row['stream'],field=field,excerpt=excerpt)


def _clinical(notes, steps):
    notes=[r for r in _pick_latest(notes,'note_id')
           if r['body'].get('note_status') in ('signed','final','amended','corrected') and r['body'].get('text')]
    if not notes:
        return 'No linked signed discharge summary was available by the cutoff.',[],[]
    refs=[]
    for note in notes:
        body=note['body']
        spans=[text for text in note_sentences.split(body['text'],uppercase_start=True) if FOLLOW_UP.search(text)]
        if not spans:
            continue
        records=[{'record_id':note['id'],'text':body['text'],'title':body.get('source_document_id'),
                  'date':note['event'],'kind':'discharge summary'}]
        proposal,step=medgemma_evidence.read(
            'Which follow-up did the discharge team request, and what does the note say about booking or confirmation? '
            'Select both the plan and any statement that the appointment was not yet booked or confirmed.',records)
        if step:
            selected={(rid,value) for _,rid,value in proposal or ()}
            step['accepted']=selected=={(note['id'],span) for span in spans}
            steps.append(step)
            if step['accepted']:
                spans=[value for _,_,value in proposal]
        refs.extend(_cite(note,'text',text,body.get('source_document_id')) for text in spans)
    if not refs:
        return 'The linked discharge summaries do not establish a follow-up plan.',[],[]
    return 'Documented discharge follow-up: '+' '.join(ref['excerpt'] for ref in refs),refs,[]


def _money(cents):
    return f'${Decimal(cents)/100:,.2f}'


def _financial(rows,episode,params):
    admit=(episode['body'].get('start_time') or '')[:10]
    end=(episode['body'].get('end_time') or '')[:10]
    requested=params['claim']
    roots=[r for r in rows if (r['body'].get('payer_claim_id') or '').upper()==requested]
    if not roots:
        return None,[],[],['No adjudication for the named claim was received by the cutoff.']
    payers={r['body'].get('payer_id') for r in roots}
    if not admit or not end or len(payers)!=1 or None in payers:
        return None,[],[],['The institutional claim cannot be bound to one payer and completed stay.']
    payer,=payers
    if any(r['body'].get('payer_id')!=payer or not r['body'].get('service_from')
           or not r['body'].get('service_to') or not r['body']['service_from']<=end
           or not r['body']['service_to']>=admit for r in rows):
        return None,[],[],['A claim event does not overlap the named episode for the same payer.']
    rows=sorted(rows,key=lambda row:(row['available'],row['body'].get('adjudication_sequence') or 0,row['id']))
    table, refs, flags=[],[],[]
    running=0
    for row in rows:
        payload=row['body']
        name=payload['payer_claim_id']
        status=payload.get('claim_status')
        raw=payload.get('paid_amount')
        cents=int((Decimal(str(raw))*100).quantize(Decimal('1'),rounding=ROUND_HALF_UP)) if raw is not None else None
        sign_valid=(status=='paid' and cents is not None and cents>=0
                    or status in ('reversed','recouped','voided') and cents is not None and cents<=0
                    or status in ('denied','denied_upheld') and cents==0)
        if not sign_valid:
            flags.append('A claim event lacks a usable signed payment amount.')
        else:
            running+=cents
        refs.append(_cite(row,'paid_amount',raw,name))
        table.append((row['id'],name,status,row['available'],cents,payload.get('carc')))
    return None if flags else running,table,refs,list(dict.fromkeys(flags))


def _exposure(rows,payer,month):
    year,number=map(int,month.split('-'))
    width=monthrange(year,number)[1]
    start=date(year,number,1)
    end=date(year,number,width)
    days=set()
    source=[]
    for row in _pick_latest(rows,lambda body: (body.get('payer_id'),body.get('member_id'),body.get('plan_id'),body.get('coverage_start'))):
        body=row['body']
        if body.get('payer_id')!=payer or not body.get('coverage_start'):
            continue
        lower=max(start,date.fromisoformat(body['coverage_start'][:10]))
        upper=min(end,date.fromisoformat(body['coverage_end'][:10])) if body.get('coverage_end') else end
        if lower<=upper:
            days.update(lower+timedelta(days=n) for n in range((upper-lower).days+1))
            source.append(_cite(row,'coverage_start',body['coverage_start']))
    return len(days),width,source


def _render(question,params,rows,hit,sql,steps):
    who=params['patient']
    groups={}
    for rid,stream,event,available,body in rows:
        groups.setdefault(stream,[]).append(dict(id=rid,stream=stream,event=event,available=available,body=json.loads(body)))
    episodes=_pick_latest(groups.get('encounters',[]),'encounter_id')
    if len(episodes)!=1:
        issue='No unique received inpatient encounter matches the requested patient and reference.'
        return primary_findings.deliver(question,[who],OPERATION,{},None,issue,[],
            'Checked the exact received encounter identifier.',unmet=[issue])
    episode,=episodes
    body=episode['body']
    view=params['view']
    code=body.get('source_fhir_reference')
    admit=(body.get('start_time') or '')[:10] or None
    discharge=(body.get('end_time') or '')[:10] or None
    disposition=body.get('disposition')
    data={'Patient':who,'Encounter':code,'As of':params['cutoff'],'Admission':admit,'Discharge':discharge,
          'Disposition':disposition,'Status':body.get('status')}
    closure=body.get('status')=='completed' and discharge is not None and discharge<=params['cutoff']
    refs=[_cite(episode,'end_time',body.get('end_time'),code)]
    root=f"Received inpatient encounter {code} starts {admit or 'on an undocumented date'}."
    root+=f" Discharge {discharge} was documented with destination {disposition or 'unrecorded'}." if closure else ' A completed discharge was not established.'
    findings=[('episode',root,list(refs),True)]
    tables=[]
    if view=='clinical':
        text, evidence, misses=_clinical(groups.get('notes',[]),steps)
        findings.append(('follow_up',text,evidence,not misses))
        data['Follow-up evidence']=[row['excerpt'] for row in evidence]
    elif view=='admin':
        month=discharge[:7] if closure else None
        wording=(f'The stay contributes one completed inpatient discharge to {month}.' if closure
                 else 'There is no verified completed inpatient discharge contribution by this cutoff.')
        findings.append(('reporting',wording,refs.copy(),True))
        data.update({'Reporting month':month,'Completed inpatient discharge contribution':int(closure)})
    else:
        net,events,citations,misses=_financial(groups.get('payer_medical_claims',[]),episode,params)
        text=(f'Received signed payer-paid total is {_money(net)} across {len(events)} adjudication events.'
              if net is not None else misses[0])
        data.update({'Adjudication events':len(events),'Signed payer-paid cents':net,'Last received status':events[-1][2] if events else None})
        findings.append(('adjudications',text,citations,not misses))
        tables.append(primary_findings.table('Original adjudications',
                     ('Record ID','Claim ID','Status','First available','Signed paid cents','CARC'),events))
        if view=='actuarial':
            month=discharge[:7] if closure else None
            used_payers={row['body'].get('payer_id') for row in groups.get('payer_medical_claims',[])}
            payer=next(iter(used_payers)) if len(used_payers)==1 else None
            coverage=_exposure(groups.get('enrollment_spans',[]),payer,month) if payer and month else (0,0,[])
            days,width,coverage_refs=coverage
            contribution=int((Decimal(net)*width/days).quantize(Decimal('1'),rounding=ROUND_HALF_UP)) if days and net is not None else None
            text=(f'The discharge-month coverage is {days}/{width} days. Observed episode paid contribution per covered member-month is '
                  f'{_money(contribution)}. This uses received payments through the cutoff.' if contribution is not None else
                  'Paid contribution per covered member-month is unresolved without complete signed payment and enrollment evidence.')
            data.update({'Exposure month':month,'Covered days':days if coverage_refs else None,'Calendar days':width or None,
                         'Paid cents per covered member-month':contribution})
            findings.append(('paid_exposure',text,coverage_refs,contribution is not None))
    cited=[]
    citations_by_field={}
    headlines=[]
    checklist=[]
    display=[]
    for key,text,records,done in findings:
        numbers=[]
        for record in records:
            identity=(record['record_id'],record['field'],record['excerpt'])
            if identity not in citations_by_field:
                number=len(cited)+1
                citations_by_field[identity]=number
                cited.append({'number':number,**record})
            numbers.append(citations_by_field[identity])
        headlines.append(text+''.join(f' [{n}]' for n in numbers))
        checklist.append({'id':key,'request':text,'status':'resolved' if done else 'unresolved',
                          'evidence_ids':[row['record_id'] for row in records]})
        display.append({'finding':text,'citations':numbers})
    required=[item['id'] for item in checklist]
    ask_context.evidence_checklist(OPERATION,params,checklist,cohort=[who],required=required)
    tables.insert(0,primary_findings.table('Hospitalization lifecycle',tuple(data),[data.values()]))
    unmet=[item['request'] for item in checklist if item['status']=='unresolved']
    out=primary_findings.deliver(question,[who],OPERATION,{},None,' '.join(headlines),tables,
        'Read the requested original inpatient episode and its separately scoped chart or payer evidence.',rows=[data],unmet=unmet)
    out['answer']['sources']=list(dict.fromkeys(row['record_id'] for row in cited))
    out['record_citations']={'sources':cited,'findings':display}
    out['planner_receipt']['steps']=[{'component':'native_sql','operation':OPERATION,'outcome':'verified'},*steps]
    if hit:
        out['planner_receipt']['steps'].append({'component':'bottling','outcome':'matched','bottle_id':hit['id']})
        out['planner_receipt']['recipe']={'bottle_id':hit['id'],'sql':sql,'params':params}
        if not unmet:
            out['planner_receipt']['final_tier']='bottles'
            if not evaluation.active() and not ledger.hosted():
                with closing((book:=bottles.Bottles()).db):
                    book.used(hit['id'],question,params)
    return out


def answer(question):
    params=bind(question)
    if params is None or store.mapping():
        return None
    try:
        with closing(store.connect()) as database:
            people=patient_ids.find(database,question)
            if len(people)!=1 or people[0]['status']!='found' or params['cutoff']>store.as_of(database):
                issue='The requested patient or availability cutoff could not be verified in this snapshot.'
                return primary_findings.deliver(question,[],OPERATION,{},None,issue,[],issue,unmet=[issue])
            params['patient']=people[0]['patient_id']
            if ask_context.bind_execution_scope(OPERATION,**params):
                return None
            hit=None
            if os.environ.get('AGERE_BOTTLED','on')=='on':
                workflow=structured_workflows.Workflow(WORKFLOW,SQL,params,GRAIN)
                with closing((book:=bottles.Bottles()).db):
                    matched=book.match(TEMPLATE.format_map(params),statuses=('validated_native',),native_workflow=workflow)
                    if matched and matched[1]==params:
                        hit=matched[0]
            sql=hit['sql'] if hit else SQL
            rows=primary_findings.read(database,sql,params,[params['patient']])
        return _render(question,params,rows,hit,sql,[])
    except (sqlite3.Error,OverflowError,ValueError,ArithmeticError):
        issue='The requested received records could not be reconciled in this workspace.'
        return primary_findings.deliver(question,[],OPERATION,{},None,issue,[],issue,unmet=[issue])
