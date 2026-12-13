"""Read documented medication use and time-bound payer evidence separately."""
from contextlib import closing
from datetime import date
import json
import os
import re
import sqlite3
import subprocess
from time import monotonic

from ..clinical import ask_context, evaluation, medgemma_model, patient_ids
from . import bottles, ledger, note_sentences, primary_findings, store, structured_workflows

WORKFLOW = 'received_medication_followup/1'
OPERATION = 'native_medication_followup'
GRAIN = ('stream','record_id')
TEMPLATE = 'review medication follow-up for {patient} medication {drug} service {start} through {end} cutoff {cutoff}'
DAY = r'20\d{2}-\d{2}-\d{2}'
CUTOFF = re.compile(r'\b(?:as of|by|available by|known on) ('+DAY+r')\b',re.I)
WINDOW = re.compile(r'\b(?:fills? (?:dated|dates)|service dates?) ('+DAY+r') (?:through|to) ('+DAY+r')\b',re.I)
DRUG = r"[A-Za-z][A-Za-z0-9-]{1,48}"
REVIEW = re.compile(r'\bmedication follow[- ]up for ('+DRUG+r')\b',re.I)
USE = re.compile(r'\b(?:started|taking|using|takes) (?:taking )?('+DRUG+r')\b',re.I)
METHOD = ('Read each named patient’s received order, original chart wording and payer transactions at the stated cutoff. '
          'A payer payment is separate from documented medication use.')

SQL = """
WITH received AS (
    SELECT record_id,stream,event_date,available_date,payload FROM record
    WHERE patient_id=:patient AND available_date<=:cutoff AND event_date<=:cutoff
      AND stream IN ('medication_orders','notes','payer_pharmacy_claims')
    UNION ALL
    SELECT record_id,stream,event_date,available_date,payload FROM retired_source_record
    WHERE patient_id=:patient AND available_date<=:cutoff AND event_date<=:cutoff
      AND stream IN ('medication_orders','notes','payer_pharmacy_claims')
), versioned AS (
    SELECT *,row_number() OVER (
        PARTITION BY stream,coalesce(json_extract(payload,'$.prescription_id'),
           json_extract(payload,'$.note_id'),record_id)
        ORDER BY available_date DESC,json_extract(payload,'$.recorded_time') DESC,record_id DESC
    ) AS rank FROM received
)
SELECT stream,record_id,event_date,available_date,payload FROM versioned
WHERE rank=1 AND (
    (stream='medication_orders' AND lower(trim(json_extract(payload,'$.medication_name')))=:drug)
    OR (stream='notes' AND (json_extract(payload,'$.note_status') IN ('signed','final','amended','corrected')
         OR json_extract(payload,'$.note_status') IS NULL)
        AND json_type(payload,'$.text')='text')
    OR (stream='payer_pharmacy_claims' AND lower(trim(json_extract(payload,'$.drug_name')))=:drug
        AND event_date BETWEEN :start AND :end)
)
ORDER BY stream,event_date,available_date,record_id
"""
USE_SQL = """
SELECT stream,record_id,event_date,available_date,payload FROM (
    SELECT *,row_number() OVER(PARTITION BY coalesce(json_extract(payload,'$.note_id'),record_id)
        ORDER BY available_date DESC,json_extract(payload,'$.recorded_time') DESC,record_id DESC) AS version
    FROM (
        SELECT record_id,stream,event_date,available_date,payload FROM record
        WHERE patient_id=:patient AND stream='notes' AND event_date<=:cutoff AND available_date<=:cutoff
        UNION ALL
        SELECT record_id,stream,event_date,available_date,payload FROM retired_source_record
        WHERE patient_id=:patient AND stream='notes' AND event_date<=:cutoff AND available_date<=:cutoff
    )
) WHERE version=1 AND (json_extract(payload,'$.note_status') IN ('signed','final','amended','corrected')
     OR json_extract(payload,'$.note_status') IS NULL)
ORDER BY event_date,available_date,record_id
"""


def _one(pattern, question):
    values=set(pattern.findall(question))
    return values.pop() if len(values)==1 else None


def bind(question):
    ids=list(dict.fromkeys(m[0] for m in patient_ids.NAMED_FORMAT.finditer(question)))
    cutoff=_one(CUTOFF,question)
    if not cutoff or not 1<=len(ids)<=16:
        return None
    match=_one(REVIEW,question)
    window=_one(WINDOW,question)
    if match and window and re.search(r'\bpaid fills?\b',question,re.I) and re.search(r'\breversals?\b',question,re.I):
        pattern=REVIEW
    elif not window and (match:=_one(USE,question)) and re.search(r'\bchart\b',question,re.I) and not re.search(r'\b(?:fills?|claims?|payer|dispens\w+)\b',question,re.I):
        pattern=USE
    else:
        return None
    dates={cutoff,*(window or ())}
    if set(re.findall(DAY,question))!=dates:
        return None
    wording=pattern.sub('',question)
    for literal in (*ids,*dates):
        wording=wording.replace(literal,'')
    if not primary_findings.covers(wording,'review reconcile medication follow up fills fill dates dated paid reversals reversal '
            'report chart documents documented about use using barriers barrier quote exact cite original records record note '
            'says we know whether started taking took status evidence'):
        return None
    try:
        days=list(map(date.fromisoformat,window or ()))
        if days and not days[0]<=days[1]<=date.fromisoformat(cutoff):
            return None
        date.fromisoformat(cutoff)
    except ValueError:
        return None
    return ids,dict(drug=match.casefold(),cutoff=cutoff,**(dict(zip(('start','end'),window)) if window else {}))


def _source(record_id,day,source_id,field,excerpt):
    return {'record_id':record_id,'date':day,'source_id':source_id,'title':source_id,'field':field,'excerpt':excerpt}


_NOTE_SCHEMA = json.dumps({
    'type':'object','required':['quote','status'],'additionalProperties':False,
    'properties':{'quote':{'type':'string'},'status':{'enum':['taking','not_started','unclear','absent']}},
})
_NOTE_INSTRUCTION = (
    'Read the clinical excerpt as evidence about the named medication. Copy a short, exact quote showing '
    'what the patient has reported about taking it or why they have not started it. Preserve negation. '
    'Choose status taking, not_started, unclear, or absent. If the note is uncertain about starting the drug, '
    'copy the wording of uncertainty and return unclear. Do not infer use from a prescription. Output only JSON.'
)


def _review_quotes(drug, records, candidates, steps):
    if os.getenv('AGERE_MEDGEMMA_CLINICAL_READING')!='on' or len(records)>4:
        return candidates
    identity=medgemma_model.configured()
    if identity is None:
        return candidates
    verified={}
    for rid,text in records:
        if len(text)>3500:
            continue
        started=monotonic()
        matched=[]
        try:
            result=medgemma_model.complete(identity,_NOTE_INSTRUCTION,
                    {'medication':drug,'clinical_excerpt':text},_NOTE_SCHEMA,context=2048,max_tokens=120,timeout=12)
            quote=(result.get('quote') or '').strip() if isinstance(result,dict) else ''
            status=result.get('status') if isinstance(result,dict) else None
            if status in ('taking','not_started','unclear') and len(quote)>=12:
                matched=[item for item in candidates if item['record_id']==rid and quote in item['excerpt']]
            outcome='verified_source_quote' if len(matched)==1 else 'insufficient'
        except medgemma_model.ReaderDeferred:
            outcome='deferred'
        except (OSError,subprocess.SubprocessError,ValueError,TypeError,AttributeError):
            outcome='unavailable'
        steps.append({'component':'medgemma2','operation':'medication_use_and_barriers','record_id':rid,
                      'status':outcome,'accepted':outcome=='verified_source_quote','paid_calls':0,
                      'seconds':round(monotonic()-started,3)})
        if outcome=='verified_source_quote':
            source=matched[0]
            verified[(rid,source['excerpt'])]=source
    # Preserve all relevant original statements, including qualifiers outside
    # a model-selected substring. Never release a generated quote or status.
    return [verified.get((item['record_id'],item['excerpt']),item) for item in candidates]


def _chart(notes, drug, steps):
    pattern=re.compile(r'(?<![\w-])'+re.escape(drug)+r'(?![\w-])',re.I)
    candidates=[]
    records=[]
    for rid,day,payload in notes:
        text=payload.get('text')
        if not text or not pattern.search(text):
            continue
        reference=payload.get('source_document_id') or rid
        records.append((rid,text))
        candidates.extend(_source(rid,day,reference,'text',span) for span in note_sentences.split(text,uppercase_start=True)
                          if pattern.search(span) and span in text)
    if not candidates:
        return [],False
    if len(candidates)>8:
        return [],True
    return _review_quotes(drug,records,candidates,steps),False


def _read_patient(db, who, binding, steps, payer_received):
    use_only='start' not in binding
    params={key:value for key,value in dict(patient=who,**binding).items() if key!='drug' or not use_only}
    sql=USE_SQL if use_only else SQL
    match=None
    if not use_only and os.getenv('AGERE_BOTTLED','on')=='on':
        workflow=structured_workflows.Workflow(WORKFLOW,SQL,params,GRAIN)
        book=bottles.Bottles()
        with closing(book.db):
            match=book.match(TEMPLATE.format_map(params),statuses=('validated_native',),native_workflow=workflow)
        if match and match[1]!=params:
            match=None
    rows=primary_findings.read(db,match[0]['sql'] if match else sql,params,[who])
    notes, claims, orders=[],[],[]
    paid,reversed_={},set()
    incomplete=False
    for stream,rid,day,available,data in rows:
        payload=json.loads(data)
        if stream=='notes':
            notes.append((rid,day,payload))
        elif stream=='medication_orders':
            status=payload.get('order_status') or payload.get('status')
            if status and status!='entered-in-error':
                ref=payload.get('prescription_id') or rid
                orders.append(_source(rid,day,ref,'order_status',status))
        elif stream=='payer_pharmacy_claims':
            state=payload.get('claim_status')
            if state=='paid':
                claim_id=payload.get('rx_claim_id')
                if claim_id:
                    paid[rid]=(payload.get('payer_id'),claim_id,day)
                else:
                    incomplete=True
            if state=='recouped':
                incomplete=True
            if state=='reversed':
                target=payload.get('reverses_record_id')
                if target:
                    reversed_.add(target)
                else:
                    incomplete=True
            if state:
                item=_source(rid,day,payload.get('rx_claim_id') or rid,'claim_status',state)
                item.update(available_date=available,reverses_record_id=payload.get('reverses_record_id'))
                claims.append(item)
    chart, overflow=_chart(notes,binding['drug'],steps)
    incomplete=incomplete or not reversed_<=paid.keys()
    active={key for rid,key in paid.items() if rid not in reversed_}
    count=None if use_only or not payer_received or incomplete else len(active)
    return {'patient':who,'orders':orders,'claims':claims,'chart':chart,'overflow':overflow,
            'active_paid_fills':count,'payer_unresolved':not use_only and count is None,
            'bottle':match[0] if match else None,'params':params}


def answer(question):
    parsed=bind(question)
    if parsed is None or store.mapping():
        return None
    requested,binding=parsed
    operation=OPERATION if 'start' in binding else 'native_medication_use_note'
    steps=[]
    try:
        with closing(store.connect()) as db:
            subjects=patient_ids.find(db,question)
            owners=[entry['patient_id'] for entry in subjects if entry['status']=='found']
            if len(owners)!=len(requested) or len(set(owners))!=len(requested):
                issue='The requested patient list could not be verified.'
                return primary_findings.deliver(question,[],operation,{},None,issue,[],METHOD,unmet=[issue])
            if binding['cutoff']>store.as_of(db):
                issue='The requested cutoff is later than the received snapshot.'
                return primary_findings.deliver(question,owners,operation,{},None,issue,[],METHOD,unmet=[issue])
            scope={key:value for key,value in binding.items() if key!='drug'}
            if any(ask_context.bind_execution_scope(operation,patient=who,**scope) for who in owners):
                return None
            payer_received=db.execute("SELECT 1 FROM record WHERE stream='payer_pharmacy_claims' AND available_date<=? LIMIT 1",
                                      (binding['cutoff'],)).fetchone() is not None
            results=[_read_patient(db,who,binding,steps,payer_received) for who in owners]
    except (OverflowError,sqlite3.Error):
        return None
    citations,findings,unmet,summary,transactions=[],[],[],[],[]
    checklist=[]
    for row in results:
        who=row['patient']
        count=row['active_paid_fills']
        def publish(text,records,status="resolved"):
            numbers=[]
            for item in records:
                number=len(citations)+1
                citations.append({'number':number,**item})
                numbers.append(number)
            findings.append({'finding':text,'citations':numbers})
            checklist.append({'id':str(len(checklist)+1),'request':text,'status':status,
                              'evidence_ids':[item['record_id'] for item in records]})
        if 'start' in binding:
            if row['payer_unresolved']:
                issue=f'{who}: The paid fill count is unresolved in the received pharmacy records.'
                unmet.append(issue)
                publish(issue,row['claims'],'unresolved')
            else:
                publish(f'{who}: {count} recorded paid fill(s) remain after reversals for {binding["start"]} '
                        f'through {binding["end"]} as of {binding["cutoff"]}.',row['claims'])
            if row['orders']:
                status=', '.join(sorted({item['excerpt'] for item in row['orders']}))
                publish(f'{who}: Received order status for {binding["drug"]}: {status}.',row['orders'])
        if row['overflow']:
            unmet.append(f'{who}: More chart detail requires a narrower date or note.')
        chart=' '.join(item['excerpt'] for item in row['chart'])
        publish(f'{who}: Chart wording: {chart}' if chart else
                f'{who}: The received notes do not establish whether the patient is taking {binding["drug"]}.',row['chart'],
                'unresolved' if row['overflow'] else 'resolved')
        summary.append({'Patient':who,'Medication':binding['drug'],'Paid fills after reversals':count,'As of':binding['cutoff'],
                        'Chart wording':chart or None} if 'start' in binding else
                       {'Patient':who,'Medication':binding['drug'],'As of':binding['cutoff'],'Chart wording':chart or None})
        transactions.extend((who,item['record_id'],item['source_id'],item['excerpt'],item['date'],
                             item['available_date'],item['reverses_record_id']) for item in row['claims'])
    headline=' '.join(item['finding']+''.join(f' [{n}]' for n in item['citations']) for item in findings)
    if 'start' in binding:
        headline+=' Payer evidence does not establish that the medication was taken.'
    tables=[primary_findings.table('Medication follow-up',tuple(summary[0]),(r.values() for r in summary))]
    if transactions:
        tables.append(primary_findings.table('Original pharmacy transactions',
                     ('Patient','Record ID','Payer claim ID','Status','Fill date','First available','Reverses record ID'),transactions))
    ask_context.evidence_checklist(operation,binding,checklist,cohort=owners)
    out=primary_findings.deliver(question,owners,operation,{},None,headline,tables,METHOD,rows=summary,unmet=unmet)
    out['answer']['sources']=list(dict.fromkeys(item['record_id'] for item in citations))
    out['record_citations']={'sources':citations,'findings':findings}
    receipt=out['planner_receipt']
    receipt['steps']=[{'component':'native_sql','operation':operation,'outcome':'verified'},*steps]
    matches=[row for row in results if row['bottle']]
    if matches:
        receipt['steps'].append({'component':'bottling','outcome':'matched','bottle_id':matches[0]['bottle']['id'],
                                 'subjects':len(matches)})
    if len(matches)==len(results) and not unmet:
        receipt['final_tier']='bottles'
        if not evaluation.active() and not ledger.hosted():
            book=bottles.Bottles()
            with closing(book.db):
                for row in matches:
                    book.used(row['bottle']['id'],question,row['params'])
    return out
