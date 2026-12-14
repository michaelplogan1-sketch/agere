"""Return scoped original note findings for reviewed clinical evidence tasks."""
from contextlib import closing
import json
import os
import re
import sqlite3
import subprocess
from time import monotonic

from ..clinical import ask_context, evidence_contract, evaluation, follow_up_intent, medgemma_model, patient_ids
from . import bottles, ledger, note_sentences, primary_findings, store, structured_workflows

WORKFLOW='typed_clinical_note_evidence/1'
OPERATION='native_clinical_note_evidence'
TEMPLATE='clinical note evidence for {patient} note {note} topic {topic} cutoff {cutoff}'
GRAIN=('record_id',)
NOTE=re.compile(r'\bDocumentReference/([a-z0-9][a-z0-9.-]{0,63})\b', re.I)
REQUEST=re.compile(r'\b(?:what (?:does|did) (?:the )?(?:chart|note|record) (?:say|record|document|show)'
                   r'|quote (?:the )?(?:chart|note|record)(?: wording)?'
                   r'|what (?:is|was) documented)\s+about\s+(?P<topic>[^.!?;]+)',re.I)
CITATIONS=re.compile(r'\b(?:cite|link to)\s+(?:the )?(?:exact |original |source )*(?:note|record)s?\b',re.I)
FRAMING=re.compile(r'(?:\s|[?.,;:\-]|\b(?:for (?:the )?patient|in|from|using|for|please)\b)+',re.I)

# Topic labels are reviewed routing and source-selection cues. Evidence comes from received notes.
TOPICS={
 'medication_use': (r'medication use|taking the prescription|started the medication|taking the medicine', r'\b(?:taking|started|missed dose)\b'),
 'administration': (r'medication administration|dose given or held|whether the dose was given|medication given or held',r'\b(?:dose|administered|MAR|held)\b'),
 'allergy': (r'allergy and reaction|listed allergy|allergic reaction|medication reaction',r'\b(?:allergy|allergic|hives|rash)\b'),
 'lab_correction': (r'corrected lab result|updated lab result|lab correction|replacement lab value',r'\b(?:corrected|supersed\w+|repeat specimen)\b'),
 'imaging': (r'imaging impression|scan conclusion|radiology finding|imaging result status',r'\b(?:impression|radiology|scan|imaging)\b'),
 'oxygen': (r'oxygen requirement|supplemental oxygen|oxygen support|breathing support',r'\b(?:oxygen|nasal cannula|room air)\b'),
 'mobility': (r'mobility assistance|transfer assistance|help moving to the chair|walking assistance',r'\b(?:transfer|walker|ambulat\w+|mobil\w+)\b'),
 'wound': (r'wound and dressing|wound check|dressing status|wound appearance',r'\b(?:wound|dressing|incision)\b'),
 'nutrition': (r'swallow and diet|oral intake restrictions|diet and swallowing|approved diet',r'\b(?:swallow\w*|diet|oral intake)\b'),
 'symptom': (r'symptom onset|when symptoms began|symptom timing|initial symptom report',r'\b(?:onset|began|symptoms?|denied chest pain)\b'),
 'referral': (r'referral status|specialist appointment|whether the referral happened|specialist follow-up status',r'\b(?:referral|specialist|consultation)\b'),
 'aftercare': (r'return precautions|when to call for help|discharge instructions|signs to report',r'\b(?:return precautions|call for|contact the clinic|return for)\b'),
 'preferences': (r'care preferences|advance care choices|stated treatment preference|documented goals of care',r'\b(?:goals of care|preference|resuscitation|advance directive)\b'),
 'social': (r'access barriers|transportation and access|transport barriers|practical barriers to care',r'\b(?:transport\w*|access barrier|housing|food insecurity)\b'),
 'device': (r'catheter status|line and drain status|device removal|drain status',r'\b(?:catheter|drain|central line)\b'),
 'procedure': (r'procedure status|whether the procedure happened|documented procedure|procedure completion',r'\b(?:procedure|biopsy|endoscopy)\b'),
}
SEED={key:pattern.split('|',1)[0] for key,(pattern,_) in TOPICS.items()}
READER_SCHEMA=json.dumps({'type':'object','required':['ids'],'additionalProperties':False,
    'properties':{'ids':{'type':'array','items':{'type':'integer'},'maxItems':8}}})
READER_INSTRUCTIONS=(
    'From this clinical note, choose the indices of all sentences that directly document the topic. '
    'The topic describes what to find, and other sentences can be incidental. Keep explicit negative and uncertain '
    'findings. Report only indices of original sentences. Use an empty list when there is no relevant sentence.'
)

SQL="""
WITH candidates AS (
  SELECT record_id,event_date,available_date,payload FROM record
  WHERE stream='notes' AND patient_id=:patient AND available_date<=:cutoff AND event_date<=:cutoff
  AND lower(json_extract(payload,'$.source_document_id'))='documentreference/'||:note
  UNION ALL
  SELECT record_id,event_date,available_date,payload FROM retired_source_record
  WHERE stream='notes' AND patient_id=:patient AND available_date<=:cutoff AND event_date<=:cutoff
  AND lower(json_extract(payload,'$.source_document_id'))='documentreference/'||:note
)
SELECT * FROM candidates WHERE :topic<>''
ORDER BY available_date DESC,json_extract(payload,'$.recorded_time') DESC,record_id
"""


def bind(question, *, seed=False):
    patient=list(patient_ids.NAMED_FORMAT.finditer(question))
    references=list(NOTE.finditer(question))
    cutoff=list(follow_up_intent.CUTOFF.finditer(question))
    request=list(REQUEST.finditer(question))
    if not all(len(matches)==1 for matches in (patient,references,cutoff,request)):
        return None
    start=cutoff[0][1]
    if not evidence_contract.valid_day(start) or follow_up_intent.DATE.findall(question)!=[start]:
        return None
    matches=[record for record in (*patient,*references,*cutoff,*request)]
    if sum(m.end()-m.start() for m in matches)!=len({i for m in matches for i in range(m.start(),m.end())}):
        return None
    rest=question
    for match in sorted(matches,key=lambda m:m.start(),reverse=True):
        rest=rest[:match.start()]+' '+rest[match.end():]
    if not FRAMING.fullmatch(CITATIONS.sub(' ',rest)):
        return None
    term=request[0]['topic'].strip()
    topic=[key for key,(aliases,_) in TOPICS.items() if re.fullmatch(SEED[key] if seed else aliases,term,re.I)]
    if len(topic)!=1:
        return None
    return dict(patient=patient[0].group(),note=references[0][1].casefold(),topic=topic[0],cutoff=start)


def _read(row,topic,steps):
    rid,event,available,raw=row
    body=json.loads(raw)
    text=body.get('text')
    if body.get('note_status') not in ('signed','final','amended','corrected') or not isinstance(text,str):
        return [],body
    sentences=note_sentences.split(text,uppercase_start=True)
    relevant=[i for i,span in enumerate(sentences,1) if re.search(TOPICS[topic][1],span,re.I)]
    if not relevant or len(relevant)>8:
        return [],body
    identity=medgemma_model.configured() if os.environ.get('AGERE_MEDGEMMA_CLINICAL_READING')=='on' else None
    if identity and 1<=len(sentences)<=20 and len(text)<=4000:
        started=monotonic()
        status='insufficient'
        try:
            packet={'topic':SEED[topic],'sentences':[{'id':i,'text':span} for i,span in enumerate(sentences,1)]}
            proposal=medgemma_model.complete(identity,READER_INSTRUCTIONS,packet,READER_SCHEMA,
                                              context=2048,max_tokens=56,timeout=8)
            indices=proposal.get('ids') if isinstance(proposal,dict) else None
            if (isinstance(indices,list) and all(type(i) is int for i in indices)
                    and len(set(indices))==len(indices) and sorted(indices)==relevant):
                relevant=sorted(indices)
                status='verified'
        except medgemma_model.ReaderDeferred:
            status='deferred'
        except (OSError, subprocess.SubprocessError, ValueError, TypeError):
            status='unavailable'
        steps.append({'component':'medgemma2','operation':'clinical_note_topic','record_id':rid,'status':status,
                      'accepted':status=='verified','seconds':round(monotonic()-started,3),'paid_calls':0})
    return [sentences[i-1] for i in relevant],body


def answer(question):
    params=bind(question)
    if not params or store.mapping():
        return None
    op=OPERATION
    who=params['patient']
    with closing(store.connect()) as db:
        people=patient_ids.find(db,question)
        if len(people)!=1 or people[0]['status']!='found' or params['cutoff']>store.as_of(db):
            issue='The named chart or cutoff could not be verified.'
            return primary_findings.deliver(question,[],op,{},None,issue,[],issue,unmet=[issue])
        who=params['patient']=people[0]['patient_id']
        if ask_context.bind_execution_scope(op,**params):
            return None
        hit=None
        if os.environ.get('AGERE_BOTTLED','on')=='on':
            workflow=structured_workflows.Workflow(WORKFLOW,SQL,params,GRAIN)
            with closing((book:=bottles.Bottles()).db):
                match=book.match(TEMPLATE.format_map(params),statuses=('validated_native',),native_workflow=workflow)
                if match and match[1]==params:
                    hit=match[0]
        try:
            rows=primary_findings.read(db,hit['sql'] if hit else SQL,params,[who])
        except (sqlite3.Error,OverflowError,store.RecipeError):
            rows=[]
    steps=[{'component':'native_sql','operation':op,'outcome':'checked'}]
    ambiguous=len({json.loads(row[3]).get('source_system') for row in rows})>1
    if len(rows)>1 and rows[0][2]==rows[1][2]:
        ambiguous |= (json.loads(rows[0][3]).get('recorded_time')==json.loads(rows[1][3]).get('recorded_time'))
    if not rows or ambiguous:
        issue='A unique received version of the named note could not be verified at this cutoff.'
        return primary_findings.deliver(question,[who],op,{},None,issue,[],issue,unmet=[issue])
    rid,event,available,_=rows[0]
    spans,body=_read(rows[0],params['topic'],steps)
    if not spans:
        issue='The named note does not establish the requested finding.'
        return primary_findings.deliver(question,[who],op,{},None,issue,[],issue,unmet=[issue])
    refs=[{'number':i,'record_id':rid,'source_id':body['source_document_id'],'date':event,
           'available_date':available,'field':'text','excerpt':span} for i,span in enumerate(spans,1)]
    headline=' '.join(f'{span} [{i}]' for i,span in enumerate(spans,1))
    ask_context.evidence_checklist(op,params,[{'id':params['topic'],'request':'Original clinical note wording',
        'status':'resolved','evidence_ids':[rid]}],cohort=[who],required=[params['topic']])
    out=primary_findings.deliver(question,[who],op,{},None,headline,
        [primary_findings.table('Original clinical note evidence',('Record ID','First available','Exact wording'),
          [(rid,available,span) for span in spans])],'Read the named original above the task-specific evidence check.')
    out['answer']['sources']=[rid]
    out['record_citations']={'sources':refs,'findings':[{'finding':span,'citations':[i]} for i,span in enumerate(spans,1)]}
    out['planner_receipt']['steps']=steps
    if hit:
        out['planner_receipt'].update(final_tier='bottles',recipe={'bottle_id':hit['id'],'sql':hit['sql'],'params':params})
        steps.append({'component':'bottling','outcome':'matched','bottle_id':hit['id']})
        if not evaluation.active() and not ledger.hosted():
            with closing((book:=bottles.Bottles()).db):
                book.used(hit['id'],question,params)
    return out
