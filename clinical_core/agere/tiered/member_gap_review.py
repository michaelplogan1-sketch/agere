"""Three nested member counts with model-selected vocabulary and source-owned SQL."""
import calendar
from dataclasses import replace
from datetime import date, timedelta
import json
import os
import re

from ..clinical import system_one


def lookback(question, population):
    if not population or not {'eligible_members','roster_conditions','roster_fill_history','roster_visit_history'} <= population.relations.keys():
        return None
    text = question.casefold()
    months = re.search(r'\b(?:preceding|previous|prior|past|last)\s+(\d{1,2})\s+months?\b',text)
    if not (months and 1 <= int(months[1]) <= 60 and population.params.get('condition_cutoff')
            and 'covering' in text and 'fill' in text and 'completed' in text and 'visit' in text
            and re.search(r'\b(?:of those|among those|with the fill gap|among the fill)',text)):
        return None
    return int(months[1])


def count_query(n_codes, n_specialties):
    codes = ','.join(f':gap_code{i}' for i in range(n_codes))
    specialties = ','.join(f':gap_specialty{i}' for i in range(n_specialties))
    return f"""WITH qualified AS (
        SELECT DISTINCT patient_id FROM roster_conditions WHERE icd10 IN ({codes})
    ), covered AS (
        SELECT patient_id FROM roster_fill_history WHERE drug_class=:gap_class
        AND fill_date<=:condition_cutoff AND supply_end>=:condition_cutoff
    ), fill_gap AS (
        SELECT patient_id FROM qualified EXCEPT SELECT patient_id FROM covered
    ), seen AS (
        SELECT patient_id FROM roster_visit_history WHERE status='completed'
        AND attending_specialty IN ({specialties})
        AND event_date BETWEEN :gap_visit_start AND :condition_cutoff AND available_date<=:condition_cutoff
    ), both_gaps AS (
        SELECT patient_id FROM fill_gap EXCEPT SELECT patient_id FROM seen
    ) SELECT (SELECT count(*) FROM qualified) AS qualifying_people,
        (SELECT count(*) FROM fill_gap) AS without_covering_fill,
        (SELECT count(*) FROM both_gaps) AS fill_gap_without_completed_visit"""


def execute(spec, months, population, db):
    if not isinstance(spec,dict) or set(spec) != {'icd10','drug_class','specialties'}:
        raise ValueError('Supply ICD-10 codes, one dispersion class and completed visit specialties.')
    codes, drug, specialties = spec['icd10'], spec['drug_class'], spec['specialties']
    if not (isinstance(codes,list) and 1 <= len(codes) <= 24 and all(
            isinstance(c,str) and re.fullmatch(r'[A-Z][0-9][0-9A-Z](?:\.[0-9A-Z]{1,4})?',c) for c in codes)
            and isinstance(drug,str) and re.fullmatch(r'[a-z0-9_]{1,70}',drug)
            and isinstance(specialties,list) and 1 <= len(specialties) <= 12
            and all(isinstance(v,str) and 0<len(v)<=100 for v in specialties)):
        raise ValueError('The selection needs valid source codes, a class and specialty names.')
    if not db.execute('SELECT 1 FROM fill WHERE drug_class=? LIMIT 1',(drug,)).fetchone():
        raise ValueError('The dispensing class is missing from the source vocabulary.')
    catalog = {r[0].casefold():r[0] for r in db.execute('SELECT DISTINCT specialty FROM clinician WHERE specialty IS NOT NULL')}
    if any(v.casefold() not in catalog for v in specialties):
        raise ValueError('Select specialties from the supplied clinician directory.')
    specialties = list(dict.fromkeys(catalog[v.casefold()] for v in specialties))
    cutoff = date.fromisoformat(population.params['condition_cutoff'])
    year, month = divmod(cutoff.year*12 + cutoff.month-1-months,12)
    start = date(year,month+1,min(cutoff.day,calendar.monthrange(year,month+1)[1])) + timedelta(days=1)
    params = {**population.params,'gap_class':drug,'gap_visit_start':start.isoformat(),
              **{f'gap_code{i}':v for i,v in enumerate(codes)},
              **{f'gap_specialty{i}':v for i,v in enumerate(specialties)}}
    sql = count_query(len(codes),len(specialties))
    observed = replace(population,params=params).execute(sql,db)
    observed['nested_member_gaps'] = {'icd10':codes,'drug_class':drug,'specialties':specialties}
    return observed


def review(question, table, as_of, steps):
    from ..clinical import ask_context
    spec = table['nested_member_gaps']
    params = table['params']
    canonical = count_query(len(spec['icd10']),len(spec['specialties']))
    rows = table['rows']
    if (table['analysis_sql'] != canonical or len(rows)!=1 or len(rows[0])!=3 or
            not all(type(n) is int for n in rows[0]) or not 0 <= rows[0][2] <= rows[0][1] <= rows[0][0]):
        return {'accepted':False,'unresolved':['The executed computation does not bind the last count to the fill-gap population.']}
    total, gap, both = rows[0]
    cutoff, start = params['condition_cutoff'], params['gap_visit_start']
    proof = {'original_question':question,'roster':table['source'],'executed_sql':canonical,
             'relation_definitions':table['execution_scope']['definitions'],'bound_values':params,
             'ordered_counts':[total,gap,both]}
    criteria = {'matches':'Every part of this check is supported by the executed calculation.',
                'different':'A material constraint or requested finding differs or is missing.',
                'unknown':'The evidence is insufficient to decide.'}
    checks = {'population':'Match the requested payer, month, unique people, condition codes, allowed condition sources and cutoff.',
              'coverage':'Check the drug class and whether a fill covers the requested day, even if dispensed earlier.',
              'visit_gap':'Check specialty, completion and visit window. The last count must be within the fill-gap group. Check for any additional unanswered request.'}
    questions = {k:{'type':'choice','instructions':v,'criteria':criteria} for k,v in checks.items()}
    providers = [p for p in os.environ.get('AGERE_DOCUMENT_TYPED_ORDER','perplexity,jev').split(',')
                 if system_one.available().get(p.strip())]
    result = system_one.judge_fields('Check the actual SQL against the original request. Return one decision per check.',
        questions,[{'id':'executed_count_query','date':as_of,'text':json.dumps(proof,separators=(',',':'))}],
        as_of=as_of,order=[p.strip() for p in providers[:1]],threshold=.8,
        ledger=os.environ.get('AGERE_TIERED_S1_LEDGER') or os.environ.get('AGERE_LEDGER_PATH'))
    for attempt in result['steps']:
        if attempt.get('attempted') or attempt.get('status') in ('answered','partial'):
            steps.append({'tier':'system1','model':attempt.get('provider'),'usd':attempt.get('cost_usd') or 0.0,
                          'tokens':0,'outcome':attempt['status'],'cache_hit':bool(attempt.get('cache_hit')),
                          'request_hash':attempt.get('request_hash')})
    judgments=result['judgments']
    unresolved=[checks[k] for k in checks if not (judgments[k].get('decided_by') and judgments[k]['label']=='matches')]
    audit={'accepted':not unresolved,'unresolved':unresolved,'judgments':judgments,'attempts':result['steps']}
    ask_context.remember('system_one_count_review',audit)
    label=', '.join(spec['icd10'])
    specialty=', '.join(spec['specialties'])
    return {**audit,'summary':(f"For {params['payer']}'s {params['month']} roster, {total} unique people had a recorded condition "
            f"({label}) available by {cutoff}, including lab-derived condition records. Of those, {gap} lacked a covering "
            f"{spec['drug_class'].replace('_',' ')} fill on {cutoff}. Of those with the fill gap, {both} had no recorded "
            f"completed visit in {specialty} from {start} through {cutoff}. Fill coverage uses dispensing and supply dates; "
            "it does not establish ingestion or when the warehouse received the fill.")}
