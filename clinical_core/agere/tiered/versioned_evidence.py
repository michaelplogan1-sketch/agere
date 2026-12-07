"""Execute source-reviewed payment rules and quality measures in normal Ask."""
from contextlib import closing
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import json
import os
import re
import sqlite3

from ...contracts import digest
from ..clinical import ask_context, evaluation
from . import ledger, primary_findings, store


PAYER = r'(?P<entity>c3|community care cooperative|revere health choice)'
YEAR = r'(?P<year>20\d{2})'
MONEY = r'\$(?P<amount>\d+(?:,\d{3})*(?:\.\d{1,2})?)'
MEASURE = r'(?P<measure>CMS(?:122|165)v\d+)'
PANEL = r'(?P<panel>[A-Z][A-Z0-9-]+)'
CITE = r'(?:cite|include) (?:the )?exact (?:contract clauses|source records|measure version and source records)'
STOP_FORMS = (
    rf'(?:for|under) {PAYER}(?:[’\']s)?(?: published)? {YEAR}(?: masshealth| pcaco)? contract, (?:calculate|apply) (?:the )?admission stop.loss (?:for|on) {MONEY} (?:in|of) allowed expenditures(?:\. {CITE})?',
    rf'(?:what amount|how much) (?:is|would be) excluded by (?:the )?{YEAR} {PAYER} (?:masshealth )?admission stop.loss (?:on|for) {MONEY} (?:in|of) allowed expenditures(?:\? {CITE})?',
)
QUALITY_FORMS = (
    rf'(?:run|calculate|compute) {MEASURE} (?:for|in) {YEAR} (?:on|for) (?:reviewed )?quality panel {PANEL}\. (?:give|show|report) (?:the )?denominator, numerator, (?:and )?rate(?:,? and (?:the )?patient findings)?(?:\. {CITE})?',
    rf'for (?:reviewed )?quality panel {PANEL}, (?:give|show|report) (?:the )?{YEAR} {MEASURE} denominator, numerator, (?:and )?rate(?:,? and (?:the )?patient findings)?(?:\. {CITE})?',
)


STOP_SQL = """
WITH inputs AS (
    SELECT max(0,cast(:allowed_cents AS INTEGER)-attachment_cents) AS excess_cents,
           cast(:allowed_cents AS INTEGER) AS allowed_cents, attachment_cents, rate_bps
    FROM received_workflow_version
    WHERE operation='payer_stop_loss' AND entity=:entity AND period_year=:year
)
SELECT allowed_cents,attachment_cents,rate_bps,excess_cents,
       (excess_cents*rate_bps+5000)/10000 AS excluded_cents
FROM inputs
"""


QUALITY_SQL = """
WITH roster AS (
  SELECT r.patient_id,r.status,r.review_id,
         v.record_id AS verified_review_id
  FROM reviewed_quality_roster r
  LEFT JOIN record v ON v.record_id=r.review_id AND v.patient_id=r.patient_id
    AND v.available_date<=:snapshot_day
  WHERE r.measure_id=:entity AND r.period_year=:year AND r.panel_id=:panel
), observations AS (
  SELECT o.*, q.record_id AS verified_observation_id
  FROM reviewed_quality_observation o
  JOIN roster r ON r.patient_id=o.patient_id AND r.status='included'
  LEFT JOIN record q ON q.patient_id=o.patient_id AND q.record_id=o.observation_id
    AND q.event_date=o.observed_on AND q.available_date<=:snapshot_day
  WHERE o.measure_id=:entity AND o.period_year=:year AND o.panel_id=:panel
    AND o.observed_on BETWEEN :period_start AND :period_end
    AND o.qualifies=1
), ranked AS (
  SELECT *, row_number() OVER(PARTITION BY patient_id,kind ORDER BY observed_on DESC,
            value IS NULL,value,observation_id) AS rn,
            max(observed_on) OVER (PARTITION BY patient_id) AS latest_date,
            count(value) OVER (PARTITION BY patient_id,kind,observed_on) AS numeric_results,
            count(*) OVER (PARTITION BY patient_id,kind,observed_on) AS same_day_results
  FROM observations
), selected AS (
  SELECT s.*,rules.rule_kind
  FROM ranked s JOIN received_workflow_version rules ON rules.entity=:entity
    AND rules.period_year=:year AND rules.operation='reviewed_quality'
  WHERE rn=1 AND observed_on=latest_date
), summary AS (
  SELECT patient_id,
   max(CASE WHEN kind IN ('hba1c','gmi') THEN value END) AS assessment,
   max(CASE WHEN kind='systolic' THEN value END) AS systolic,
   max(CASE WHEN kind='diastolic' THEN value END) AS diastolic,
   max(CASE WHEN kind IN ('hba1c','gmi') THEN observation_id END) AS assessment_id,
   max(CASE WHEN kind='systolic' THEN observation_id END) AS systolic_id,
   max(CASE WHEN kind='diastolic' THEN observation_id END) AS diastolic_id,
   max(latest_date) AS latest_date
  FROM selected
  WHERE rule_kind='blood_pressure'
  GROUP BY patient_id
  UNION ALL
  SELECT patient_id, value, NULL, NULL, observation_id, NULL, NULL, latest_date
  FROM (
    SELECT *,row_number() OVER(PARTITION BY patient_id ORDER BY value IS NULL,value,observation_id) AS best
    FROM selected WHERE rule_kind='glycemic'
  ) WHERE best=1
), inputs AS (
  SELECT r.*,s.assessment,s.systolic,s.diastolic,s.assessment_id,s.systolic_id,s.diastolic_id,s.latest_date,
    (SELECT count(*) FROM observations o WHERE o.patient_id=r.patient_id AND
      (o.verified_observation_id IS NULL
          OR (o.value IS NOT NULL AND typeof(o.value) NOT IN ('integer','real'))
          OR NOT ((:rule_kind='glycemic' AND o.kind IN ('hba1c','gmi') AND o.unit='%')
             OR (:rule_kind='blood_pressure' AND o.kind IN ('systolic','diastolic') AND o.unit='mmHg'))))
      + (SELECT count(*) FROM ranked t WHERE :rule_kind='glycemic' AND t.patient_id=r.patient_id
         AND t.observed_on=t.latest_date AND t.value IS NULL
         AND EXISTS (SELECT 1 FROM ranked z WHERE z.patient_id=t.patient_id AND z.observed_on=t.observed_on
                     AND z.value IS NOT NULL)) AS unresolved
  FROM roster r LEFT JOIN summary s ON s.patient_id=r.patient_id
)
SELECT patient_id,status,verified_review_id AS review_id,
  CASE WHEN status<>'included' THEN 0
       WHEN :rule_kind='glycemic' THEN CASE WHEN assessment IS NULL OR assessment>9 THEN 1 ELSE 0 END
       ELSE CASE WHEN systolic<140 AND diastolic<90 THEN 1 ELSE 0 END END AS numerator_hit,
  CASE WHEN status<>'included' THEN status
       WHEN :rule_kind='glycemic' AND assessment IS NULL THEN 'missing_assessment_or_result'
       WHEN :rule_kind='glycemic' AND assessment>9 THEN 'above_9_percent'
       WHEN :rule_kind='glycemic' THEN 'at_or_below_9_percent'
       WHEN systolic IS NULL OR diastolic IS NULL THEN 'missing_qualifying_blood_pressure'
       WHEN systolic<140 AND diastolic<90 THEN 'controlled' ELSE 'not_controlled' END AS finding,
  assessment,systolic,diastolic,assessment_id,systolic_id,diastolic_id,latest_date,unresolved
FROM inputs
ORDER BY patient_id
"""


@dataclass(frozen=True)
class Plan:
    name: str
    sql: str
    params: dict
    grain: tuple


def _request(question):
    text=' '.join(question.strip().rstrip('?.').split())
    for pattern in STOP_FORMS:
        if match:=re.fullmatch(pattern,text,re.I):
            who=match['entity'].casefold()
            cents=int(Decimal(match['amount'].replace(',',''))*100)
            if not 0<=cents<=100_000_000_000:
                return None
            return ('payer_stop_loss',{'entity':'c3' if who in ('c3','community care cooperative') else 'rhc',
                    'year':int(match['year']),'allowed_cents':str(cents)})
    named = re.search(PAYER,text,re.I)
    year = re.search(YEAR,text,re.I)
    if (named and year and re.search(r'\bstop.loss\b',text,re.I)
            and not re.search(MONEY,text) and re.search(r'\b(?:threshold|attachment|exclude|exclusion|tcoc|total cost of care)\b',text,re.I)):
        remaining = text[:named.start()]+re.sub(r"^[’']s\b",'',text[named.end():])
        if primary_findings.covers(remaining, 'pcaco masshealth agreement contract signed received inpatient admission '
                'qualifying stop loss applied applying apply computing calculate calculation describe terms threshold '
                'attachment point percent share excluded exclude exclusion amount allowed spending over above costs total cost care '
                'identify original section cite exact registered clause version performance tcoc'):
            who=named['entity'].casefold()
            return ('payer_stop_loss',{'entity':'c3' if who in ('c3','community care cooperative') else 'rhc',
                    'year':int(year['year']),'terms':True})
    for pattern in QUALITY_FORMS:
        if match:=re.fullmatch(pattern,text,re.I):
            return ('reviewed_quality',{'entity':match['measure'].casefold(),'year':int(match['year']),
                    'panel':match['panel'].upper()})
    measure = re.search(MEASURE,text,re.I)
    years = re.findall(YEAR,text)
    if (measure and len(years)==1 and 'numerator' in text.casefold()
            and primary_findings.covers(text[:measure.start()]+text[measure.end():],
               'glycemic blood pressure test result results reading readings cutoff cutoffs determine numerator '
               'missing no affect handle if handled qualifying assessments assessment cite exact registered clause source')):
        return ('reviewed_quality',{'entity':measure['measure'].casefold(),'year':int(years[0]),'terms':True})
    return None


def _definition(db, operation, scope):
    db.row_factory=sqlite3.Row
    metadata=db.execute('SELECT * FROM received_workflow_version WHERE operation=? AND entity=? AND period_year=?',
                        (operation,scope['entity'],scope['year'])).fetchall()
    if len(metadata)!=1:
        return None, []
    version=dict(metadata[0])
    source_ids=json.loads(version['source_ids'])
    if not source_ids or len(set(source_ids))!=len(source_ids):
        return None,[]
    marks=','.join('?' for _ in source_ids)
    rows=db.execute(f"""SELECT c.record_id,c.program,c.version,c.section,c.original_url,c.received_clause,
                       c.issued_on,c.effective_from,c.effective_through,c.supersedes
                       FROM received_contract_clause c JOIN record r USING (record_id)
                       WHERE c.record_id IN ({marks}) AND r.available_date<=?
                       ORDER BY c.record_id""",(*source_ids,store.as_of(db))).fetchall()
    sources=[dict(row) for row in rows]
    if len(sources)!=len(source_ids) or not all(
            r['version'] and r['section'] and r['original_url'].startswith('https://') and
            r['effective_from']<=version['period_start']<=version['period_end']<=r['effective_through']
            for r in sources):
        return None,[]
    return version,sources


def _items(names, sources=(), answers=None):
    ids=[r['record_id'] for r in sources]
    return [{'id':k,'request':v,'kind':'contract_or_measure' if k=='version' else 'sql',
             'status':'confirmed' if answers is not None and k in answers else 'open',
             'evidence_ids':list(ids) if answers is not None and k in answers else [],
             **({'finding':answers[k]} if answers is not None and k in answers else {})}
            for k,v in names.items()]


STOP_ITEMS={'version':'Published contract clauses for the requested program and year',
            'allowed':'Allowed expenditures for this admission','attachment':'Attachment point and excess',
            'exclusion':'Stop-loss percentage and excluded amount'}
QUALITY_ITEMS={'version':'Exact quality measure version and period','denominator':'Reviewed denominator and exclusions',
               'numerator':'Numerator and rate','findings':'Patient findings with original record IDs'}


def _dollars(cents):
    return f'${Decimal(cents)/100:,.2f}'


def _stop_summary(rows):
    if len(rows)!=1:
        return None
    row,=rows
    text=(f'Allowed expenditures {_dollars(row["allowed_cents"])}. Attachment point '
          f'{_dollars(row["attachment_cents"])}. Excess {_dollars(row["excess_cents"])}. '
          f'At {row["rate_bps"]/100:g}% of the excess, {_dollars(row["excluded_cents"])} is excluded from TCOC. '
          'This is the admission adjustment on the supplied allowed amount.')
    return text,{'allowed':row['allowed_cents'],
                 'attachment':{'attachment_cents':row['attachment_cents'],'excess_cents':row['excess_cents']},
                 'exclusion':{'rate_bps':row['rate_bps'],'excluded_cents':row['excluded_cents']}}


def _quality_summary(db, params, rows):
    panel=db.execute("""SELECT p.expected_roster_count,r.record_id FROM reviewed_quality_panel p JOIN record r
                       ON r.record_id=p.completeness_record_id AND r.available_date<=:snapshot_day
                       WHERE p.measure_id=:entity AND p.period_year=:year AND p.panel_id=:panel AND p.complete=1""",params).fetchall()
    if len(panel)!=1 or len(rows)!=panel[0][0] or len(rows)!=len({r['patient_id'] for r in rows}):
        return None
    if any(r['status'] not in ('included','excluded','not_eligible') or not r['review_id'] or r['unresolved']
           for r in rows):
        return None
    denominator=sum(r['status']=='included' for r in rows)
    numerator=sum(r['numerator_hit'] for r in rows)
    rate=f'{100*numerator/denominator:.2f}%' if denominator else 'undefined (zero denominator)'
    return (f'Numerator {numerator}, denominator {denominator}, rate {rate}. '
            'Calculated on the reviewed panel from qualifying measurements. The table shows the original review and result records.',
            {'denominator':denominator,'numerator':{'count':numerator,'rate':rate},'findings':len(rows),
             'panel_record_id':panel[0][1]})


def _stop_terms(question, scope, version, sources):
    ids = [row['record_id'] for row in sources]
    rate = version['rate_bps']
    point = version['attachment_cents']
    if not isinstance(rate,int) or not isinstance(point,int) or not 0<=rate<=10000 or point<0:
        return None
    text = (f'For each qualifying inpatient admission, the contract excludes {rate/100:g}% of allowed '
            f'spending above {_dollars(point)} when calculating TCOC performance. '
            'Subtract the attachment point from allowed spending, floor the excess at zero, and multiply that '
            f'excess by {rate/100:g}%. Sources: '+', '.join(ids)+'.')
    fields = ('record_id','program','version','section','original_url','received_clause')
    table = primary_findings.table('Exact contract clauses',fields,[[row[k] for k in fields] for row in sources])
    findings = {'version':ids,'attachment':point,'exclusion':rate}
    ask_context.evidence_checklist('payer_stop_loss_terms',scope,_items(
        {k:STOP_ITEMS[k] for k in findings},sources,findings))
    result = primary_findings.deliver(question,None,'payer_stop_loss_terms',{},None,text,[table],
                                     'Verified effective contract version and source-reviewed rule.')
    result['answer']['sources'] = ids
    result['planner_receipt']['steps'] = [{'tier':'native_sql','component':'native_sql','outcome':'validated','usd':0.0}]
    return result


def _quality_terms(question, scope, sources):
    ids = [row['record_id'] for row in sources]
    fields = ('record_id','program','version','section','original_url','received_clause')
    table = primary_findings.table('Exact measure clauses',fields,[[row[k] for k in fields] for row in sources])
    terms = ' '.join(row['received_clause'] for row in sources)
    ask_context.evidence_checklist('quality_measure_terms',scope,
        _items({'version':'Effective measure version and numerator criteria'},sources,{'version':terms}))
    result = primary_findings.deliver(question,None,'quality_measure_terms',{},None,terms,[table],
                                     'Verified effective measure version and source-reviewed rule.')
    result['answer']['sources'] = ids
    result['planner_receipt']['steps'] = [{'tier':'native_sql','component':'native_sql','outcome':'validated','usd':0.0}]
    return result


def answer(question,bottles):
    requested=_request(question)
    if requested is None:
        return None
    operation,scope=requested
    names=STOP_ITEMS if operation=='payer_stop_loss' else QUALITY_ITEMS
    try:
        with closing(store.connect()) as db:
            version,sources=_definition(db,operation,scope)
            if version is None:
                ask_context.evidence_checklist(operation,scope,_items(names))
                return None
            scope_description={**scope,'period_start':version['period_start'],'period_end':version['period_end']}
            if scope.get('terms'):
                if operation=='payer_stop_loss':
                    return _stop_terms(question,scope_description,version,sources)
                return _quality_terms(question,scope_description,sources)
            sql=STOP_SQL if operation=='payer_stop_loss' else QUALITY_SQL
            params=scope.copy()
            if operation=='reviewed_quality':
                params.update(period_start=version['period_start'],period_end=version['period_end'],
                              snapshot_day=store.as_of(db),rule_kind=version['rule_kind'])
                if date.fromisoformat(params['snapshot_day'])<date.fromisoformat(params['period_end']):
                    ask_context.evidence_checklist(operation,scope_description,_items(names,sources,{'version':[r['record_id'] for r in sources]}))
                    return None
            elif not (0<=version['rate_bps']<=10000 and version['attachment_cents']>=0):
                ask_context.evidence_checklist(operation,scope_description,_items(names,sources,{'version':[r['record_id'] for r in sources]}))
                return None
            binding=digest([version,sources])
            plan=Plan(operation+'/'+binding,sql,params,('patient_id',) if operation=='reviewed_quality' else ('allowed_cents',))
            slot='panel' if operation=='reviewed_quality' else 'allowed_cents'
            canonical=f'{operation} {scope["entity"]} {scope["year"]} scope slot {scope[slot]}'
            reuse=os.environ.get('AGERE_BOTTLED','on')=='on'
            hit=bottles.match(canonical,statuses=('validated_native',),native_workflow=plan) if reuse else None
            recipe,bound=hit if hit else ({'sql':sql},params)
            columns,raw=store.run(recipe['sql'],bound,db)
            rows=[dict(zip(columns,values)) for values in raw]
            computed=_stop_summary(rows) if operation=='payer_stop_loss' else _quality_summary(db,params,rows)
    except sqlite3.OperationalError as exc:
        if str(exc).lower().startswith(('no such table:', 'no such column:')):
            return None
        raise
    except (ValueError,KeyError,TypeError):
        return None

    authority={'version':[r['record_id'] for r in sources]}
    confirmed={**authority,**(computed[1] if computed else {})}
    items=_items(names,sources,confirmed)
    if computed and operation=='reviewed_quality':
        review_ids=[confirmed['panel_record_id'],*(r['review_id'] for r in rows)]
        result_ids=list(dict.fromkeys(r[k] for r in rows for k in ('assessment_id','systolic_id','diastolic_id') if r[k]))
        items[1]['evidence_ids']=review_ids
        items[2]['evidence_ids']+=review_ids+result_ids
        items[3]['evidence_ids']=review_ids+result_ids
    checklist=ask_context.evidence_checklist(operation,scope_description,items)
    if computed is None:
        return None
    ask_context.query_result(recipe['sql'],bound,columns,raw,None)
    for row in rows:
        row.pop('unresolved',None)
    fields=('record_id','program','version','section','original_url','issued_on','effective_from','effective_through','supersedes')
    table=primary_findings.table('Exact contract or measure source',fields,[[src[k] for k in fields] for src in sources])
    text=computed[0]+' Sources: '+', '.join(authority['version'])+'.'
    result=primary_findings.deliver(question,None,operation,{},None,text,[table],
             'Source-reviewed version and deterministic read-only calculation',rows=rows)
    tier='bottles' if hit else 'native_sql'
    result['answer']['sources']=list(dict.fromkeys(r for item in items for r in item['evidence_ids']))
    result['tiered_core']['final_tier']=tier
    validation={'ok':True,'checks':[{'name':'complete_versioned_evidence_checklist','ok':True}]}
    receipt=result['planner_receipt']
    receipt.update(final_tier=tier,evidence_checklist=checklist,validation=validation,
                   recipe={'sql':recipe['sql'],'params':bound,**({'bottle_id':recipe['id']} if hit else {})})
    if reuse and not evaluation.active() and not ledger.hosted():
        if hit:
            bottles.used(recipe['id'],question,bound)
        else:
            specs={k:{'type':'int' if type(v) is int else 'number' if k=='allowed_cents' else 'text','value':v}
                   for k,v in params.items()}
            bid,_=bottles.add(canonical,{'sql':sql,'params':specs,'rebind':(slot,),'grain':list(plan.grain)},
                validation,{'question':canonical,'original_question':question,'model':'versioned_source',
                'native_workflow':plan.name,'native_workflow_source':str(store.path().resolve())},status='validated_native')
            if bid is not None:
                receipt['saved_bottle']=bid
    return result
