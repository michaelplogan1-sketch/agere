"""Read reported contract reconciliation and documented cash movements separately."""
from contextlib import closing
from datetime import date
import os
import re
import sqlite3

from ...contracts import digest
from ..clinical import ask_context, evaluation
from . import ledger, primary_findings, store
from .versioned_evidence import Plan


OPERATION = 'received_settlement'
FORMS = (
    r'for (?P<year>20\d{2}) settlement (?P<entity>[A-Z][A-Z0-9-]{1,49}) as of (?P<date>\d{4}-\d{2}-\d{2}), '
    r'(?:show|report) (?:the )?(?:reconciliation and cash settlement|reported and paid amounts)',
    r'what was reconciled and what cash moved for (?P<year>20\d{2}) settlement '
    r'(?P<entity>[A-Z][A-Z0-9-]{1,49}) as of (?P<date>\d{4}-\d{2}-\d{2})',
    r'(?:how much was|what amount was) (?:earned or owed|awarded) (?:and|versus) (?:actually )?paid '
    r'for (?P<entity>[A-Z][A-Z0-9-]{1,49}) (?:in|for) (?P<year>20\d{2}) as of (?P<date>\d{4}-\d{2}-\d{2})',
)
CITATION = r'(?:(?:\. |\? )cite (?:the )?exact (?:original )?(?:source )?records)?'
BASIS = {
    'published_reconciliation':'Published reconciliation',
    'pre_settlement_projection':'Published pre-settlement result',
    'payer_final_notice':'Payer final determination',
}

SCOPE_CTE = """
WITH received AS (
  SELECT s.*, r.event_date, max(r.event_date) OVER () AS latest
  FROM received_settlement_scope s JOIN record r ON r.record_id=s.record_id AND r.patient_id=s.entity_id
  WHERE s.period_year=:year AND s.entity_id=:entity AND r.event_date<=:cutoff AND r.available_date<=:cutoff
), chosen AS (
  SELECT * FROM received WHERE event_date=latest
)
"""
SCOPE = SCOPE_CTE + "SELECT * FROM chosen"
FACTS = SCOPE_CTE + """
SELECT f.record_id,r.stream,r.event_date,r.available_date,f.role,f.version,
       f.amount_cents,f.amount_type,f.gross_cents,f.gross_type,f.adjusted_cents,f.adjusted_type,
       f.original_url,f.source_locator,f.transaction_id,f.reverses_record_id
FROM chosen s JOIN received_settlement_fact f ON f.entity_id=s.entity_id AND f.period_year=s.period_year
JOIN record r ON r.record_id=f.record_id AND r.patient_id=s.entity_id
WHERE r.event_date<=:cutoff AND r.available_date<=:cutoff
  AND ((f.record_id=s.result_id AND f.source_system=s.results_feed)
    OR (s.cash_feed IS NOT NULL AND f.source_system=s.cash_feed AND f.result_record_id=s.result_id))
ORDER BY r.event_date,f.record_id
"""


def request(question):
    text=' '.join(question.strip().rstrip('?.').split())
    for expression in FORMS:
        if match:=re.fullmatch(expression+CITATION,text,re.I):
            try:
                cutoff=date.fromisoformat(match['date'])
            except ValueError:
                return None
            return {'cutoff':cutoff.isoformat(),'year':int(match['year']),'entity':match['entity'].upper()}
    return None


def _money(cents):
    if cents is None:
        return 'unconfirmed'
    sign='-' if cents<0 else ''
    cents=abs(cents)
    return f'{sign}${cents//100:,}.{cents%100:02}'


def _scope(db, scope):
    cursor=db.execute(SCOPE,scope)
    definitions=cursor.fetchall()
    if len(definitions)!=1:
        return None
    review=dict(zip((column[0] for column in cursor.description),definitions[0]))
    if (review.get('basis') not in BASIS or
            not all(isinstance(review.get(key),str) and review[key] for key in ('version','result_id','results_feed')) or
            review['cash_complete'] not in (0,1) or
            (review['cash_complete'] and not review.get('cash_feed'))):
        return None
    if review['cash_complete']:
        through=date.fromisoformat(review.get('cash_covered_through') or '').isoformat()
        review['cash_complete']=through>=scope['cutoff']
    return review['record_id'],review

def _exact_result(rows, review):
    result=next((r for r in rows if r['record_id']==review['result_id']),None)
    if (result and result['role']==review['basis'] and result['version']==review['version']
            and all(result[field] in ('null',None,'integer') for field in ('gross_type','amount_type','adjusted_type'))
            and result['source_locator']
            and (review['basis']=='payer_final_notice' or (result['original_url'] or '').startswith('https://'))):
        return result

def _cleared_cash(rows, review):
    cash=[r for r in rows if r['record_id']!=review['result_id']]
    by_id={row['record_id']:row for row in cash}
    seen=set()
    linked={}
    for row in cash:
        transaction=row['transaction_id']
        if (row['version']!=review['version'] or not transaction or transaction in seen or not row['source_locator'] or
                row['amount_type']!='integer' or row['role'] not in ('cleared_cash','recoupment')):
            return None
        seen.add(transaction)
        original=row['reverses_record_id']
        if row['role']=='recoupment':
            prior=by_id.get(original)
            if (not prior or prior['role']!='cleared_cash' or prior['amount_type']!='integer' or
                    prior['event_date']>row['event_date'] or prior['amount_cents']*row['amount_cents']>=0):
                return None
            linked[original]=linked.get(original,0)+abs(row['amount_cents'])
            if linked[original]>abs(prior['amount_cents']):
                return None
        elif original:
            return None
    return cash


def _data(review, result, cash):
    reconciled=result['amount_cents']
    gross=result['gross_cents']
    cash_complete=cash is not None and bool(review['cash_complete'])
    cash_total=sum(row['amount_cents'] for row in cash or [])
    cash_net=cash_total if cash_complete else None
    # Only a payer's final notice establishes the amount against which to apply verified cash.
    difference=None
    if review['basis']=='payer_final_notice' and cash_net is not None and reconciled is not None:
        difference=reconciled-cash_net
    return {'version':review['version'],'basis':review['basis'],'published_or_final_amount_cents':reconciled,
            'reported_gross_result_cents':gross,'adjusted_result_cents':result['adjusted_cents'],'verified_cash_net_cents':cash_net,
            'documented_cash_subtotal_cents':cash_total if cash else None,'difference_cents':difference,
            'cash_coverage_complete':cash_complete}


def _unverified(question,scope):
    reason='The requested settlement account and original version could not be verified at this cutoff.'
    checklist=ask_context.evidence_checklist(OPERATION,scope,
        [{'id':'coverage','request':reason,'kind':'source','status':'open','evidence_ids':[]}])
    result=primary_findings.deliver(question,None,OPERATION,{},None,reason,[],
                                  'Versioned payer evidence',unmet=(reason,))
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
            registered=_scope(db,scope) if store.as_of(db)>=scope['cutoff'] else None
            if registered is None:
                return _unverified(question,scope)
            authority,review=registered
            params=scope
            binding=digest([OPERATION,'1',review['basis'],review['version'],
                            review['results_feed'],review['cash_feed'],review['cash_complete']])
            workflow=Plan(OPERATION+'/'+binding,FACTS,params,('record_id',))
            canonical=f'{OPERATION} {scope["entity"]} {scope["year"]} {scope["cutoff"]}'
            hit=bottles.match(canonical,statuses=('validated_native',),native_workflow=workflow) if reuse else None
            recipe,bound=hit if hit else ({'sql':FACTS},params)
            columns,values=store.run(recipe['sql'],bound,db)
            rows=[dict(zip(columns,row)) for row in values]
            original=_exact_result(rows,review)
            cash=_cleared_cash(rows,review)
    except sqlite3.OperationalError as exc:
        if str(exc).lower().startswith(('no such column:', 'no such table:')):
            return _unverified(question,scope)
        raise
    except (TypeError,ValueError):
        return _unverified(question,scope)

    items=[{'id':'coverage','request':'Received account and cutoff','kind':'source','status':'confirmed',
            'finding':review['version'],'evidence_ids':[authority]}]
    if original is None:
        reason='The original reconciliation could not be verified for this account and cutoff.'
        items.append({'id':'reconciliation','request':reason,'kind':'source','status':'open','evidence_ids':[],
                      'dependencies':[{'field':'payer_result','request':'Obtain the original result referenced by this review.',
                                       'record_ids':[review['result_id']]}]})
        unmet=(reason,)
        facts={}
        rows=[]
        text=reason
    else:
        facts=_data(review,original,cash)
        items.extend([
            {'id':'reconciliation','request':'Published or final determination','kind':'source','status':'confirmed',
             'finding':facts['published_or_final_amount_cents'],'evidence_ids':[original['record_id']]},
            {'id':'cash','request':'Cleared cash and remittance coverage','kind':'source',
             'status':'confirmed' if facts['cash_coverage_complete'] else 'open',
             'finding':facts['verified_cash_net_cents'],'evidence_ids':[authority,*(r['record_id'] for r in cash or [])]},
        ])
        if not facts['cash_coverage_complete']:
            cash_ids=[row['record_id'] for row in rows if row['record_id']!=original['record_id']]
            request_text=('Resolve the conflicting movement IDs or payment links with the remittance source.' if cash is None else
                          'Obtain a complete remittance statement covering the requested account and cutoff.')
            items[-1]['dependencies']=[{'field':'cash_movements','subject_id':scope['entity'],
                                         'request':request_text,'record_ids':[authority,*cash_ids]}]
        selected=facts['published_or_final_amount_cents']
        text=f'{BASIS[review["basis"]]} for {scope["year"]} is {_money(selected)}.'
        if facts['reported_gross_result_cents'] is not None:
            text+=f' Reported gross result is {_money(facts["reported_gross_result_cents"])}.'
        if facts['adjusted_result_cents'] is not None:
            text+=f' The adjusted published result is {_money(facts["adjusted_result_cents"])}.'
        unmet=()
        if facts['cash_coverage_complete']:
            text+=f' Verified net cash is {_money(facts["verified_cash_net_cents"])}.'
        elif cash is None:
            unmet=('The received cash records did not reconcile to unique same-account movements.',)
            text+=' '+unmet[0]
        else:
            text+=' Net cash remains unconfirmed because a complete remittance record was unavailable.'
            if facts['documented_cash_subtotal_cents'] is not None:
                text+=f' The visible cash subtotal is {_money(facts["documented_cash_subtotal_cents"])}.'
        if facts['difference_cents'] is not None:
            text+=f' Final amount less verified net movements is {_money(facts["difference_cents"])}.'
        rows=[original,*(cash or [])]
        ask_context.query_result(recipe['sql'],bound,columns,values,None)

    received_versions={row['record_id']:digest(row) for row in rows}
    received_versions[authority]=digest(review)
    checklist=ask_context.evidence_checklist(OPERATION,scope,items,source_versions=received_versions)
    result=primary_findings.deliver(question,None,OPERATION,facts,None,text,[],
                                  'Versioned payer evidence and exact recorded cash movements',rows=rows,unmet=unmet)
    result['answer']['facts'].update(facts)
    result['answer']['sources']=list(dict.fromkeys(r for item in items for r in item['evidence_ids']))
    verified=original is not None and cash is not None
    tier='bottles' if hit and verified else 'native_sql'
    result['tiered_core']['final_tier']=tier
    validation={'ok':verified,'checks':[{'name':'matching_result_and_bound_remittance','ok':verified}]}
    receipt=result['planner_receipt']
    receipt.update(final_tier=tier,evidence_checklist=checklist,validation=validation,
                   recipe={'sql':recipe['sql'],'params':bound,**({'bottle_id':recipe['id']} if tier=='bottles' else {})})
    if verified and reuse and not evaluation.active() and not ledger.hosted():
        if hit:
            bottles.used(recipe['id'],question,bound)
        else:
            specs={k:{'type':'int' if type(v) is int else 'text','value':v} for k,v in params.items()}
            bid,_=bottles.add(canonical,{'sql':FACTS,'params':specs,'rebind':('entity','cutoff'),
                'grain':list(workflow.grain)},validation,{'question':canonical,'original_question':question,
                'model':OPERATION,'native_workflow':workflow.name,'native_workflow_source':str(store.path().resolve())},
                status='validated_native')
            if bid is not None:
                receipt['saved_bottle']=bid
    return result
