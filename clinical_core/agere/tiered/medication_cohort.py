"""Compile a scoped medication review into complete SQL, chart-reading and verification operations."""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date
import json
import re
import time

from ..clinical import ask_context, dose, medication_state
from ..gateway import default_ledger_path
from ..phi_route import PHIRouteRefused
from . import attributed_passages, bulk_note_review, cohort_evidence, indexed_note_review, models, store

PILLARS = tuple(medication_state.PILLARS)
version = 'attributed-gdmt-review/6'
# This complete, fixed extraction rubric does not depend on question wording.
note_decision_scope = 'full-four-pillar-source-attribution'
subjects = {name:re.compile(r'\b(?:'+pattern+r')\b',re.I) for name,pattern in {
    'rasi':r'ACEi?|ACE inhibitor|ARB|ARNI|RASi?|RAASi?|\w+pril|\w+sartan|sacubitril|Entresto',
    'beta_blocker':r'beta[ -]?block(?:er|ade)|BB|bisoprolol|metoprolol|carvedilol|Coreg|Toprol',
    'mra':r'MRA|mineralocorticoid receptor antagonist|spironolactone|eplerenone|aldactone',
    'sglt2i':r'SGLT[ -]?2i?|\w+gliflozin|Farxiga|Jardiance'}.items()}
kinds={'reported_reaction':'Patient describes a prior adverse effect or intolerance of the named medicine. A patient report does not establish a clinician-confirmed contraindication.',
       'intolerance':'Current explicit clinician-documented inability to tolerate a named therapy, with its reason. A prior episode, precaution, low dose or missing fill is insufficient.',
       'dose_decision':'Current named drug or pillar and explicit reason to defer, avoid, start, stop, or limit its dose.',
       'gap_reason':'Current explanation explicitly linked to absence of the named drug or pillar.',
       'reconciliation':'A named medicine with unconfirmed actual use, outside supply, or instructions to reconcile before renewal. This is context, not a clinical cause.',
       'historical':'A specifically linked older decision recalled in this note. Include its earlier date in the source range if present.'}
instruction=('Identify drug- or pillar-specific explanations for an HFrEF medication gap or limited titration, and '
             'separately identify documented supply/use reconciliation and prior decisions. A lab, med list or gap alone is insufficient. '
             'A non-HF drug, nonspecific barrier, or undocumented inference does not qualify. A statement in a prior encounter is historical.')
review_batch = attributed_passages.review_batch


def negative_conflict(text):
    return any(p.search(text) for p in subjects.values()) and bool(re.search(
        r'\b(?:held|hold|because|intoleran\w*|defer\w*|retitrat\w*|unverified|cannot confirm|unable to|stopp\w*|declin\w*)\b',text,re.I))


def valid_cached(text, item):
    from . import medication_cohort
    required={(subject,quote) for named,passage in attributed_passages.passages(medication_cohort,{'text':text})
              for subject,quote in attributed_passages.historical_links(medication_cohort,named,passage)}
    saved={(f.get('subject'),f.get('quote')) for f in (item.get('findings') or []) if f.get('kind')=='historical'}
    return (required<=saved and item.get('decision') in ('no_documented_finding','documented') and isinstance(item.get('findings'),list)
            and all(f.get('subject') in subjects and f.get('kind') in kinds and f.get('quote') and f['quote'] in text
                    for f in item['findings']))


# Bind intent before reading data. The compiler, rather than a blanket model vote about
# likely source availability, decides whether the requested operations are implemented.
OPERATIONS = {
    'population':'Recorded HFrEF condition by an as-of date, network or explicitly named patient IDs.',
    'dispense':'Four pillars, no-grace supply covering the review date, only evidence-based beta blockers.',
    'dose':'Requested lower or upper published 2022 AHA/ACC/HFSA Table 14 daily mg target, using a linked dispense label or unambiguous strength and quantity/days. Report unknown when unsupported.',
    'notes':'Read all in-window original clinical notes, bind quoted dated drug/pillar evidence; distinguish historical, current titration decisions and supply/use reconciliation.',
    'measures':'Latest dated systolic BP, heart rate, potassium or eGFR in a window. These are context only.',
    'scope_date':'Respect record, observation and source availability dates, as-of cutoff, and note and measurement windows.',
    'report':'Every eligible ID and each pillar status, dated quotes, units, unavailable evidence, counts and supported explanations.',
}
SCOPE = """Extract a typed execution plan from the numbered clauses of the question. Code executes the supported
operations. You do not need the records to map a request to an operation. For every clause return its operation keys,
using 'other' for any additional unsupported requirement. Multiple keys may apply. Examples of other requirements
include an additional facility or clinical filter, forecast, claiming an individual maximum tolerated dose from dispensing alone or a care action. Explaining that an individual maximum is unknown is supported by report.
Never mark a request unsupported because source values could be missing: the report operator explicitly handles that.
Use key 'other' if the dosing, cohort, date or evidence definition contradicts the specified operation.
Required JSON shape: {"clauses":{"0":["population"],...},"cutoff":"YYYY-MM-DD","notes_start":"YYYY-MM-DD",
"notes_end":"YYYY-MM-DD","vitals_start":"YYYY-MM-DD","vitals_end":"YYYY-MM-DD","measures":["systolic_bp","heart_rate",
"potassium","egfr"],"patients":null,"target_bound":"lower or upper"}. Return upper when the higher end or maximum published target is requested. No optional measurements requested means measures=[] and unused measurement dates may be null. measures includes only requested codes. patients is null for the network or
a list of named IDs. Resolve omitted years using the stated review date. Use null for an ambiguous required date.
Use the original numbering and return no other keys. Operations: """+json.dumps(OPERATIONS)


def candidate(q):
    return bool(re.search(r'\b(?:GDMT|pillars?)\b',q,re.I) and re.search(r'\b(?:HFrEF|heart[ -]failure|heart_failure_reduced_ef)\b',q,re.I)
                and re.search(r'dispens|\bfills?\b',q,re.I) and re.search(r'dos(?:e|age)|titrat',q,re.I))


def bind_scope(q, clock):
    clauses={str(i):part.strip() for i,part in enumerate(re.split(r'(?<=[.?!])\s+(?=[A-Z])',q.strip()))}
    raw,step=models._claude(models.SLM,SCOPE,json.dumps({'clauses':clauses,'source_as_of':clock}),
                            timeout=75,account_attempt=True,effort='low')
    plan=models._json(raw)
    mapping=plan.get('clauses') if isinstance(plan,dict) else None
    if (not isinstance(mapping,dict) or mapping.keys()!=clauses.keys() or
        any(not isinstance(v,list) or not v or any(k not in OPERATIONS for k in v) for v in mapping.values())):
        ask_context.remember('cohort_operation_handoff',{'clauses':clauses,'bindings':mapping})
        return None,step
    ops={op for keys in mapping.values() for op in keys}
    if not {'population','dispense','dose','notes'}<=ops:
        return None,step
    if not plan.get('measures'):
        plan['vitals_start']=plan['vitals_end']=plan['cutoff']
    if plan.get('target_bound') not in ('lower','upper'):
        return None,step
    dates={k:date.fromisoformat(plan[k]).isoformat() for k in ('cutoff','notes_start','notes_end','vitals_start','vitals_end')}
    if (dates['cutoff']>clock or not dates['notes_start']<=dates['notes_end']<=dates['cutoff'] or
        not dates['vitals_start']<=dates['vitals_end']<=dates['cutoff']):
        return None,step
    people=plan['patients']
    if people is not None and (not isinstance(people,list) or not people or
                               any(not isinstance(i,str) or i not in q for i in people)):
        return None,step
    measures=plan['measures']
    if not isinstance(measures,list) or not set(measures)<= {'systolic_bp','heart_rate','potassium','egfr'}:
        return None,step
    return {**dates,'target_bound':plan['target_bound'],'patients':people,'measures':list(dict.fromkeys(measures)),'clause_operations':mapping},step


MEMBERS="SELECT value FROM json_each(:members)"
COHORT="""SELECT DISTINCT patient_id FROM condition WHERE concept=:condition AND event_date<=:day AND available_date<=:day
    AND (:selection IS NULL OR patient_id IN (SELECT value FROM json_each(:selection))) ORDER BY patient_id"""
FILLS=f"""SELECT * FROM ask_dispense_source WHERE patient_id IN ({MEMBERS}) AND fill_date<=:day
    AND supply_end>=:day AND available_date<=:day ORDER BY patient_id,fill_id,record_id"""
NOTES=f"""SELECT n.patient_id,n.record_id,n.event_date,n.text_chars FROM clinical_note n
    JOIN record r ON r.record_id=n.record_id AND r.patient_id=n.patient_id WHERE n.patient_id IN ({MEMBERS})
    AND n.event_date BETWEEN :lo AND :hi AND n.available_date<=:day AND r.available_date<=:day
    ORDER BY n.patient_id,n.event_date,n.record_id"""
MEASUREMENTS=f"""WITH candidates AS (
    SELECT patient_id, CASE WHEN concept='pulse' THEN 'heart_rate' ELSE concept END AS measure,
           value,value_censor,unit,event_date,available_date,record_id FROM measurement
    WHERE patient_id IN ({MEMBERS}) AND concept IN (SELECT value FROM json_each(:concepts))
      AND typeof(value) IN ('integer','real') AND coalesce(result_current,1)=1 AND excluded_reason IS NULL
      AND event_date BETWEEN :lo AND :hi AND available_date<=:day),
    ranked AS (SELECT *,row_number() OVER(PARTITION BY patient_id,measure ORDER BY event_date DESC,
      available_date DESC,record_id) AS pos FROM candidates)
    SELECT patient_id,measure,value,value_censor,unit,event_date,available_date,record_id FROM ranked WHERE pos=1"""
DEATH=f"""SELECT patient_id,death_date,first_reported_date FROM death WHERE patient_id IN ({MEMBERS})
    AND death_date<=:day AND first_reported_date<=:day"""


def fill_pillar(row):
    name=' '.join(str(row.get(k) or '') for k in ('drug_name','rxnorm_ingredient')).lower()
    if re.search(r'\b(?:bisoprolol|carvedilol|metoprolol succinate)\b',name):
        return 'beta_blocker'
    cls=row['drug_class']
    for key,classes in medication_state.PILLARS.items():
        if key!='beta_blocker' and cls in classes:
            return key
    for key,options in subjects.items():
        if key!='beta_blocker' and options.search(name):
            return key
    return None


def dispense_state(records, bound='lower'):
    target_for = dose.target_max_mg if bound == 'upper' else dose.target_mg
    if not records:
        return {'status':'missing','daily_mg':None,'target_daily_mg':None,'dispenses':[]}
    fills=defaultdict(list)
    for row in records:
        amount,basis=dose.dispense_amount(row['drug_name'],row['label_dose'],row['label_frequency'],
                                         row['quantity'],row['quantity_unit'],row['source_days'] or row['reported_days'])
        fills[row['fill_id']].append({'source':row['record_id'],'date':row['fill_date'],'end':row['supply_end'],
            'drug':row['drug_name'],'daily_mg':amount,'basis':basis,'target':target_for(row['drug_name'])})
    supported=set()
    for reports in fills.values():
        known={(r['daily_mg'],r['target'],dose.drug_key(r['drug'])) for r in reports if r['daily_mg'] is not None}
        if len(known)!=1:
            supported.add((None,None,None))
        supported.update(known)
    amount,target,_=next(iter(supported)) if len(supported)==1 else (None,None,None)
    status='covered_dose_unknown' if amount is None or target is None else ('below' if amount<target else 'at_target')
    return {'status':status,'daily_mg':amount,'target_daily_mg':target,'dispenses':[r for reports in fills.values() for r in reports]}


def answer(question):
    from . import app, medication_cohort
    started=time.monotonic()
    with closing(store.connect()) as db:
        if not db.execute("SELECT 1 FROM sqlite_temp_master WHERE name='ask_dispense_source'").fetchone():
            return None
        clock=store.as_of(db)
        try:
            spec,planner=bind_scope(question,clock)
        except (KeyError,TypeError,ValueError,models.ProviderUnavailable,models.ProviderLimit,PHIRouteRefused):
            return None
        if spec is None:
            return None
        day=spec['cutoff']
        selection=spec['patients']
        cohort_params={'condition':'heart_failure_reduced_ef','day':day,
                       'selection':json.dumps(selection) if selection is not None else None}
        registry=cohort_evidence.materialize(db,COHORT,cohort_params)
        people=[r['patient_id'] for r in registry]
        params={'members':json.dumps(people),'day':day}
        grouped=defaultdict(list)
        for r in cohort_evidence.materialize(db,FILLS,params):
            pillar=fill_pillar(r)
            if pillar:
                grouped[r['patient_id'],pillar].append(r)
        measures=defaultdict(dict)
        concepts=spec['measures']+(['pulse'] if 'heart_rate' in spec['measures'] else [])
        mrows=cohort_evidence.materialize(db,MEASUREMENTS,dict(params,lo=spec['vitals_start'],hi=spec['vitals_end'],concepts=json.dumps(concepts)))
        for r in mrows:
            measures[r['patient_id']][r['measure']]=r
        deaths={}
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='death'").fetchone():
            deaths={r['patient_id']:r['death_date'] for r in cohort_evidence.materialize(db,DEATH,params)}
        notes=cohort_evidence.materialize(db,NOTES,dict(params,lo=spec['notes_start'],hi=spec['notes_end']))
        reviewed,coverage,steps=bulk_note_review.review(question,notes,medication_cohort,db,day,default_ledger_path())
    steps.insert(0,dict(planner,tier='plan',stage='scope',paid_calls=1))
    evidence=defaultdict(list)
    unreviewed=set()
    eligible_notes=Counter(r['patient_id'] for r in notes)
    for note in reviewed:
        pid=note['patient_id']
        if note['decision']=='unreviewed':
            unreviewed.add(pid)
        for item in note.get('findings',[]):
            evidence[pid,item['subject']].append({'kind':item['kind'],'note_date':note['event_date'],
                    'note_id':note['record_id'],'quote':item['quote'],**attributed_passages.attributes(item['kind']),
                    'historical_dates_in_passage':re.findall(r'\b\d{4}-\d{2}-\d{2}\b',item['quote']) if item['kind']=='historical' else []})
    result=[]
    for pid in people:
        for pillar in PILLARS:
            state=dispense_state(grouped[pid,pillar],spec['target_bound'])
            refs=evidence[pid,pillar]
            row={'patient_id':pid,'pillar':pillar,'status':state['status'],'daily_mg':state['daily_mg'],
                 'target_daily_mg':state['target_daily_mg'],'dispenses':state['dispenses'],'documented_evidence':refs,
                 'patient_reported_reaction':any(f['kind']=='reported_reaction' for f in refs),
                 'intolerance':('documented in current note' if any(f['kind']=='intolerance' for f in refs) else
                               'review incomplete' if pid in unreviewed else 'no current clinician-confirmed intolerance established'),
                 'note_review':'incomplete' if pid in unreviewed else
                    ('no available note in window' if not eligible_notes[pid] else 'complete'),
                 'recorded_death':deaths.get(pid)}
            for measure in spec['measures']:
                row[measure]=measures[pid].get(measure)
            result.append(row)
    matrix=cohort_evidence.matrix_coverage(people,PILLARS,result,'patient_id','pillar')
    complete=matrix['complete'] and coverage['coverage']['complete']
    totals=Counter(r['status'] for r in result)
    counts={'patients':len(people),'matrix':matrix,'pillar_counts':dict(totals),'notes':coverage,'scope':spec}
    ask_context.remember('cohort_review_coverage',counts)
    headlines=[f"{len(people)} people with recorded HFrEF as of {day}. Across {len(result)} patient–pillar assessments: "
               f"{totals['missing']} dispensing gaps, {totals['below']} below target, {totals['at_target']} at or above the {spec['target_bound']} target, "
               f"{totals['covered_dose_unknown']} covered with unresolved dose.",
               f"Reviewed {coverage['reviewed']} of {coverage['eligible']} available notes."]
    for r in result:
        if r['status']=='below':
            reason=any(f['kind'] in ('dose_decision','gap_reason','intolerance') for f in r['documented_evidence'])
            headlines.append(f"{r['patient_id']}, {r['dispenses'][0]['drug']}: {r['daily_mg']:g} mg/day versus {r['target_daily_mg']:g} mg/day."
                             + (' See documented decision.' if reason else ' No dose-specific explanation established.'))
    limitations=[f"Dispensing is recorded supply. An individual's maximum tolerated dose cannot be inferred from a dispensing gap or the published target. Dose targets use the {spec['target_bound']} daily bound in 2022 AHA/ACC/HFSA Table 14. "
                 'Vital signs and labs are clinical context. Reconciliation and historical notes are labeled separately from clinician decisions. '
                 'A blank measurement means no qualifying result was available in the requested window.']
    limitations.append('Cohort uses recorded HFrEF conditions. The review includes records received by the stated cutoff. Current enrollment, claims-only diagnoses, later-received claims and dispensing outside the source can change a retrospective VBC roster.')
    if deaths:limitations.append('Recorded deceased before review, retrospective cohort only: '+', '.join(sorted(deaths))+'.')
    if not complete:limitations.append('Incomplete patient–pillar or original-note coverage. Missing keys remain in the receipt.')
    calls=sum(s.get('paid_calls',0) for s in steps)
    usd=sum(s.get('usd') or 0 for s in steps)
    headline=' '.join(headlines)
    receipt={'route':'tiered_core','version':app.VERSION,'final_tier':'cohort_medication_review','steps':steps,
             'recipe':{'sql':COHORT,'params':cohort_params},'review_counts':counts,'note_reviews':reviewed,
             'escalations':[],'new_paid_api_calls':calls,'known_api_estimate_usd':usd}
    return {'question':question,'route':'tiered_core','answer':{'status':'answered' if complete else 'partial',
        'answer_type':'table','headline':headline,'table':result,'patient_ids':people,'facts':{'eligible_patients':len(people),
        'eligible_notes':len(notes),'reviewed_notes':coverage['reviewed']},'limitations':limitations,
        'grounding':['Fill IDs, original note IDs and measurement evidence are provided in each patient–pillar row.'],'sources':[dose.REFERENCE['url']]},
        'workflow':[],'results':[],'planner_receipt':receipt,'new_paid_api_calls':calls,
        'planning_economics':{'known_api_estimate_usd':usd,'new_api_estimate_usd':usd},
        'graph':{'interpretation':question,'coverage':'supported_observation' if complete else 'partial',
                 'unmet_requirements':[] if complete else limitations[-1:],'nodes':[
                 {'id':'cohort_review','operation':'cohort_medication_review','purpose':headline}]},
        'tiered_core':{'final_tier':'cohort_medication_review','seconds':round(time.monotonic()-started,2),'escalations':[]}}
