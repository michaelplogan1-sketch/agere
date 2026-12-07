"""Source-bound episode, medication review, and follow-up for certified cohorts."""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date
import os
import re
import sqlite3

from ...contracts import digest
from ..clinical import ask_context, evaluation
from . import ledger, primary_findings, store
from .versioned_evidence import Plan


DAY = r'(?P<day>\d{4}-\d{2}-\d{2})'
PANEL = r'(?P<panel>[A-Z][A-Z0-9-]{1,49})'
TOPIC = r'(?P<topic>COPD|asthma|CAD|AFib|atrial fibrillation|oncology|SDOH|social needs|CKD|arthritis|rheumatology|medication)'
TASKS = {
    'copd': ('exacerbations', r'(?:confirmed )?distinct (?:emergency department|ED) exacerbations'),
    'asthma': ('exacerbations', r'(?:confirmed )?distinct (?:emergency department|ED) exacerbations'),
    'cad': ('medication_review', r'(?:secondary prevention )?statin (?:evidence|record state|medication review)'),
    'afib': ('medication_review', r'(?:oral )?anticoagulant (?:evidence|record state|medication review)'),
    'oncology': ('followup', r'(?:recommended |surveillance )?follow-up (?:completion|status|closure)'),
    'sdoh': ('screen_state', r'(?:latest )?(?:social needs |SDOH )?screening (?:states|findings|results)'),
    'ckd': ('nephrology_review', r'nephrology (?:referral and )?follow-up (?:completion|status|review)'),
    'arthritis': ('score_history', r'(?:recorded )?(?:function |symptom )?score (?:trends|history|trajectory)'),
    'rheumatology': ('score_history', r'(?:recorded )?(?:function |symptom )?score (?:trends|history|trajectory)'),
    'medication': ('medication_history', r'(?:recorded )?(?:medication |treatment )?(?:history|timeline|events)'),
}
CITE = r'(?:\. |\? )(?:cite|show) (?:the )?exact (?:source |original )?record IDs'
PREFIX = (
    rf'(?:as of|on) {DAY}, (?:for|from) (?:the )?reviewed {TOPIC} (?:panel|cohort) {PANEL}, ',
    rf'for (?:the )?reviewed {TOPIC} (?:panel|cohort) {PANEL} (?:as of|on) {DAY}, ',
)
NAMED = {
    'exacerbations': rf'(?:on|as of) {DAY}, how many distinct (?:ED|emergency department) {TOPIC} exacerbations were confirmed '
                     rf'in (?:the )?reviewed (?:panel|cohort) {PANEL}{CITE}',
    'medication_review': rf'(?:what|which) (?:is the|are the) medication record states? (?:for|in) (?:the )?reviewed {TOPIC} '
                         rf'(?:panel|cohort) {PANEL} (?:as of|on) {DAY}{CITE}',
    'followup': rf'which recommendations were completed (?:for|in) (?:the )?reviewed {TOPIC} (?:panel|cohort) '
                rf'{PANEL} (?:as of|on) {DAY}{CITE}',
    'screen_state': rf'(?:what|which) social needs were (?:recorded|reported) (?:for|in) (?:the )?reviewed '
                    rf'{TOPIC} (?:panel|cohort) {PANEL} (?:as of|on) {DAY}{CITE}',
    'nephrology_review': rf'(?:who|which patients) (?:had|have) documented nephrology follow-up (?:in|for) '
                         rf'(?:the )?reviewed {TOPIC} (?:panel|cohort) {PANEL} (?:as of|on) {DAY}{CITE}',
    'score_history': rf'how did (?:recorded )?(?:function |symptom )?scores change (?:in|for) (?:the )?reviewed '
                     rf'{TOPIC} (?:panel|cohort) {PANEL} (?:as of|on) {DAY}{CITE}',
    'medication_history': rf'(?:what happened|what was recorded) (?:in|for) (?:the )?reviewed {TOPIC} '
                          rf'(?:panel|cohort) {PANEL} (?:as of|on) {DAY}(?:{CITE})?',
}


SCOPE = """
SELECT s.*, coverage.record_id AS checked_coverage, policy.record_id AS checked_policy
FROM reviewed_clinical_scope s
LEFT JOIN record coverage ON coverage.record_id=s.coverage_record_id AND coverage.available_date<=s.as_of
  AND coverage.event_date<=s.as_of AND coverage.patient_id=s.panel_id AND coverage.stream IN ('notes','documents','hie_documents')
LEFT JOIN record policy ON policy.record_id=s.policy_record_id AND policy.available_date<=s.as_of
  AND policy.event_date<=s.as_of AND policy.stream IN ('notes','documents','hie_documents')
WHERE s.workflow=:workflow AND s.topic=:topic AND s.panel_id=:panel AND s.as_of=:as_of
"""

EVIDENCE_SQL = """
SELECT i.index_id,i.patient_id,i.anchor_day,i.index_status,i.target,i.due_day,i.coverage_complete,
       i.record_id AS original_index, original.record_id AS checked_index,
       e.record_id AS original_event,event.record_id AS checked_event,e.event_day,e.state{score_columns}
FROM reviewed_clinical_index i
LEFT JOIN record original ON original.record_id=i.record_id AND original.patient_id=i.patient_id
  AND original.event_date=i.anchor_day AND original.available_date<=:as_of
LEFT JOIN reviewed_clinical_event e ON e.workflow=i.workflow AND e.topic=i.topic AND e.panel_id=i.panel_id
  AND e.index_id=i.index_id AND e.patient_id=i.patient_id AND e.target=i.target AND e.event_day<=:as_of
  AND NOT EXISTS (SELECT 1 FROM record later WHERE later.record_id=e.record_id AND later.available_date>:as_of)
LEFT JOIN record event ON event.record_id=e.record_id AND event.patient_id=e.patient_id
  AND event.event_date=e.event_day AND event.available_date<=:as_of
{score_join}
WHERE i.workflow=:workflow AND i.topic=:topic AND i.panel_id=:panel AND i.anchor_day<=:as_of
ORDER BY i.index_id,e.event_day,e.record_id
"""
EVIDENCE=EVIDENCE_SQL.format(score_columns='',score_join='')
SCORE_EVIDENCE=EVIDENCE_SQL.format(score_columns=',s.value AS score,s.unit AS score_unit',
    score_join='''LEFT JOIN reviewed_clinical_score s ON s.workflow=i.workflow AND s.topic=i.topic
      AND s.panel_id=i.panel_id AND s.index_id=i.index_id AND s.record_id=e.record_id''')
MEDICATION_EVIDENCE=EVIDENCE_SQL.format(
    score_columns=''', d.record_id AS medication_detail_id,d.transaction_date,d.related_record_id,
       d.other_medication, related.record_id AS checked_related,event.available_date AS event_available''',
    score_join='''LEFT JOIN reviewed_medication_event_detail d ON d.workflow=i.workflow AND d.topic=i.topic
      AND d.panel_id=i.panel_id AND d.index_id=i.index_id AND d.record_id=e.record_id
LEFT JOIN record related ON related.record_id=d.related_record_id AND related.patient_id=i.patient_id
  AND related.event_date<=:as_of AND related.available_date<=:as_of''')

SCHEMA = {
    'reviewed_clinical_scope': (
        'workflow TEXT,topic TEXT,panel_id TEXT,as_of TEXT,window_start TEXT,index_count INTEGER,'
        'coverage_record_id TEXT,policy_record_id TEXT,policy_version TEXT,'
        'PRIMARY KEY(workflow,topic,panel_id,as_of)', ('workflow','topic','panel_id','as_of')),
    'reviewed_clinical_index': (
        'workflow TEXT,topic TEXT,panel_id TEXT,index_id TEXT,patient_id TEXT,anchor_day TEXT,'
        'index_status TEXT,target TEXT,due_day TEXT,coverage_complete INTEGER,record_id TEXT,'
        'PRIMARY KEY(workflow,topic,panel_id,index_id)', ('workflow','topic','panel_id','index_id')),
    'reviewed_clinical_event': (
        'workflow TEXT,topic TEXT,panel_id TEXT,index_id TEXT,patient_id TEXT,target TEXT,event_day TEXT,state TEXT,'
        'record_id TEXT,PRIMARY KEY(workflow,topic,panel_id,index_id,record_id)', ('workflow','topic','panel_id','index_id','record_id')),
    'reviewed_clinical_score': (
        'workflow TEXT,topic TEXT,panel_id TEXT,index_id TEXT,record_id TEXT,value REAL,unit TEXT,'
        'PRIMARY KEY(workflow,topic,panel_id,index_id,record_id)', ('workflow','topic','panel_id','index_id','record_id')),
    'reviewed_medication_event_detail': (
        'workflow TEXT,topic TEXT,panel_id TEXT,index_id TEXT,record_id TEXT,transaction_date TEXT,related_record_id TEXT,'
        'other_medication TEXT,PRIMARY KEY(workflow,topic,panel_id,index_id,record_id)',
        ('workflow','topic','panel_id','index_id','record_id')),
}
INDEX_STATES = {
    'exacerbations': {'emergency_department','other_setting'},
    'medication_review': {'eligible','not_eligible','eligibility_unknown'},
    'followup': {'recommended'},
    'screen_state': {'screened'},
    'nephrology_review': {'eligible','not_eligible','eligibility_unknown'},
    'score_history': {'observed'},
    'medication_history': {'reviewed'},
}
EVENT_STATES = {
    'exacerbations': {'confirmed','ruled_out','historic','suspected','conflict'},
    'medication_review': {'dispensed','claim_dispensed','claim_reversed','ordered','held','stopped','exception_active','exception_resolved'},
    'followup': {'ordered','scheduled','completed','cancelled','acknowledged'},
    'screen_state': {'affirmed','screened_negative','declined','not_assessed','conflict'},
    'nephrology_review': {'referred','scheduled','cancelled','completed'},
    'score_history': {'measured'},
    'medication_history': {'ordered','held','stopped','reported_using','reported_not_taking','administered',
                           'dispensed','paid_claim','reversed_paid_claim','claim_reversed','unresolved_reversal',
                           'claim_recouped','unresolved_recoupment',
                           'documented_switch','documented_addition','planned_switch','planned_addition'},
}
FIXED_TARGET = {'copd':'copd','asthma':'asthma','cad':'statin','afib':'oral_anticoagulant','ckd':'nephrology'}


def request(question):
    text=' '.join(question.strip().rstrip('?.').split())
    selections=[]
    for prefix in PREFIX:
        match=re.match(prefix,text,re.I)
        if not match:
            continue
        topic=match['topic'].lower().replace('atrial fibrillation','afib').replace('social needs','sdoh')
        workflow, task=TASKS[topic]
        if re.fullmatch(rf'(?:show|list|give|count|review|report) (?:the )?{task}{CITE}',
                        text[match.end():],re.I):
            selections.append((workflow,topic,match))
    for workflow,pattern in NAMED.items():
        if match:=re.fullmatch(pattern,text,re.I):
            topic=match['topic'].lower().replace('atrial fibrillation','afib').replace('social needs','sdoh')
            if TASKS[topic][0]==workflow:
                selections.append((workflow,topic,match))
    if len(selections)==1:
        workflow,topic,match=selections[0]
        try:
            day=date.fromisoformat(match['day']).isoformat()
        except ValueError:
            return None
        return {'workflow':workflow,'topic':topic,'panel':match['panel'].upper(),'as_of':day}
    return None


def _source_rows(db, sql, params):
    columns, values=store.run(sql,params,db)
    return columns,values,[dict(zip(columns,row)) for row in values]


def _items(source,rows):
    grouped=defaultdict(list)
    for row in rows:
        grouped[row['index_id']].append(row)
    if len(grouped)!=source['index_count']:
        return None
    workflow=source['workflow']
    target=FIXED_TARGET.get(source['topic'])
    patients=set()
    for group in grouped.values():
        index=group[0]
        if (not index['checked_index'] or index['index_status'] not in INDEX_STATES[workflow]
                or index['coverage_complete'] not in (0,1)
                or not index['target'] or not index['patient_id']):
            return None
        if target and index['target']!=target:
            return None
        if workflow in ('medication_review','nephrology_review') and index['patient_id'] in patients:
            return None
        patients.add(index['patient_id'])
        if workflow=='followup' and (not index['due_day'] or index['due_day']<index['anchor_day']):
            return None
        if any(r['original_event'] and (not r['checked_event'] or r['state'] not in EVENT_STATES[workflow])
               for r in group):
            return None
        if workflow=='score_history' and (not all(type(r.get('score')) in (int,float) and r.get('score_unit') for r in group)
                                           or len({r['score_unit'] for r in group})!=1):
            return None
        if workflow=='medication_history' and any(
                row['checked_event'] and (not row['medication_detail_id']
                    or bool(row['related_record_id'])!=(row['state'] in ('claim_reversed','claim_recouped'))
                    or (row['related_record_id'] and not row['checked_related'])
                    or (row['transaction_date'] and row['transaction_date']>source['as_of']))
                for row in group):
            return None
    return grouped


def _retained(group, states, start):
    return [r for r in group if r['checked_event'] and r['state'] in states and r['event_day']>=start]


def _result(index, status, decisive):
    return {'index_id':index['index_id'],'patient_id':index['patient_id'],'anchor_date':index['anchor_day'],
            'target':index['target'],'due_date':index['due_day'],'finding':status,
            'index_record_id':index['checked_index'],'event_record_ids':[r['checked_event'] for r in decisive]}


def _respiratory(index, group, start, _end):
    if index['index_status']!='emergency_department' or index['anchor_day']<start:
        return None
    found=_retained(group,{'confirmed','ruled_out','conflict'},index['anchor_day'])
    if not found:
        return None
    recent=[r for r in found if r['event_day']==found[-1]['event_day']]
    states={r['state'] for r in recent}
    if 'conflict' in states or states=={'confirmed','ruled_out'}:
        return _result(index,'conflicting_episode_evidence',recent)
    if recent[0]['state']!='confirmed':
        return None
    return _result(index,'confirmed_ed_exacerbation',recent)


def _medication(index, group, start, _end):
    if index['index_status']!='eligible':
        return _result(index,index['index_status'],[])
    exceptions=_retained(group,{'exception_active','exception_resolved'},start)
    resolved=[]
    if exceptions:
        latest=[r for r in exceptions if r['event_day']==exceptions[-1]['event_day']]
        if len({r['state'] for r in latest})>1:
            return _result(index,'conflicting_exception_evidence',latest)
        if latest[0]['state']=='exception_active':
            return _result(index,'documented_active_exception',latest)
        resolved=[r['checked_event'] for r in latest]
    def report(status,decisive):
        result=_result(index,status,decisive)
        if resolved:
            result['resolved_exception_record_ids']=resolved
        overturned=_retained(group,{'claim_reversed'},start)
        if overturned:
            result['reversed_claim_record_ids']=[r['checked_event'] for r in overturned]
        return result
    direct=_retained(group,{'dispensed','claim_dispensed','held','stopped'},start)
    orders=_retained(group,{'ordered'},start)
    if direct:
        latest=[r for r in direct if r['event_day']==direct[-1]['event_day']]
        states={r['state'] for r in latest}
        comparable={'dispensed' if state=='claim_dispensed' else state for state in states}
        if len(comparable)>1:
            return report('conflicting_medication_evidence',latest)
        if 'dispensed' in states:
            return report('dispensed_in_review_window',latest)
        state=latest[0]['state']
        statuses={'claim_dispensed':'paid_dispense_claim_in_review_window','held':'documented_hold','stopped':'documented_stop'}
        return report(statuses[state],latest)
    if orders:
        status='order_without_observed_dispense' if index['coverage_complete'] else 'order_with_incomplete_dispense_coverage'
        return report(status,[orders[-1]])
    status='no_qualifying_medication_record_in_review_window' if index['coverage_complete'] else 'dispense_coverage_unknown'
    return report(status,[])


def _followup(index, group, _start, end):
    completed=_retained(group,{'completed'},index['anchor_day'])
    if completed:
        first=completed[0]['event_day']
        status='completed_on_time' if first<=index['due_day'] else 'completed_late'
        return _result(index,status,[r for r in completed if r['event_day']==first])
    in_progress=_retained(group,{'ordered','scheduled','cancelled','acknowledged'},index['anchor_day'])
    last=in_progress[-1:]  # A verified contact or appointment leaves completion unresolved.
    if not index['coverage_complete']:
        status='completion_unknown_incomplete_coverage'
    elif index['due_day']<end:
        status='overdue_without_observed_completion'
    else:
        status='not_due_without_observed_completion'
    return _result(index,status,last)


def _screen(index,group,start,_end):
    observed=_retained(group,EVENT_STATES['screen_state'],start)
    if not observed:
        return _result(index,'screen_status_unconfirmed',[])
    latest=[r for r in observed if r['event_day']==observed[-1]['event_day']]
    states={r['state'] for r in latest}
    finding='conflicting_screen_responses' if len(states)>1 or 'conflict' in states else latest[0]['state']
    return _result(index,finding,latest)


def _nephrology(index,group,start,_end):
    if index['index_status']!='eligible':
        return _result(index,index['index_status'],[])
    observed=_retained(group,EVENT_STATES['nephrology_review'],start)
    visits=[r for r in observed if r['state']=='completed']
    if visits:
        return _result(index,'completed_nephrology_followup',visits[-1:])
    if not index['coverage_complete']:
        return _result(index,'outside_nephrology_followup_unknown',observed[-1:])
    if not observed:
        return _result(index,'no_nephrology_referral_or_visit_in_reviewed_interval',[])
    findings={'referred':'referred_without_observed_completion','scheduled':'scheduled_without_observed_completion',
              'cancelled':'cancelled_without_observed_completion'}
    latest=[r for r in observed if r['event_day']==observed[-1]['event_day']]
    states={r['state'] for r in latest}
    if 'cancelled' in states and 'scheduled' in states:
        return _result(index,'conflicting_appointment_status',latest)
    state=next(name for name in ('scheduled','cancelled','referred') if name in states)
    return _result(index,findings[state],[r for r in latest if r['state']==state])


def _score_history(index,group,start,_end):
    observed=_retained(group,{'measured'},start)
    history=defaultdict(set)
    for value in observed:
        history[value['event_day']].add(value['score'])
    conflict=any(len(values)>1 for values in history.values())
    difference=None
    if conflict:
        finding='conflicting_same_day_scores'
    elif len(history)>1:
        finding='comparable_scores'
        difference=round(observed[-1]['score']-observed[0]['score'],8)
    else:
        finding='single_measurement'
    result=_result(index,finding,observed)
    result.update(unit=group[0]['score_unit'],change=difference,
                  measurements=[{'date':r['event_day'],'value':r['score'],'record_id':r['checked_event']} for r in observed])
    return result


def _medication_history(index,group,start,end):
    def timeline_date(row):
        return row['transaction_date'] or row['event_day']

    observed=sorted((row for row in group if row['checked_event'] and start<=timeline_date(row)<=end),
                    key=lambda row:(timeline_date(row),row['event_day'],row['checked_event']))
    if observed:
        finding='documented_history' if index['coverage_complete'] else 'documented_history_partial_coverage'
    else:
        finding='no_matching_event_in_reviewed_sources' if index['coverage_complete'] else 'medication_evidence_coverage_unknown'
    result=_result(index,finding,observed)
    result['timeline']=[{'event_date':row['event_day'],'available_date':row['event_available'],'state':row['state'],
        'record_id':row['checked_event'],**({'transaction_date':row['transaction_date']} if row['transaction_date'] else {}),
        **({'related_record_id':row['checked_related']} if row['checked_related'] else {}),
        **({'other_medication':row['other_medication']} if row['other_medication'] else {})} for row in observed]
    result['related_record_ids']=list(dict.fromkeys(row['checked_related'] for row in observed if row['checked_related']))
    return result


CALCULATE={'exacerbations':_respiratory,'medication_review':_medication,'followup':_followup,
           'screen_state':_screen,'nephrology_review':_nephrology,'score_history':_score_history,
           'medication_history':_medication_history}


def _output(source,groups):
    workflow=source['workflow']
    results=[]
    for records in groups.values():
        result=CALCULATE[workflow](records[0],records,source['window_start'],source['as_of'])
        if result is not None:
            results.append(result)
    counts=Counter(r['finding'] for r in results)
    if workflow=='exacerbations':
        count=counts['confirmed_ed_exacerbation']
        conflicts=counts['conflicting_episode_evidence']
        headline=(f'{count} distinct confirmed {source["topic"].upper()} ED exacerbations '
                  f'from {source["window_start"]} through {source["as_of"]}.')
        if conflicts:
            headline+=f' {conflicts} episode(s) had conflicting evidence and were excluded from this count.'
    else:
        description={'medication_review':'reviewed patients','followup':'oncology follow-up recommendations',
                     'screen_state':'reviewed patient and social-need pairs','nephrology_review':'reviewed CKD patients',
                     'score_history':'reviewed patient and score-scale pairs','medication_history':'reviewed patient and medication pairs'}[workflow]
        headline=f'{len(results)} {description} as of {source["as_of"]}.'
        headline+=' '+', '.join(f'{value} {key.replace("_"," ")}' for key,value in sorted(counts.items()))+'.' if counts else ''
        if workflow=='medication_review':
            headline+=' Dispense records show fills. Paid claims show paid pharmacy transactions. Use of the medication remains unconfirmed.'
        elif workflow=='screen_state':
            headline+=' The findings describe the latest available screen in the reviewed interval.'
        elif workflow=='nephrology_review':
            headline+=' Referral eligibility uses the original reviewed decision. A referral or appointment does not establish attendance.'
        elif workflow=='score_history':
            headline+=' Score changes compare measurements on the same scale.'
        elif workflow=='medication_history':
            headline+=' The timeline keeps orders, claims, administrations and reported use separate. It only identifies treatment changes documented in the source.'
    return results,dict(counts),headline


def _checklist(scope,source,rows,counts):
    scope_ids=[source['checked_coverage']]
    findings=list(dict.fromkeys(r for row in rows for r in (
        row['index_record_id'],*row['event_record_ids'],*row.get('resolved_exception_record_ids',[]),
        *row.get('reversed_claim_record_ids',[]),*row.get('related_record_ids',[]))))
    items=[
        {'id':'scope','request':'Certified panel, dates and input coverage','kind':'source','status':'confirmed',
         'finding':source['index_count'],'evidence_ids':scope_ids},
        {'id':'policy','request':'Pinned reviewed protocol version','kind':'source','status':'confirmed',
         'finding':source['policy_version'],'evidence_ids':[source['checked_policy']]},
        {'id':'results','request':'Requested findings with original same-patient records','kind':'sql','status':'confirmed',
         'finding':counts,'evidence_ids':scope_ids+findings},
    ]
    if source['workflow']=='medication_history':
        missing=[row for row in rows if row['finding'] in ('documented_history_partial_coverage','medication_evidence_coverage_unknown')]
        if missing:
            items.append({'id':'medication_coverage','request':'Complete medication event coverage','kind':'source','status':'open',
                'evidence_ids':list(dict.fromkeys(row['index_record_id'] for row in missing)),
                'dependencies':[{'field':'medication_coverage','subject_id':row['patient_id'],
                    'request':f'Confirm original event coverage for {row["target"]} in the reviewed period.',
                    'record_ids':[row['index_record_id']]} for row in missing]})
    return ask_context.evidence_checklist('reviewed_clinical',scope,items)


def _unverified(question,params,reason):
    checklist=ask_context.evidence_checklist('reviewed_clinical',params,[
        {'id':'scope','request':reason,'kind':'source','status':'open','evidence_ids':[]}])
    check={'ok':False,'checks':[{'name':'complete_reviewed_scope_and_exact_record_bindings','ok':False}]}
    result=primary_findings.deliver(question,None,params['workflow'],{},None,reason,[],
                                   'Reviewed clinical source validation',unmet=(reason,))
    result['planner_receipt'].update(final_tier='native_sql',evidence_checklist=checklist,validation=check)
    result['tiered_core']['final_tier']='native_sql'
    return result


def answer(question,bottles):
    params=request(question)
    if params is None:
        return None
    reuse=os.environ.get('AGERE_BOTTLED','on')=='on'
    try:
        with closing(store.connect()) as db:
            _,_,scopes=_source_rows(db,SCOPE,params)
            if len(scopes)!=1 or params['as_of']>store.as_of(db):
                return _unverified(question,params,'The exact reviewed panel and cutoff could not be verified in this source.')
            source,=scopes
            if not source['checked_coverage'] or not source['checked_policy'] or not source['policy_version']:
                return _unverified(question,params,'The panel needs its original coverage and policy records before results can be verified.')
            canonical=f'reviewed clinical {params["workflow"]} for {params["topic"]} panel {params["panel"]}'
            # The policy content seals the reuse identity and stays out of the
            # executable recipe and any model or answer payload.
            policy=db.execute('SELECT payload FROM record WHERE record_id=?',(source['checked_policy'],)).fetchone()[0]
            binding=digest([source['policy_version'],source['checked_policy'],policy])
            sql={'score_history':SCORE_EVIDENCE,'medication_history':MEDICATION_EVIDENCE}.get(params['workflow'],EVIDENCE)
            version='5' if params['workflow']=='medication_history' else '4'
            workflow=Plan(f'reviewed_clinical/{version}/'+binding,sql,params,('index_id','original_event'))
            hit=bottles.match(canonical,statuses=('validated_native',),native_workflow=workflow) if reuse else None
            recipe,bound=hit if hit else ({'sql':sql},params)
            columns,values,records=_source_rows(db,recipe['sql'],bound)
            groups=_items(source,records)
    except sqlite3.OperationalError as exc:
        if str(exc).lower().startswith(('no such column:', 'no such table:')):
            return None
        raise
    except (ValueError,TypeError):
        return None
    if groups is None:
        return _unverified(question,params,'The reviewed roster or evidence links are incomplete for this panel.')
    rows,counts,headline=_output(source,groups)
    scope={**params,'window_start':source['window_start']}
    checklist=_checklist(scope,source,rows,counts)
    ask_context.query_result(recipe['sql'],bound,columns,values,None)
    method='Reviewed source records and deterministic worklist'
    evidence=primary_findings.table('Reviewed protocol and coverage',('policy_version','policy_record_id','coverage_record_id'),
        [[source['policy_version'],source['checked_policy'],source['checked_coverage']]])
    result=primary_findings.deliver(question,None,params['workflow'],{},None,headline,[evidence],method,rows=rows)
    answer=result['answer']
    answer['sources']=list(dict.fromkeys(r for item in checklist['items'] for r in item['evidence_ids']))
    answer['facts'].update(cohort_denominator=source['index_count'],finding_counts=counts,window_start=source['window_start'],
                           as_of=source['as_of'])
    tier='bottles' if hit else 'native_sql'
    result['tiered_core']['final_tier']=tier
    validation={'ok':True,'checks':[{'name':'complete_reviewed_scope_and_exact_record_bindings','ok':True}]}
    receipt=result['planner_receipt']
    receipt.update(final_tier=tier,evidence_checklist=checklist,validation=validation,
                   recipe={'sql':recipe['sql'],'params':bound,**({'bottle_id':recipe['id']} if hit else {})})
    if reuse and not evaluation.active() and not ledger.hosted():
        if hit:
            bottles.used(recipe['id'],question,bound)
        else:
            specs={k:{'type':'text','value':v} for k,v in params.items()}
            bid,_=bottles.add(canonical,{'sql':sql,'params':specs,'rebind':('panel',),'grain':list(workflow.grain)},
                validation,{'question':canonical,'original_question':question,'model':'reviewed_clinical',
                'native_workflow':workflow.name,'native_workflow_source':str(store.path().resolve())},status='validated_native')
            if bid is not None:
                receipt['saved_bottle']=bid
    return result
