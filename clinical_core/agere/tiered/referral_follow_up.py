"""Read EHR referral completion and received billing evidence at one cutoff."""
from contextlib import closing
from datetime import date
import os
import re
import sqlite3

from ..clinical import ask_context, evaluation, patient_ids
from . import bottles, ledger, primary_findings, source_composition, store, structured_workflows

REFERRAL = re.compile(r'\b([a-z][a-z-]+)\s+referral\b(?:\s+(ServiceRequest/[\w.-]+))?', re.I)
WORKFLOW = 'received_fhir_referral_timeline/1'
GRAIN = ('referral_record_id','linked_record_id')
TEMPLATE = 'verify referral timeline for {patient} specialty {specialty} cutoff {cutoff}'
NO_REFERENCE = 'all'  # A literal FHIR reference always includes the resource type.
METHOD = ('Read the chart and payer evidence separately for the same patient using the requested '
          'service period and availability cutoff.')

# Order and encounter versions are linked in the received stream. Appointment
# versions have an explicit sequence because their native import retains each
# status event. Rank versions only after applying the availability cutoff.
CHART_SQL = """
WITH versions AS (
    SELECT record_id,stream,event_date,available_date,payload FROM record
    WHERE patient_id=:patient AND available_date<=:cutoff
      AND stream IN ('service_requests','appointments','encounters')
    UNION ALL
    SELECT record_id,stream,event_date,available_date,payload FROM retired_source_record
    WHERE patient_id=:patient AND available_date<=:cutoff
      AND stream IN ('service_requests','appointments','encounters')
), projected AS (
    SELECT record_id,stream,event_date,available_date,payload,
           json_extract(payload,'$.source_system') AS source,
           json_extract(payload,'$.source_fhir_reference') AS reference,
           json_extract(payload,'$.source_fhir_status') AS status,
           row_number() OVER (
               PARTITION BY stream,json_extract(payload,'$.source_system'),json_extract(payload,'$.source_fhir_reference')
               ORDER BY available_date DESC,coalesce(json_extract(payload,'$.version_seq'),-1) DESC,
                        json_extract(payload,'$.recorded_time') DESC,record_id DESC) AS version_rank
    FROM versions WHERE json_type(payload,'$.source_fhir_reference')='text'
), current_records AS (
    SELECT record_id,stream,event_date,available_date,payload,source,reference,status
    FROM projected WHERE version_rank=1
), referrals AS (
    SELECT * FROM current_records
    WHERE stream='service_requests' AND status<>'entered-in-error'
      AND event_date<=:cutoff AND (:reference='all' OR reference=:reference)
      AND instr(' '||lower(json_extract(payload,'$.name'))||' ',' '||:specialty||' ')>0
      AND (json_extract(payload,'$.source_fhir_is_referral')=1 OR :reference IS NOT NULL)
)
SELECT r.record_id,r.reference,r.status,r.event_date,r.available_date,
       e.record_id,e.reference,e.status,
       CASE WHEN e.stream='appointments' THEN json_extract(e.payload,'$.scheduled_date') ELSE e.event_date END,
       e.available_date,e.stream
FROM referrals r LEFT JOIN current_records e ON e.source=r.source
  AND e.stream IN ('appointments','encounters')
  AND EXISTS (SELECT 1 FROM json_each(e.payload,'$.source_fhir_links.basedOn') j WHERE j.value=r.reference)
ORDER BY r.record_id,e.available_date,e.event_date,e.record_id LIMIT 65
"""


def bind(question):
    referral=list(REFERRAL.finditer(question))
    people={m[0] for m in patient_ids.NAMED_FORMAT.finditer(question)}
    cutoff=source_composition.unique(source_composition.CUTOFF.pattern,question)
    window=source_composition.unique(source_composition.WINDOW.pattern,question)
    if (len(people)!=1 or len(referral)!=1 or not cutoff or not window
            or not re.search(r'\bcomplet(?:e|ed|ion)\b',question,re.I)
            or not re.search(r'\b(?:count|how many)\b[^.!?]*\bclaim headers?\b',question,re.I)):
        return None
    dates={cutoff,*window}
    if set(re.findall(source_composition.DAY,question))!=dates:
        return None
    patient,=people
    specialty,reference=referral[0].groups()
    wording=REFERRAL.sub('',question)
    for literal in (patient,*dates):
        wording=wording.replace(literal,'')
    if not primary_findings.covers(wording,'patient completed complete completion count received medical claim headers '
            'header service dates cite original chart referral records'):
        return None
    try:
        if not date.fromisoformat(window[0])<=date.fromisoformat(window[1])<=date.fromisoformat(cutoff):
            return None
    except ValueError:
        return None
    return dict(patient=patient,cutoff=cutoff,start=window[0],end=window[1],specialty=specialty.casefold(),reference=reference or NO_REFERENCE)


def source(record,reference,status,day,field='source_fhir_status'):
    return {'record_id':record,'source_id':reference,'field':field,'date':day,'excerpt':status,'title':reference}


def chart_finding(rows,bindings):
    cutoff=bindings['cutoff']
    orders={row[0]:row for row in rows}
    if not orders:
        return f'No matching referral was available by {cutoff}. The chart does not establish attendance.', [], []
    references=sorted({row[1] for row in rows})
    if len(orders)>1:
        message=f'Multiple referrals match. Specify which referral to use: {", ".join(references)}.'
        return message, [source(*row[:4]) for row in orders.values()], [message]
    initial=source(*rows[0][:4])
    events=[row for row in rows if row[5]]
    complete=[row for row in events if row[10]=='encounters' and row[7]=='finished' and row[8] and row[8]<=cutoff]
    if complete:
        days=', '.join(sorted({row[8] for row in complete}))
        return f'The chart documents a completed referral visit on {days}.', [initial,*(source(*row[5:9]) for row in complete)], []
    appointments=[row for row in events if row[10]=='appointments']
    retracted=[row for row in events if row[10]=='encounters' and row[7]=='entered-in-error' and row[8] and row[8]<=cutoff]
    text=f'No completed visit for this referral was documented by {cutoff}.'
    if appointments:
        labels={'noshow':'no-show','entered-in-error':'entered in error'}
        text+=' Linked appointment status: '+', '.join(
            f'{labels.get(row[7],row[7])}'+(f' for {row[8]}' if row[8] else '') for row in appointments)+'.'
    if retracted:
        text+=' A linked encounter was marked entered-in-error by the cutoff.'
    return text, [initial,*(source(*row[5:9]) for row in (*appointments,*retracted))], []


def answer(question):
    bindings=bind(question)
    if bindings is None or store.mapping():
        return None
    who=bindings['patient']
    operation='native_referral_follow_up'
    with closing(store.connect()) as db:
        subjects=patient_ids.find(db,question)
        if len(subjects)!=1 or subjects[0]['status']!='found':
            reason='The named patient could not be verified in this workspace.'
            return primary_findings.deliver(question,[who],operation,{},None,reason,[],METHOD,unmet=[reason])
        as_of=store.as_of(db)
        if bindings['cutoff']>as_of:
            reason=f"The requested cutoff is later than the available snapshot ({as_of})."
            return primary_findings.deliver(question,[who],operation,{},None,reason,[],METHOD,unmet=[reason])
        bindings['patient']=who=subjects[0]['patient_id']
        if ask_context.bind_execution_scope(operation,**bindings):
            return None
        chart_params={key:bindings[key] for key in ('patient','specialty','cutoff','reference')}
        match=None
        if chart_params['reference']==NO_REFERENCE and os.environ.get('AGERE_BOTTLED','on')=='on':
            workflow=structured_workflows.Workflow(WORKFLOW,CHART_SQL,chart_params,GRAIN)
            book=bottles.Bottles()
            with closing(book.db):
                match=book.match(TEMPLATE.format_map(chart_params),statuses=('validated_native',),native_workflow=workflow)
                if match and match[1]!=chart_params:
                    match=None
        try:
            chart=primary_findings.read(db,match[0]['sql'] if match else CHART_SQL,chart_params,[who])
            claims,problem=source_composition.observation(db,source_composition.HEADERS,bindings)
        except (OverflowError,sqlite3.Error):
            return None
    if len(chart)==65:
        reason='More than 64 records match the referral scope. A specific referral record is needed.'
        chart_text, chart_sources, missing=reason,[],[reason]
    else:
        chart_text,chart_sources,missing=chart_finding(chart,bindings)
    billing=source_composition.summarize(source_composition.HEADERS,claims,problem)
    if problem:
        missing.append(problem)
    ask_context.evidence_checklist(operation,bindings,[
        {'id':'clinical','request':'Referral completion','status':'unresolved' if len(chart)==65 or len({r[0] for r in chart})>1 else 'resolved',
         'evidence_ids':[row['record_id'] for row in chart_sources]},
        {'id':'billing','request':'Received claims','status':'unresolved' if problem else 'resolved',
         'evidence_ids':[row[0] for row in claims or ()]},
    ],cohort=[who])
    cited=[]
    findings=[]
    for text,items in ((chart_text,chart_sources),(billing,[source(rid,rid,status,day,'claim_status')
                                                           for rid,day,status in claims or [] if status])):
        numbers=list(range(len(cited)+1,len(cited)+len(items)+1))
        cited.extend({'number':number,**item} for number,item in zip(numbers,items))
        findings.append({'finding':text,'citations':numbers})
    headline=' '.join(f['finding']+''.join(f' [{n}]' for n in f['citations']) for f in findings)
    headline+=' Billing evidence is separate from chart confirmation of attendance.'
    tables=[primary_findings.table('Original referral and visit evidence',
             ('Record ID','Source reference','Status','Date'),
             ((s['record_id'],s['source_id'],s['excerpt'],s['date']) for s in chart_sources))]
    if claims is not None:
        tables.append(primary_findings.table('Original received claim headers',source_composition.HEADERS.columns,claims))
    out=primary_findings.deliver(question,[who],operation,{},None,headline,tables,METHOD,unmet=missing)
    out['answer']['sources']=list(dict.fromkeys(s['record_id'] for s in cited))
    out['record_citations']={'sources':cited,'findings':findings}
    out['planner_receipt']['steps']=[{'component':'native_sql','operation':operation,'outcome':'verified','usd':0}]
    if match:
        out['planner_receipt']['steps'].append({'component':'bottling','outcome':'matched','bottle_id':match[0]['id']})
        out['planner_receipt']['recipe']={'bottle_id':match[0]['id'],'sql':match[0]['sql'],'params':chart_params}
        if not missing:
            out['planner_receipt']['final_tier']='bottles'
            if not evaluation.active() and not ledger.hosted():
                book=bottles.Bottles()
                with closing(book.db):
                    book.used(match[0]['id'],question,chart_params)
    return out
