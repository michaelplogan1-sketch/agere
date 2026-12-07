"""Registered warehouse capability: BP medication decisions in signed notes linked to vitals and labs."""
from contextlib import closing
from datetime import date
import json
import re
import time

from ..clinical import ask_context
from ..gateway import default_ledger_path
from . import bulk_note_review, cohort_evidence, models, store

version = 'bp-visit-plan/2'
labels = {'intensify':'Start, add or increase a medicine to lower BP.',
          'continue':'Explicitly continue BP medication or the hypertension regimen unchanged.',
          'defer':'Explicitly postpone a contemplated BP medication change.',
          'unclear':'The BP decision or its indication is ambiguous, conflicting or outside these actions.',
          'not_documented':'The complete note has no current BP medication decision. Vitals and medication lists alone do not qualify.'}
instruction = ('Classify the current clinician decision about blood-pressure medication in each individual signed note. '
               'Separate each problem and its own plan. Heart-failure or kidney-disease therapy does not establish a BP decision.')
target = re.compile(r'\b(?:htn|hypertension|antihypertensive|blood[- ]pressure|bp)\b',re.I)
verbs = {k:re.compile(r'\b(?:'+v+r')\b',re.I) for k,v in {
    'intensify':r'increas\w*|start\w*|add(?:ed)?|up[- ]?titrat\w*|intensif\w*',
    'continue':r'continu\w*|maintain\w*|unchanged|keep',
    'defer':r'defer\w*|postpon\w*|hold off|wait'}.items()}
stop = re.compile(r'\b(?:stop|discontinue|hold|switch)\s+(?:taking\s+)?(?:lisinopril|losartan|amlodipine|spironolactone|carvedilol|metoprolol|hydrochlorothiazide|antihypertensive|BP med\w*)\b',re.I)
conditional = re.compile(r'\b(?:consider|if|may|might|would|could|do not|did not|no plan to|previously|previous|history of|patient requests)\b',re.I)


def supported_passages(text):
    parts = re.split(r'(?:^|\s)\d{1,2}[.)]\s+|\n',text)
    found = []
    for part in map(str.strip,parts):
        if not (re.match(r'^(?:HTN|hypertension|blood pressure|BP)\s*:',part,re.I) or
                re.match(r'^(?:start|increase|continue|defer|postpone)\b.{0,70}\b(?:antihypertensive|BP medication|blood pressure medication)',part,re.I)):
            continue
        hits = [k for k,rx in verbs.items() if rx.search(part)]
        if 'defer' in hits:
            hits = ['defer']
        if len(hits)==1 and not conditional.search(part):
            found.append((hits[0],part))
    return found


def check(text, label, quote, *, fallback):
    found = supported_passages(text)
    conflicts = stop.search(text)
    if found and len({k for k,_ in found})==1 and not conflicts:
        decision,source = found[0]
        if label==decision or fallback:
            return {'decision':decision,'quote':source,'source_check':'Explicit decision in the blood-pressure plan.'}
        return None
    if found or conflicts:
        if fallback:
            source = found[0][1] if found else conflicts[0]
            return {'decision':'unclear','quote':source,'source_check':'Competing instructions or a medication change with uncertain BP indication.'}
        return None
    if quote and (not isinstance(quote,str) or quote not in text):
        return None
    if label=='not_documented':
        # Escalate free-form BP management wording that the section parser cannot localize.
        if not fallback and re.search(r'\b(?:antihypertensive|BP (?:meds?|therapy)|blood pressure medication)\b',text,re.I):
            return None
        return {'decision':label,'quote':None,'source_check':'Complete signed source reviewed; no supported BP-specific decision located.'}
    if not fallback:
        return None
    if label in verbs and quote and target.search(quote) and verbs[label].search(quote) and not conditional.search(quote):
        # A loose quotation mixing different problems cannot bind a drug decision to its indication.
        if len(quote)<=350 and not re.search(r'\s\d+[.)]\s',quote) and re.search(
                r'\b(?:antihypertensive|(?:blood pressure|bp) (?:medication|meds?|regimen|therapy))\b',quote,re.I):
            return {'decision':label,'quote':quote,'source_check':'Exact source passage links the action and BP medication.'}
    return {'decision':'unclear','quote':quote or None,'source_check':'The chart does not establish the requested action and indication together.'}


def source_only(text):
    """Recover a self-contained explicit plan when a reader omits a key or returns malformed JSON."""
    found = supported_passages(text)
    if len(found)!=1 or stop.search(text):
        return None
    label,quote=found[0]
    return {'decision':label,'quote':quote,'source_check':'Unique affirmative instruction in the signed BP plan.'}


def valid_cached(text, item):
    quote = item.get('quote')
    return (item.get('decision') in labels and (not quote or quote in text) and
            (item['decision'] not in verbs or quote and check(text,item['decision'],quote,fallback=True)['decision']==item['decision']))


def candidate(question):
    return bool(target.search(question) and re.search(r'\bnotes?\b',question,re.I)
                and re.search(r'potassium|creatinine',question,re.I)
                and re.search(r'\b(?:each|every|all|which)\b',question,re.I))


def explicit_scope(question, clock):
    """Accept a fully consumed network request only; other phrasing and filters go to semantic planning."""
    import calendar
    text = re.sub(r'[_‐‑–-]', ' ', question.casefold())
    month_names = {name.casefold():i for i,name in enumerate(calendar.month_name) if name}
    cutoff = re.findall(r'\b(?:through|as of) (?:([a-z]+) (\d{1,2}),? (\d{4})|(\d{4}) (\d{2}) (\d{2}))\b',text)
    windows = re.findall(r'\b(?:preceding|prior|past|last) (\d+) (?:calendar )?days?\b',text)
    if len(cutoff)!=1 or len(windows)!=1:
        return None
    name,day,year,y,m,d=cutoff[0]
    try:
        cutoff_day=date(int(year),month_names[name],int(day)) if name else date(int(y),int(m),int(d))
    except (KeyError,ValueError):
        return None
    days=int(windows[0])
    if not 1<=days<=3660 or cutoff_day.isoformat()>clock:
        return None
    # Bind all supported eligibility conditions explicitly. An unconsumed term such as a
    # facility, age, threshold, exclusion, drug name or second deliverable needs planning.
    required = (r'(entire|whole) (?:synthetic )?network|network wide',r'signed office follow ?up notes?',
                r'(?:same day systolic (?:blood pressure|bp)|systolic (?:blood pressure|bp) on the (?:visit|same) day)',
                r'(?:at least one|either).*?(?:potassium or creatinine|creatinine or potassium)',
                r'final',r'corrected',r'amended',r'available by (?:the )?visit day',r'includ(?:ing|es) (?:the )?visit day',
                r'intensif|increase',r'continu',r'defer',r'unclear',r'not documented')
    if not all(re.search(pattern,text,re.S) for pattern in required):
        return None
    if re.search(r'\bnot\b(?! documented)|\b(?:without|except|exclude|only|under|over|older|younger)\b|[<>=%]',text):
        return None
    allowed = set(("a an all each every the this that it and or to for in of on with from as at least one either "
        "entire whole across network wide synthetic through through as signed office follow up followup notes note "
        "document documents documented documentation decide decision decisions read review reviewed eligible count counts once "
        "blood pressure bp medication medications medicine treatment intensify increase increasing continue unchanged defer "
        "change changes unclear not when appropriate classify give return show report link finding findings its supporting "
        "words evidence text source numeric same day systolic visit potassium creatinine final corrected amended "
        "prior last past preceding including includes calendar days dates date units values value available by "
        "latest qualifying lab labs measured use using how many which what were was has include included is are by").split())
    remaining = set(re.findall(r'[a-z]+',text)) - allowed - set(month_names)
    # Extra numeric conditions cannot hide among otherwise recognized words.
    expected_digits = [str(int(windows[0])), *(x for x in cutoff[0][1:] if x)]
    if remaining or sorted(re.findall(r'\d+',text))!=sorted(expected_digits):
        return None
    return {'cutoff':cutoff_day.isoformat(),'days':days}


PLAN = ('Decide whether this warehouse operation completely covers the original question. It reviews all signed '
    'office followup notes in the entire authorized network through a cutoff, one per note; a numeric same-day systolic BP '
    'and at least one current final/corrected/amended potassium or creatinine must be available by the visit day, '
    'within N calendar days ending that day. It counts and links evidence for BP medication intensification, continuation, '
    'deferral, unclear and no documented decision. Both latest eligible lab values, source dates and units are supplied. '
    'Return {"supported":true,"cutoff":"YYYY-MM-DD","days":N} only if every requested population, dates, source, '
    'measurements, interpretation and deliverable fit. Use the snapshot date for an open cutoff. For a different disease, '
    'different window convention, narrower population or additional requirements return {"supported":false}.')

SQL = """WITH notes AS (
    SELECT record_id,patient_id,event_date AS visit_date,text_chars
    FROM clinical_note WHERE note_type='office_followup' AND lower(note_status)='signed'
    AND signed_date<=:cutoff AND available_date<=:cutoff AND event_date<=:cutoff
), bp AS (
    SELECT n.record_id,m.value,m.unit,m.event_date,m.current_final,m.review_state,
      row_number() OVER(PARTITION BY n.record_id ORDER BY m.current_final DESC,m.available_date DESC,m.record_id) AS pos
    FROM notes n JOIN ask_measurement_result m ON m.patient_id=n.patient_id AND m.concept='systolic_bp'
    AND m.event_date=n.visit_date AND m.available_date<=n.visit_date AND typeof(m.value) IN ('real','integer')
), labs AS (
    SELECT n.record_id,m.concept,m.value,m.unit,m.event_date,m.available_date,
      row_number() OVER(PARTITION BY n.record_id,m.concept ORDER BY m.event_date DESC,m.available_date DESC,m.record_id) AS pos
    FROM notes n JOIN ask_measurement_result m ON m.patient_id=n.patient_id AND m.concept IN ('potassium','creatinine')
    AND m.event_date BETWEEN date(n.visit_date,:lookback) AND n.visit_date AND m.available_date<=n.visit_date
    AND m.current_final=1 AND typeof(m.value) IN ('real','integer')
) SELECT n.*,b.value AS same_day_systolic_bp,b.unit AS bp_unit,b.event_date AS bp_date,
    b.current_final AS bp_current_final,b.review_state AS bp_review_state,
    k.value AS potassium,k.unit AS potassium_unit,k.event_date AS potassium_date,k.available_date AS potassium_available,
    c.value AS creatinine,c.unit AS creatinine_unit,c.event_date AS creatinine_date,c.available_date AS creatinine_available
    FROM notes n JOIN bp b ON n.record_id=b.record_id AND b.pos=1
    LEFT JOIN labs k ON k.record_id=n.record_id AND k.concept='potassium' AND k.pos=1
    LEFT JOIN labs c ON c.record_id=n.record_id AND c.concept='creatinine' AND c.pos=1
    WHERE k.value IS NOT NULL OR c.value IS NOT NULL ORDER BY n.visit_date,n.record_id"""


def answer(question):
    from . import app, bp_note_worklist
    started=time.monotonic()
    with closing(store.connect()) as db:
        if not all(db.execute('SELECT 1 FROM pragma_table_info(?) LIMIT 1',(name,)).fetchone()
                   for name in ('clinical_note','ask_measurement_result')):
            return None
        clock=store.as_of(db)
        plan = explicit_scope(question,clock)
        plan_step = None
        if plan is None:
            try:
                raw,plan_step=models._claude(models.SLM,PLAN,json.dumps({'question':question,'snapshot':clock}),
                                            timeout=60,account_attempt=True,effort='low')
                plan=models._json(raw)
                if not isinstance(plan,dict) or plan.get('supported') is not True:
                    ask_context.remember('bulk_scope_handoff',{'reason':'The semantic planner could not bind every requirement.'})
                    return None
            except (TypeError,ValueError,models.ProviderLimit,models.ProviderUnavailable) as exc:
                ask_context.remember('bulk_scope_handoff',{'reason':type(exc).__name__})
                return None
        try:
            day=date.fromisoformat(plan['cutoff'])
            days=plan['days']
            if day.isoformat()>clock or type(days) is not int or not 1<=days<=3660:
                return None
        except (TypeError,KeyError,ValueError):
            return None
        params={'cutoff':day.isoformat(),'lookback':f'-{days-1} days'}
        rows=cohort_evidence.materialize(db, SQL, params)
        joined,counts,steps=bulk_note_review.review(question,rows,bp_note_worklist,db,clock,default_ledger_path())
    if plan_step:
        steps.insert(0,dict(plan_step,tier='plan',paid_calls=1))
    for row in joined:
        labs=[k for k in ('potassium','creatinine') if row[k] is not None]
        newest=max(row[k+'_date'] for k in labs)
        row['latest_qualifying_labs']=', '.join(k for k in labs if row[k+'_date']==newest)
    elapsed=time.monotonic()-started
    people=len({r['patient_id'] for r in joined})
    complete=counts['eligible']==counts['reviewed']
    totals=counts['decision_counts']
    headline=(f"Reviewed {counts['reviewed']} of {len(rows)} eligible signed office follow-up notes across {people} people. "
              f"BP medication decisions: {totals.get('intensify',0)} intensify, {totals.get('continue',0)} continue unchanged, "
              f"{totals.get('defer',0)} defer, {totals.get('unclear',0)} unclear and {totals.get('not_documented',0)} not documented.")
    limitations=['Recorded BP review status is shown on each row. A documented plan does not establish dispensing or adherence.']
    if not complete:limitations.append('Some eligible notes lack a complete source or validated reader output. They are marked unreviewed.')
    calls=sum(s.get('paid_calls',0) for s in steps)
    usd=sum(s.get('usd') or 0 for s in steps)
    receipt={'route':'tiered_core','version':app.VERSION,'final_tier':'bulk_note_review','steps':steps,
             'recipe':{'sql':SQL,'params':params},'review_counts':counts,'people':people,'escalations':[],
             'new_paid_api_calls':calls,'known_api_estimate_usd':usd}
    ask_context.remember('bulk_note_worklist',{'criteria':params,**counts,'people':people})
    return {'question':question,'route':'tiered_core','answer':{'status':'answered' if complete else 'partial',
            'answer_type':'table','headline':headline,'table':joined,'facts':counts,'limitations':limitations,
            'grounding':['Source note ID, dated BP and final kidney labs appear on each row.'],'sources':[]},
            'workflow':[],'results':[],'planner_receipt':receipt,'new_paid_api_calls':calls,
            'planning_economics':{'known_api_estimate_usd':usd,'new_api_estimate_usd':usd},
            'graph':{'interpretation':question,'coverage':'supported_observation' if complete else 'partial',
                     'unmet_requirements':[] if complete else limitations[-1:],'nodes':[{'id':'bulk_review','operation':'bulk_note_review','purpose':headline}]},
            'tiered_core':{'final_tier':'bulk_note_review','seconds':round(elapsed,2),'escalations':[]}}
