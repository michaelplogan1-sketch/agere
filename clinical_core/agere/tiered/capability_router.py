"""Select available operations by their contracts and bind parameters before reading patient facts."""
from collections import defaultdict
from contextlib import closing
from datetime import date, timedelta
import json
import math
import re
import sqlite3
import statistics
import time

from ..clinical import ask_context
from ..phi_route import PHIRouteRefused
from . import chart_intent, chart_operations, cohort_evidence, models, store

CATALOG = {
    'exposure_trend': ('single chart', ('measurement','fill'), 'Compare paired blood pressure or another numeric observation over calendar years or months, '
        'with counts and means for all readings and concurrent named drug dispensing combinations. Includes a descriptive interpretation of the trajectory, sparse samples, and limits of causal inference from dispensing. Parameters: start,end,as_of (ISO dates), '
        'period (year/month), measures (ordered concept keys, e.g. systolic_bp and diastolic_bp), drugs (literal ingredient names in question).'),
    'panel_screen': ('warehouse',('patient','condition','measurement','fill','clinician','visit'), 'Screen one explicitly identified PCP panel with required recorded diagnoses, '
        'latest exact lab in a requested window, then separate a possible medication gap and a specialty follow-up gap. Return each eligible person, '
        'lab date, presence of covering fill and completed specialty visit, each flag and both. No eligibility conclusion beyond supplied rule. '
        'Parameters: owner (exact PCP ID), as_of, lab_start, visit_start (ISO dates), icd_prefixes (one prefix for each required diagnosis), '
        'measure (one concept), drug_class, specialty, drug_min (inclusive lab threshold for drug), referral_below (exclusive lab threshold for referral), adults_only (boolean). '
        'Pending referral status is unknown unless separately adjudicated. Does not determine referral order status.'),
    'medication_matrix': ('warehouse',('fill','condition','clinical_note','measurement'), 'HFrEF four-pillar dispensing and guideline dose review with original note review; can separate clinical intolerance, historical decisions and absent documentation. '
        'Executor binds its own population, dates, targets and notes. Parameters: {}.'),
    'bp_note_review': ('warehouse',('clinical_note','measurement'), 'Review actions in signed BP follow-up notes linked to same-day BP and recent potassium/creatinine. Executor checks exact scope. Parameters: {}.'),
}
PLAN = """Bind independently executable evidence work. Select the most specific available capability that can execute any requested part without changing its meaning.
Return JSON {"tool":"key or general","params":{},"uncovered":[]} and fill the chosen capability's parameters.
Do not inspect or invent patient facts. Use general only if no listed capability can produce relevant scoped evidence. If another part needs a separate tool or written deliverable, still return the selected tool and valid parameters, and list only that additional need in uncovered. Each uncovered item must have kind (causal_estimate, treatment_change, other) and quote (the user's exact words requesting that extra work). A possibility, limitation, or potential interpretation is not an extra request. An open-ended question about what the results mean is satisfied by a descriptive interpretation of evidence.
A request to acknowledge unavailable evidence or a limit of inference is covered. Never infer a physician identity.
Use dates exactly as anchored by the user; a requested lookback of one year can start the day after the same date last year.
Use the latest source date for as_of when a single-chart request has no explicit as-of. Identify named drugs by their ingredient.
A descriptive interpretation of observed measurements and limitations of causal inference is supported. Only explicitly requested treatment decisions or estimates of a causal effect are separate needs. No SQL or answer text."""


def remaining_requests(question, proposed):
    """A high-impact escalation requires a request attributable to the user."""
    if not isinstance(proposed,list):
        raise ValueError('Malformed coverage decision')
    remaining=[]
    language={
        'treatment_change':r'\b(?:should|recommend\w*|chang\w*|adjust\w*|increase|decrease|stop|start|switch|titrate|prescri\w*|regimen|dose to take|what (?:medicine|medication|dose) (?:do|would))\b',
        'causal_estimate':r'\b(?:caus\w*|because of|attribut\w*|effect of|effect on|impact|influence|responsible|made|make|help(?:ed)?|effective|work(?:ed)?|lower(?:ed)?|improve[ds]?)\b',
    }
    for item in proposed:
        if not isinstance(item,dict) or not isinstance(item.get('quote'),str) or not item['quote'].strip() or item['quote'].casefold() not in question.casefold():
            raise ValueError('Unbound additional request')
        kind=item.get('kind')
        if kind in language and not re.search(language[kind],item['quote'],re.I):
            continue
        remaining.append(item)
    return remaining


def rows(db, query, params, people=None):
    return cohort_evidence.materialize(db,query,params,people)


def day(value):
    return date.fromisoformat(value).isoformat()


def names(values, maximum):
    if not isinstance(values,list) or not 1<=len(values)<=maximum or any(not isinstance(v,str) or not v.strip() for v in values):
        raise ValueError('Missing named dimensions')
    return list(dict.fromkeys(values))


def exposure(db,p,question,person,clock):
    start,end,cutoff=map(day,(p['start'],p['end'],p['as_of']))
    drugs=names(p['drugs'],6)
    measures=names(p['measures'],5)
    if (not start<=end<=cutoff<=clock or p['period'] not in ('year','month') or
        any(not re.search(r'\b'+re.escape(d)+r'\b',question,re.I) for d in drugs) or
        any(not re.fullmatch('[a-z][a-z0-9_]+',m) for m in measures)):
        raise ValueError('Unbound measurement or exposure')
    params={'person':person,'lo':start,'hi':end,'cutoff':cutoff,'concepts':json.dumps(measures)}
    observations=rows(db,"""SELECT record_id,event_date,concept,value,unit FROM measurement
        WHERE patient_id=:person AND concept IN (SELECT value FROM json_each(:concepts))
        AND event_date BETWEEN :lo AND :hi AND available_date<=:cutoff AND typeof(value) IN ('integer','real')
        AND coalesce(result_current,1)=1 AND excluded_reason IS NULL AND coalesce(value_censor,'') IN ('','=')
        ORDER BY event_date,record_id""",params,[person])
    fills=rows(db,"""SELECT DISTINCT f.fill_id,f.drug_name,f.fill_date,f.supply_end FROM fill f
        JOIN json_each('['||replace(json_quote(f.record_ids),',','","')||']') j
        JOIN record r ON r.patient_id=f.patient_id AND r.record_id=trim(j.value)
        WHERE f.patient_id=:person AND f.fill_date<=:hi AND f.supply_end>=:lo AND r.available_date<=:cutoff""",params,[person])
    paired=defaultdict(lambda:defaultdict(set))
    for r in observations:
        paired[r['event_date'],r['record_id']][r['concept']].add((r['value'],r['unit']))
    output=[];groups=defaultdict(list)
    for (dt,rid),values in paired.items():
        if any(len(values[m])!=1 for m in measures):continue
        active=tuple(d for d in drugs if any(re.search(r'\b'+re.escape(d)+r'\b',f['drug_name'] or '',re.I)
                       and f['fill_date']<=dt<=f['supply_end'] for f in fills))
        period=dt[:4] if p['period']=='year' else dt[:7]
        line=[next(iter(values[m])) for m in measures]
        for group in ('all', ' + '.join(active) if active else 'neither' if len(drugs)==2 else 'none'):
            groups[period,group,tuple(v[1] for v in line)].append([v[0] for v in line])
    for (period,group,units),entries in sorted(groups.items()):
        output.append({'period':period,'dispensed_supply':group,'readings':len(entries),
            **{f'mean_{m}':round(statistics.mean(v[i] for v in entries),1) for i,m in enumerate(measures)},
            'units':', '.join(dict.fromkeys(units))})
    annual=[r for r in output if r['dispensed_supply']=='all']
    facts=' '.join(f"{r['period']}: "+'/'.join(f"{r['mean_'+m]:g}" for m in measures)+f" {r['units']} ({r['readings']} readings)." for r in annual)
    if len(annual)>1 and all(r['units']==annual[0]['units'] for r in annual):
        first,last=annual[0],annual[-1]
        changes=', '.join(f"{m.replace('_',' ')} {last['mean_'+m]-first['mean_'+m]:+g}" for m in measures)
        facts+=f" Change in observed averages from {first['period']} to {last['period']}: {changes} {first['units']}."
    return output, facts or 'No complete qualifying measurement in this chart and window.',[
        'Medication groups use recorded dispensed supply covering the reading date, inclusive. Missing supply, adherence, the prescribed indication and a causal medication effect are distinct.',
        'The table includes each observed medication combination and all readings for each period.'],['complete measurement records','dispense interval join','grouped means']


def panel(db,p,question,clock):
    cutoff,lo,vislo=map(day,(p['as_of'],p['lab_start'],p['visit_start']))
    owner=p['owner'];prefixes=names(p['icd_prefixes'],8)
    floor,limit=float(p['drug_min']),float(p['referral_below'])
    if (not lo<=cutoff<=clock or not vislo<=cutoff or not isinstance(owner,str) or owner.casefold() not in question.casefold()
        or not all(re.fullmatch(r'[A-Z][0-9][0-9A-Z](?:\.[0-9A-Z]+)?',v) for v in prefixes)
        or not all(math.isfinite(v) for v in (floor,limit)) or type(p['adults_only'])!=bool):
        raise ValueError('Unbound panel or criteria')
    params=dict(p,owner=owner,day=cutoff,prefixes=json.dumps(prefixes),number=len(prefixes))
    sql="""WITH eligible AS (SELECT t.patient_id FROM patient t WHERE lower(t.pcp_clinician_id)=lower(:owner)
        AND (:adults_only=0 OR coalesce(cast((julianday(:day)-julianday(t.birth_date))/365.2425 AS integer),t.age_latest,t.age_reported)>=18)
        AND NOT EXISTS(SELECT 1 FROM json_each(:prefixes) j WHERE NOT EXISTS(
        SELECT 1 FROM condition c WHERE c.patient_id=t.patient_id AND c.icd10 LIKE j.value||'%'
        AND c.available_date<=:day AND c.event_date<=:day))),
        ranked AS (SELECT m.*,row_number() OVER(PARTITION BY m.patient_id ORDER BY m.event_date DESC,m.available_date DESC,m.record_id) seq
        FROM measurement m JOIN eligible e USING(patient_id) WHERE m.concept=:measure AND typeof(m.value) IN ('integer','real')
        AND m.event_date BETWEEN :lab_start AND :day AND m.available_date<=:day AND coalesce(m.result_current,1)=1
        AND m.excluded_reason IS NULL AND coalesce(m.value_censor,'') IN ('','=')),
        covered AS (SELECT DISTINCT f.patient_id FROM ask_dispense_source f JOIN eligible USING(patient_id)
        WHERE f.drug_class=:drug_class AND f.fill_date<=:day AND f.supply_end>=:day AND f.available_date<=:day),
        contacts AS (SELECT DISTINCT v.patient_id FROM visit v JOIN eligible USING(patient_id)
        JOIN clinician s ON s.clinician_id=v.attending_clinician_id WHERE lower(s.specialty)=lower(:specialty)
        AND lower(v.status)='completed' AND v.event_date BETWEEN :visit_start AND :day AND v.available_date<=:day)
        SELECT e.patient_id,r.value AS latest_value,r.unit,r.event_date AS measured_date,r.record_id AS measurement_source,
        c.patient_id IS NOT NULL AS covering_fill,n.patient_id IS NOT NULL AS completed_specialty_visit
        FROM eligible e LEFT JOIN ranked r ON r.patient_id=e.patient_id AND r.seq=1 LEFT JOIN covered c USING(patient_id)
        LEFT JOIN contacts n USING(patient_id) ORDER BY e.patient_id"""
    result=rows(db,sql,params)
    for row in result:
        value=row['latest_value']
        row['medication_review']=None if value is None else bool(value>=floor and not row['covering_fill'])
        row['referral_review']=None if value is None else bool(value<limit and not row['completed_specialty_visit'])
        row['both']=None if value is None else row['medication_review'] and row['referral_review']
    identifiers=[r['patient_id'] for r in result]
    eligible_sql=sql.split('ranked AS (',1)[0].rstrip().rstrip(',')+' SELECT patient_id FROM eligible'
    expected=[r['patient_id'] for r in rows(db,eligible_sql,params)]
    coverage=cohort_evidence.reconcile(expected,identifiers)
    if not coverage['complete'] or any(r['latest_value'] is None and (r['medication_review'] is not None or r['referral_review'] is not None) for r in result):
        raise ValueError('The returned panel failed verification')
    ask_context.remember('verified_panel',coverage)
    headline=(f"{len(result)} patients meet the panel and diagnosis criteria. "
        f"{sum(r['medication_review'] is True for r in result)} meet the medication review rule, "
        f"{sum(r['referral_review'] is True for r in result)} meet the specialty review rule, "
        f"and {sum(r['both'] is True for r in result)} meet both. "
        f"{sum(r['latest_value'] is None for r in result)} lack a qualifying measurement.")
    return result,headline,['These are review flags. Dispensing does not establish use or exclude outside supply. A missing visit does not establish absence of a pending referral or outside care.'],['assigned panel and diagnosis intersection','latest dated exact lab','dispense coverage','completed specialty visits','patient-level rule evaluation']


def dispatch(question, person=None, *, steps=None, s1_ledger=None):
    from . import bp_note_worklist, medication_cohort, warehouse_gpt
    scope = 'single chart' if person else 'warehouse'
    people = [person] if person else None
    if not warehouse_gpt.subscription_planner(first_line=True) or not warehouse_gpt.registered_scope(people, personal=bool(person)):
        return None
    if person is None:
        from . import source_composition
        composed = source_composition.answer(question, s1_ledger, steps)
        if composed is not None:
            return composed
    # A cheap broad prefilter keeps simple lookups on their established economical path.
    if not re.search(r'\b(years?|months?|annual|trend\w*|change\w*|panel|cohort|patients?|pillars?|notes?|population|roster)\b', question, re.I):
        return None
    started = time.monotonic()
    trace = {'scope':scope}
    try:
        with closing(store.connect(cohort=people)) as db:
            clock = store.as_of(db)
            tables = {name for (name,) in db.execute("SELECT name FROM sqlite_master UNION SELECT name FROM sqlite_temp_master")}
            available = {key:description for key,(audience,required,description) in CATALOG.items()
                         if audience == scope and set(required) <= tables}
            chart_tools={k:desc for k,(required,desc) in chart_operations.TOOLS.items() if person and set(required)<=tables and (k!='prescription_history' or 'medication' in tables)}
            if not person:
                # A named person or a reference to "patients" is not a request for a panel
                # screen. The two documentary operators have their own tested admission
                # predicates. An inapplicable menu leaves the full question to Ask.
                possible = {
                    'panel_screen': bool(re.search(r'\b(?:panel|patients|roster|members|cohort|people)\b',question,re.I)
                                         and re.search(r'prescri|medicat|dispens|therap|\bfill|inhibitor|sglt|regimen|referr|specialist|nephrolog|screen|qualif|eligible',question,re.I)),
                    'medication_matrix': medication_cohort.candidate(question),
                    'bp_note_review': bp_note_worklist.candidate(question),
                }
                available = {key:desc for key,desc in available.items() if possible.get(key,True)}
            trace['available'] = list(available)+list(chart_tools)
            if not available and not chart_tools:
                trace['outcome']='no_relevant_specialist'
                return None
            # This executor already binds and checks every requested clause. A
            # second model call to select the same executor adds no evidence.
            if 'medication_matrix' in available and medication_cohort.candidate(question):
                trace.update(selected='medication_matrix',binding='executor clause contract')
                result=medication_cohort.answer(question)
                if result is None:
                    trace['outcome']='executor_handoff'
                    return None
                trace['outcome']='executed'
                result['planner_receipt']['tool_selection']=trace.copy()
                return result
            binding=chart_intent.bind(question,clock,chart_tools) if chart_tools else None
            if binding:
                trace['binding']='complete calendar-year chart clauses'
                step={'model':'code','usd':0,'paid_calls':0}
            else:
                instruction=PLAN
                if chart_tools:
                    instruction+=' For composable chart operations use {"tool":"compose","params":{"operations":[{"tool":"operation_name","start":null,"end":null}]},"uncovered":[]}. Select EVERY requested compatible operation independently. '+chart_operations.CONTRACT
                raw,step = models._claude(models.SLM, instruction, json.dumps({'request':question,'scope':scope,
                    'source_as_of':clock,'capabilities':available,'composable_operations':chart_tools,'dispensing_table_present':'fill' in tables,
                    'source_vocabulary':{'systolic BP':'systolic_bp','diastolic BP':'diastolic_bp','eGFR':'egfr',
                        'SGLT2 inhibitor':'sglt2_inhibitor','type 2 diabetes':'E11','chronic kidney disease':'N18'}}),
                    effort='low', account_attempt=True, timeout=65)
                binding = models._json(raw)
            key,params = binding['tool'],binding['params']
            trace.update(selected=key,uncovered=binding['uncovered'],parameters=params)
            if (key not in available and not (key=='compose' and chart_tools)) or not isinstance(binding['uncovered'],list) or not isinstance(params,dict):
                trace['outcome']='handoff'
                return None
            if key=='compose':
                result=chart_operations.compose(db,question,person,clock,params['operations'],chart_tools)
            elif key in ('panel_screen','exposure_trend'):
                if key == 'exposure_trend':
                    table,headline,limits,operators = exposure(db,params,question,person,clock)
                else:
                    for table_name,column,value in [('measurement','concept',params['measure']),('fill','drug_class',params['drug_class']),('clinician','specialty',params['specialty'])]:
                        if not db.execute(f'SELECT 1 FROM {table_name} WHERE {column}=? COLLATE NOCASE LIMIT 1',(value,)).fetchone():
                            raise ValueError(f'Unrecognized {column}')
                    table,headline,limits,operators = panel(db,params,question,clock)
                answer = {'status':'answered','answer_type':'table','headline':headline,'table':table,'limitations':limits,
                          'grounding':operators,'sources':[],'facts':{'rows':len(table)}}
                result = {'question':question,'answer':answer,'route':'tiered_core','workflow':[],'results':[],
                          'graph':{'interpretation':question,'coverage':'supported_observation','unmet_requirements':[],
                                   'nodes':[{'id':key,'operation':key,'purpose':headline}]},
                          'planner_receipt':{'route':'tiered_core','final_tier':key,'steps':[],'operators':operators,'escalations':[]},
                          'tiered_core':{'final_tier':key,'seconds':round(time.monotonic()-started,2),'escalations':[]}}
            else:
                result = (medication_cohort if key=='medication_matrix' else bp_note_worklist).answer(question)
                if result is None:
                    trace['outcome']='executor_handoff'
                    return None
        unresolved=remaining_requests(question,binding['uncovered'])
        trace['uncovered']=unresolved
        if unresolved:
            answer=result['answer']
            # The complete computed relation stays in request context across a handoff,
            # using the same retained-table representation as any other observed query.
            for block in answer.get('evidence_tables') or []:
                ask_context.remember('partial_chart_evidence',{'title':block['title'],'columns':block['columns'],'rows':block['rows'][:12],'total_rows':len(block['rows']),'complete':len(block['rows'])<=12},cohort=people)
            table=answer.get('table') or []
            if table:
                columns=list(table[0])
                records=[[row.get(field) for field in columns] for row in table]
                wire=json.dumps(records,allow_nan=False)
                trace['computed_rows']=len(records)
                if len(wire.encode())<=2_000_000 and all(re.fullmatch('[a-z][a-z0-9_]*',k) for k in columns):
                    fields=', '.join(f"json_extract(value,'$[{i}]') AS {column}" for i,column in enumerate(columns))
                    with closing(store.connect(cohort=people)) as db:
                        cohort_evidence.materialize(db,f'SELECT {fields} FROM json_each(:agere_rows_capability)',
                                                    {'agere_rows_capability':wire},people)
                ask_context.remember('computed_capability_result',
                    {'tool':key,'headline':answer.get('headline'),'remaining':unresolved,
                     'rows':len(records),'limitations':answer.get('limitations')},cohort=people)
            trace['outcome']='partial_handoff'
            return None
        receipt = result['planner_receipt']
        trace['outcome'] = 'executed'
        receipt['tool_selection'] = trace.copy()
        selection_calls=step.get('paid_calls',1)
        receipt['steps'].insert(0, dict(step,stage='select_capability',tier='plan',paid_calls=selection_calls))
        calls = selection_calls + (receipt.get('new_paid_api_calls') or 0)
        cost = (step.get('usd') or 0) + (receipt.get('known_api_estimate_usd') or 0)
        receipt.update(new_paid_api_calls=calls,known_api_estimate_usd=cost)
        result.update(new_paid_api_calls=calls,planning_economics={'known_api_estimate_usd':cost,'new_api_estimate_usd':cost})
        return result
    except (KeyError, TypeError, ValueError, sqlite3.Error, store.RecipeError, models.ProviderUnavailable, models.ProviderLimit, PHIRouteRefused) as exc:
        trace.update(outcome='handoff',reason=str(exc)[:240])
        return None
    finally:
        ask_context.remember('capability_dispatch',trace,cohort=people)
