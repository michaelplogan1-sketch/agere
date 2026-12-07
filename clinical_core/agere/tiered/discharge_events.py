"""Classify a complete index of known inpatient discharges using source-linked events."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
import json
import re

from ..clinical import ask_context, drug_classes
from . import aco, scoped_analytics, store


CONTRACT = (
    'One row per known inpatient discharge in a calendar period, optionally restricted by principal ICD prefixes '
    'and/or membership in a named payer in the discharge month. Link the same person to qualifying source records. '
    'The link operand prescription means the prescription-order source. An order link uses the named medication class, a window from stay start through discharge plus N days, and the '
    'earliest dispensing linked to an eligible order. Group by before discharge, stated consecutive day ranges, '
    'later, order without observed fill, and no order. Report follow-up coverage against the dispensing horizon. '
    'Explain that an unobserved linked fill cannot establish nonreceipt, nonuse or lack of dispensing elsewhere. '
    'A medical claim link uses the named payer, current/counted/final-paid records and an inclusive symmetric '
    'discharge-date tolerance. Group by any known payment, only unknown payments, or no matching claim. Report '
    'the payer feed received/availability horizons. Both support discharge and distinct-person counts, totals, '
    'source IDs and the limits of an absent match. Use the proposed operands ONLY if all requested filters, '
    'outputs, meanings and time windows are covered. Otherwise return uncovered.'
)


def applicable(question):
    q = question.casefold()
    return (re.search(r'\binpatient\b', q) and re.search(r'\bdischarg\w*', q)
            and (re.search(r'\bfirst fill\b|\bfirst dispensing\b', q)
                 or (re.search(r'\bclaims?\b', q) and re.search(r'\bpaid\b|\bpayment\b', q))))


def proposed(question, db):
    """Bind explicit source semantics before the planner checks coverage of the whole request."""
    q = question.casefold()
    period = scoped_analytics.calendar_period(q)
    if not period or not applicable(q) or re.search(
        r'\b(?:readmi\w*|transfers?|only women|only men|aged?|earliest discharge|last discharge|notes?|'
        r'exclud\w*|except|by (?:facility|hospital|quarter|month|sex)|admission month|secondary diagnos\w*)\b', q
    ):
        return None
    codes = {}
    if 'principal' in q and not scoped_analytics.clinical_codes(question, codes):
        return None
    payers = aco.observed_payers(question, db)
    if len(payers) > 1:
        return None
    payer = payers[0] if payers else None
    attributed = bool(re.search(r'\battribut\w*|\benrolled\b', q))
    if attributed and (not payer or not re.search(r'discharge month|month of (?:the |each )?discharge', q)):
        return None
    base = dict(start=period[0], end=period[1], principal=[v.rstrip('%') for v in codes.values()],
                membership=payer if attributed else None)
    number = r'(one|a|an|\d{1,3})'
    if 'claim' in q:
        tolerance = re.search(r'\bwithin '+number+r' (?:calendar )?days?\b', q)
        if not (payer and tolerance and all(s in q for s in ('current','counted','paid')) and
                re.search(r'\bunknown\b|\bmissing\b',q) and re.search(r'discharge date',q)):
            return None
        days = 1 if not tolerance[1].isdigit() else int(tolerance[1])
        return dict(**base, link='claim', payer=payer, tolerance=days)
    classes = [c for c in drug_classes.CLASSES if re.search(r'\b'+re.escape(c.replace('_',' '))+r's?\b',q)]
    intervals = sorted(set((int(a), int(b)) for a,b in re.findall(r'\b(?:days?\s+)?(\d+)\s*(?:to|through|[-–])\s*(\d+)\b',q)))
    anchor = re.search(r'\b(?:stay start|start of (?:the |each )?stay|admission)\b',q)
    upper = re.search(r'\b(?:(?:the|a|one) day|(\d{1,3}) days?) after discharge\b',q)
    if len(classes)!=1 or not anchor or not upper or not intervals or intervals[0][0]!=0:
        return None
    if any(hi < lo or (i and intervals[i-1][1]+1 != lo) for i,(lo,hi) in enumerate(intervals)):
        return None
    horizon = re.search(r'\b(\d+)[- ]day (?:follow[- ]?up )?window',q)
    return dict(**base, link='prescription', drug_class=classes[0], order_end=int(upper[1] or 1),
                intervals=[list(v) for v in intervals], followup=int(horizon[1]) if horizon else intervals[-1][1])


def records(db, statement, params):
    columns, values = store.run(statement, params, db)
    return [dict(zip(columns,row)) for row in values]


def day(value):
    return date.fromisoformat(value[:10])


def index_rows(db, plan):
    args = dict(lo=plan['start'], hi=plan['end'])
    predicates = ['v.has_inpatient=1', 'v.discharge_known=1', 'v.end_date BETWEEN :lo AND :hi']
    if plan['membership']:
        args['member_payer'] = plan['membership']
        predicates.append("EXISTS (SELECT 1 FROM member_month m WHERE m.patient_id=v.patient_id "
                          "AND m.month=substr(v.end_date,1,7) AND m.payer_id=:member_payer)")
    if plan['principal']:
        args['prefixes'] = json.dumps(plan['principal'])
        predicates.append("EXISTS (SELECT 1 FROM json_each(:prefixes) c WHERE "
                          "substr(upper(v.principal_icd10),1,length(c.value))=c.value)")
    sql = ('SELECT v.visit_group_id AS event_id,v.patient_id,v.start_date,v.end_date,v.principal_icd10 '
           'FROM visit_group v WHERE '+' AND '.join(predicates)+' ORDER BY event_id')
    selected = records(db,sql,args)
    if len(selected)>10000:
        raise ValueError('Discharge detail exceeds the interactive evidence budget.')
    return selected, sql, args


@dataclass
class Sources:
    events: list
    links: list
    horizons: dict


def sources(db, plan, events):
    people = json.dumps(sorted({v['patient_id'] for v in events}))
    keys = 'patient_id IN (SELECT value FROM json_each(:people))'
    starts = [day(e['start_date'] or e['end_date']) for e in events]
    ends = [day(e['end_date']) for e in events]
    if plan['link']=='claim':
        delta = timedelta(days=plan['tolerance'])
        lo,hi=(min(ends)-delta,max(ends)+delta) if ends else (None,None)
        sql = ('SELECT payer_claim_id AS source_id,patient_id,discharge_date AS link_date,paid_cents,payer_id,'
               'version_status,counts_in_metrics,final_status FROM payer_claim WHERE '+keys+
               ' AND payer_id=:payer AND discharge_date BETWEEN :lo AND :hi')
        params={'payer':plan['payer']}
        received,available=db.execute('SELECT max(claim_received_date),max(last_available_date) FROM payer_claim WHERE payer_id=?',
                                      (plan['payer'],)).fetchone()
        horizons=dict(latest_claim_received=received,latest_claim_available=available)
    else:
        lo,hi=(min(starts),max(ends)+timedelta(days=plan['order_end'])) if ends else (None,None)
        sql=('SELECT record_id AS source_id,patient_id,ordered_date AS link_date,drug_name,first_fill_date FROM prescription WHERE '
             +keys+' AND ordered_date BETWEEN :lo AND :hi')
        params={}
        horizons=dict(latest_dispensing=db.execute('SELECT max(fill_date) FROM fill').fetchone()[0])
    lo,hi=(lo.isoformat(),hi.isoformat()) if lo is not None else ('0001-01-01','0001-01-01')
    links=records(db,sql+' ORDER BY source_id LIMIT 100001',dict(params,people=people,lo=lo,hi=hi))
    if len(links)>100000:
        raise ValueError('Discharge source selection exceeds the interactive evidence budget.')
    return Sources(events,links,horizons)


def vocabulary(plan,db):
    names=['visit_group']
    if plan['membership']:
        names.append('member_month')
    names.extend(['prescription','fill'] if plan['link']=='prescription' else ['payer_claim'])
    fields={name:[r[1] for r in db.execute('PRAGMA table_info('+name+')')] for name in names}
    if not all(fields.values()):
        raise ValueError('A required source relation is unavailable')
    return dict(available_source_fields=fields, operand_meanings={
        'principal':'Principal diagnosis code prefixes on the inpatient stay.',
        'membership':'ACO/payer attribution in this warehouse is the payer_id on member_month for this person and the discharge calendar month. A practice or NPI is a separate, optional filter only if the user explicitly requests a practice or clinician. Null means no attribution restriction.',
        'prescription':'Qualifying written orders. first_fill_date belongs to that specific order.',
        'claim':'Qualifying same-person medical claims with the requested discharge-date tolerance.'})


def eligible(plan, link):
    if plan['link']=='claim':
        return (link['payer_id']==plan['payer'] and link['version_status']=='current' and
                link['counts_in_metrics']==1 and (link['final_status'] or '').lower()=='paid')
    return plan['drug_class'] in drug_classes.classify(link['drug_name'])


def bounds(plan,event):
    end=day(event['end_date'])
    if plan['link']=='claim':
        spread=timedelta(days=plan['tolerance'])
        return end-spread,end+spread
    return day(event['start_date'] or event['end_date']),end+timedelta(days=plan['order_end'])


def categories(plan):
    if plan['link']=='claim':
        return ['Matching claim with known paid amount','Matching claims with only unknown paid amounts','No matching claim']
    return (['First fill before discharge']+[f'First fill on days {lo}–{hi}' for lo,hi in plan['intervals']]
            +[f'First fill after day {plan["intervals"][-1][1]}','Order without an observed fill','No qualifying order'])


def classify(plan, event, matches, groups):
    if plan['link']=='claim':
        amounts=[m['paid_cents'] for m in matches if m['paid_cents'] is not None]
        return groups[0 if amounts else 1 if matches else 2],sum(amounts),None
    first=min((m['first_fill_date'] for m in matches if m['first_fill_date']),default=None)
    if not first:
        return groups[-2 if matches else -1],None,None
    elapsed=(day(first)-day(event['end_date'])).days
    category=groups[0] if elapsed<0 else next((groups[i+1] for i,(lo,hi) in enumerate(plan['intervals']) if lo<=elapsed<=hi),groups[-3])
    return category,None,first


def linked_rows(plan, src):
    by_patient=defaultdict(list)
    for link in src.links:
        if eligible(plan, link):
            by_patient[link['patient_id']].append(link)
    groups=categories(plan)
    result=[]
    for event in src.events:
        start,end=bounds(plan,event)
        matches=[m for m in by_patient[event['patient_id']] if start.isoformat()<=m['link_date']<=end.isoformat()]
        category,cents,first=classify(plan,event,matches,groups)
        result.append(dict(**event,category=category,source_ids=[m['source_id'] for m in matches],
                           first_linked_fill=first,known_paid_cents=cents))
    return result


def verify(db,plan,rows,src):
    """Independently reconstruct expected (discharge, source ID) pairs in SQL before releasing numbers."""
    events,sql,params=index_rows(db,plan)
    # Check membership without reusing the index query's WHERE/EXISTS expression.
    roster = set()
    if plan['membership']:
        roster = {tuple(v) for v in db.execute('SELECT patient_id,month FROM member_month WHERE payer_id=? AND month BETWEEN ? AND ?',
                         (plan['membership'],plan['start'][:7],plan['end'][:7]))}
    independently_eligible = set()
    for key,person,end,ip,known,code in db.execute(
            'SELECT visit_group_id,patient_id,end_date,has_inpatient,discharge_known,principal_icd10 '
            'FROM visit_group WHERE end_date BETWEEN ? AND ?', (plan['start'],plan['end'])):
        if not ip or not known or (plan['membership'] and (person,end[:7]) not in roster):
            continue
        if plan['principal'] and not (code or '').upper().startswith(tuple(plan['principal'])):
            continue
        independently_eligible.add((key,person,end))
    if {(r['event_id'],r['patient_id'],r['end_date']) for r in rows} != independently_eligible:
        raise ValueError('Discharge index differs from independent source membership')
    if events!=src.events or len({r['event_id'] for r in rows})!=len(events) or len(rows)!=len(events):
        raise ValueError('Discharge identity or membership mismatch')
    if plan['link']=='claim':
        join=("JOIN payer_claim p ON p.patient_id=i.patient_id AND p.payer_id=:payer AND p.counts_in_metrics=1 "
              "AND p.version_status='current' AND lower(p.final_status)='paid' AND "
              "abs(julianday(p.discharge_date)-julianday(i.end_date))<=:tol")
        fields='p.payer_claim_id,p.paid_cents,NULL'
        params.update(payer=plan['payer'],tol=plan['tolerance'])
    else:
        allowed=[name for name, in db.execute('SELECT DISTINCT drug_name FROM prescription') if plan['drug_class'] in drug_classes.classify(name)]
        join=("JOIN prescription p ON p.patient_id=i.patient_id AND p.drug_name IN (SELECT value FROM json_each(:names)) "
              "AND p.ordered_date BETWEEN coalesce(i.start_date,i.end_date) AND date(i.end_date,:until)")
        fields='p.record_id,NULL,p.first_fill_date'
        params.update(names=json.dumps(allowed),until='+'+str(plan['order_end'])+' day')
    cols,match_rows=store.run('WITH idx AS ('+sql+') SELECT i.event_id,'+fields+' FROM idx i '+join,params,db)
    expected=defaultdict(dict)
    for idx,key,cents,first in match_rows:
        expected[idx][key]=(cents,first)
    by_id={v['event_id']:v for v in events}
    for row in rows:
        event=by_id.get(row['event_id'])
        if not event or any(row[k]!=v for k,v in event.items()):
            raise ValueError('Discharge person, diagnosis or index dates changed')
        pairs=expected[row['event_id']]
        if len(pairs)!=len(row['source_ids']) or set(pairs)!=set(row['source_ids']):
            raise ValueError('Linked source records differ from the independent join')
        first=min((d for _,d in pairs.values() if d),default=None)
        cents=sum(c for c,_ in pairs.values() if c is not None)
        if plan['link']=='claim':
            if cents!=row['known_paid_cents'] or row['category']!=categories(plan)[0 if any(c is not None for c,_ in pairs.values()) else 1 if pairs else 2]:
                raise ValueError('Claim amount or payment group changed')
        else:
            delay=(day(first)-day(event['end_date'])).days if first else None
            pos=(0 if delay is not None and delay<0 else
                 1+sum(delay>hi for _,hi in plan['intervals']) if delay is not None else
                 len(categories(plan))-(2 if pairs else 1))
            if first!=row['first_linked_fill'] or categories(plan)[pos]!=row['category']:
                raise ValueError('First dispensing or timing group changed')


def retain(question,plan,computed):
    """Keep verified result relations addressable when another part needs a different tool."""
    summary,headline,details=computed
    # The session's existing SQL-result mechanism reopens these exact rows locally.
    # No model has to recreate the membership or infer record IDs from prose.
    for block in [dict(columns=list(summary[0]),rows=[list(v.values()) for v in summary]),*details]:
        columns=block['columns']
        if not all(re.fullmatch(r'[a-z][a-z0-9_]*',c) for c in columns):
            raise ValueError('Unexpected projection field')
        packed=json.dumps(block['rows'],separators=(',',':'))
        if len(packed.encode())>1_000_000:
            continue
        fields=', '.join(f"json_extract(value,'$[{i}]') AS {name}" for i,name in enumerate(columns))
        sql=f'SELECT {fields} FROM json_each(:agere_rows_discharge)'
        ask_context.query_result(sql,{'agere_rows_discharge':packed},columns,block['rows'],None)
    ask_context.remember('verified_specialist_scope',dict(question=question,operands=plan,
        findings=headline,authority='Only under these source predicates. Continue the original question for uncovered requirements.'))


def execute(question,plan,db):
    events,_,_=index_rows(db,plan)
    src=sources(db,plan,events)
    facts=linked_rows(plan,src)
    verify(db,plan,facts,src)
    groups=categories(plan)
    summary=[]
    for group in groups:
        members=[row for row in facts if row['category']==group]
        counts=dict(group=group,discharges=len(members),distinct_people=len({r['patient_id'] for r in members}))
        if plan['link']=='claim':
            counts['known_paid_dollars']=sum(row['known_paid_cents'] for row in members)/100
        summary.append(counts)
    total=len(facts);people=len({e['patient_id'] for e in facts})
    lines=[f'{total} eligible known inpatient discharges in {people} distinct people.']
    lines.extend(f"{g['group']}: {g['discharges']} discharges, {g['distinct_people']} distinct people"
                 +(f", \u0024{g['known_paid_dollars']:,.2f} in known payments." if 'known_paid_dollars' in g else '.') for g in summary)
    if plan['link']=='claim':
        lines.append(f"Latest claim received: {src.horizons['latest_claim_received'] or 'unknown'}. Latest claim availability: {src.horizons['latest_claim_available'] or 'unknown'} (all claims for this payer).")
        lines.append('An unmatched discharge has no qualifying claim in this feed and window. Lag, another payer, absent discharge dates or differing dates can explain this. It does not establish that the stay or payment never occurred. Known dollars exclude unknown amounts. A claim matching multiple discharges contributes to each matched discharge.')
    else:
        horizon=src.horizons['latest_dispensing']
        count=sum(day(e['end_date'])+timedelta(days=plan['followup'])>day(horizon) for e in events) if horizon else None
        lines.append(f"Latest dispensing: {horizon or 'unknown'}. Discharges whose {plan['followup']}-day window extends past that date: {count if count is not None else 'unknown'}.")
        lines.append('No observed fill means no dispensing linked to a qualifying order in this source. It does not establish that the person never obtained or took the medication.')
    def table(title, rows, fields):
        return dict(title=title,columns=fields,rows=[[r.get(f) for f in fields] for r in rows])
    fields=['event_id','patient_id','principal_icd10','start_date','end_date','category','source_ids',
            'first_linked_fill' if plan['link']=='prescription' else 'known_paid_cents']
    used={k for row in facts for k in row['source_ids']}
    links=[v for v in src.links if v['source_id'] in used]
    evidence=[table('One row per eligible discharge',facts,fields),
              table('Original linked records',links,['source_id','patient_id','link_date']+
                    (['drug_name','first_fill_date'] if plan['link']=='prescription' else ['payer_id','version_status','counts_in_metrics','final_status','paid_cents']))]
    return summary,' '.join(lines),evidence
