"""Hand an original note question and an admission-anchored lab comparison to their respective readers."""
import calendar
from datetime import date, timedelta
import re
import time

from ..clinical import ask_context
from . import bound_evidence, encounter_note_review, scoped_analytics, source_measurements, store


def window(text, year):
    # Expand a stated year across shorthand day ranges before using the shared interval parser.
    month=r'(?:'+bound_evidence.MONTH+r')\.?'
    iso=r'\d{4}-\d{2}-\d{2}'
    day=r'(?:'+iso+'|'+month+r'\s+\d{1,2}(?:,?\s+\d{4})?)'
    pattern=r'\b('+day+r')\s*(?:[–—-]|\bthrough\b|\bto\b)\s*('+day+r'|\d{1,2}(?:,?\s+\d{4})?)\b'
    matches=list(re.finditer(pattern,text,re.I))
    if len(matches)!=1:return None
    start,end=matches[0].groups()
    if not re.search(r'\b\d{4}\b',start+' '+end):end+=', '+year
    return source_measurements._single_interval(start+' through '+end)


def lookback_start(admit, amount, unit):
    if not 1<=amount<=3650:return None
    if unit in ('day','week'):
        return admit-timedelta(days=amount*(7 if unit=='week' else 1))
    months=amount*(12 if unit=='year' else 1)
    y,m=divmod(admit.year*12+admit.month-1-months,12)
    if y<1:return None
    return date(y,m+1,min(admit.day,calendar.monthrange(y,m+1)[1]))


def plan(question, patient):
    if not patient:return None
    clauses=re.split(r'(?<=[.!?])\s+(?=[A-Z])',question)
    comparison=next((i for i,clause in enumerate(clauses) if re.match(
        r'(?:for (?:this|the same) patient,\s*)?compare\b',clause,re.I)),None)
    if comparison is None or comparison<2:return None
    prefix,criterion,tail=clauses[0],' '.join(clauses[1:comparison]),' '.join(clauses[comparison:])
    if not all(re.search(p,criterion,re.I) for p in (
            r'\b(?:admission note|admitting (?:clinician|physician|team)|on admission|H&P|history and physical)',
            r'\b(?:discharge summar|at discharge|on discharge)')):
        return None
    years=set(re.findall(r'\b(?:19|20)\d{2}\b',prefix))
    if not years:return None
    # Only shorthand ranges may borrow a year. Fully specified endpoints can span years.
    year=next(iter(years)) if len(years)==1 else ''
    dates=window(prefix,year)
    if not dates or not re.search(r'hospitali[sz]ation|admission|hospital stay',prefix,re.I):return None
    if '?' in prefix or re.search(r'\b(?:compare|calculate|show|list|find|explain|count)\b',prefix,re.I):return None
    concepts=scoped_analytics.analytes(tail)
    duration=re.search(r'\b(?:the |a |an |one |(\d+) )?(year|month|week|day)s?\s+(?:before|prior to|preceding)\s+(?:the )?admission\b',tail,re.I)
    if len(concepts)!=1 or not duration or not re.search(r'\b(?:last|latest|most recent)\s+(?:current\s+)?final\b',tail,re.I):return None
    if not re.search(r'\b(?:every|all)\s+(?:current\s+)?final\b',tail,re.I):return None
    tail_dates=window(tail,year)
    if tail_dates:
        if tail_dates!=dates:return None
    elif (not re.search(r'\b(?:on|during) (?:the |this )?(?:hospitalization dates|hospital stay|stay)\b',tail,re.I)
          or bound_evidence.dates_in(tail)[0]):
        return None
    # An unfamiliar analyte, qualifier, or third task cannot disappear into this projection.
    from ..clinical.local_compiler import MEASUREMENT_ALIAS_ORDER
    remaining=tail.casefold()
    for concept,aliases in MEASUREMENT_ALIAS_ORDER:
        if concept==concepts[0]:
            for name in aliases:remaining=re.sub(r'(?<!\w)'+re.escape(name)+r'(?!\w)',' ',remaining)
    remaining=re.sub(r'\b(?:'+bound_evidence.MONTH+r')\b',' ',remaining,flags=re.I)
    lexicon=set("""compare the last latest most recent final current collected in a an one year years month months week weeks
        day days before prior to preceding admission with every all through during stay in hospitalization on
        give show list dates values units and change from result results first between available labs lab
        do does whether stayed stable after what is was were remained how much did it by each please
        specimen specimens date value unit difference signed can we tell or stability of hospital they
        for same patient those this pre inclusive have discharge""".split())
    if set(re.findall(r'[a-z]+',remaining))-lexicon:return None
    # Qualify requests about the inpatient medication plan and clinical response.
    # Do not answer an added dose, schedule-change or causal question from a related passage.
    note_words=set(re.findall(r'[a-z]+',criterion.casefold()))
    supported=set("""what which did does the a an patient admission note notes h p history and physical discharge summary say
       happened to weight symptoms status clinical response at by how their change changed improve improved treatment
       diuretic medication medicine drug route frequency specify specified was were is plan regimen dose dosage
       therapy prescribed given describe document say report course for weight breathing edema dyspnea swelling
       according on during stay hospital and in of admitting clinician physician team home heart failure
       medications medicines about do s at discharge new chronic long term left follow up followup
       needed review planned to be prescribed started changed adjusted""".split())
    if note_words-supported:return None
    lo=lookback_start(date.fromisoformat(dates[0]),int(duration[1] or 1),duration[2].lower())
    if lo is None:return None
    return dict(patient=patient,concept=concepts[0],start=dates[0],end=dates[1],lookback=lo.isoformat(),criterion=criterion)


def note_rows(db, args, select):
    params={k:args[k] for k in ('patient','start','end')}
    groups=select(db,"""SELECT visit_group_id FROM visit_group WHERE patient_id=:patient AND has_inpatient=1
                AND start_date=:start AND end_date=:end LIMIT 2""",params,None)
    if len(groups)!=1:return None
    params['visit']=groups[0]['visit_group_id']
    sql="""SELECT n.record_id,n.note_type,n.event_date FROM visit_group g JOIN clinical_note n
        ON n.patient_id=g.patient_id AND EXISTS (SELECT 1 FROM json_each(g.members) m
          WHERE m.value IN ('ehr:'||n.encounter_id,'ed:'||n.encounter_id))
        WHERE g.patient_id=:patient AND g.visit_group_id=:visit AND n.event_date BETWEEN :start AND :end
        AND n.note_type IN ('admission_history_and_physical','discharge_summary')
        ORDER BY n.event_date,n.record_id LIMIT 41"""
    rows=select(db,sql,params,None)
    if len(rows)>40 or len({r['note_type'] for r in rows})!=2:return None
    return rows


def covers_fields(kind,criterion,quotes):
    text=' '.join(quotes)
    home_meds=re.search(r'\bhome\b[^?.]{0,45}\b(?:medicin\w*|medication\w*|drugs?)\b',criterion,re.I)
    discharge=re.search(r'\b(?:the discharge summar|at discharge|on discharge)',criterion,re.I)
    if discharge:
        criterion=criterion[:discharge.start()] if kind=='admission_history_and_physical' else criterion[discharge.start():]
    if kind=='admission_history_and_physical':
        from ..clinical.drug_classes import CLASSES
        diuretics='|'.join(CLASSES[k] for k in ('loop_diuretic','thiazide_diuretic','mra') if k in CLASSES)
        tests=[(r'\bdiuretic\b',diuretics), (r'\broute\b',r'\b(?:IV|intravenous|oral|PO|subcutaneous|IM|intramuscular|transdermal|inhaled)\b'),
               (r'\bfrequency\b',r'\b(?:daily|BID|TID|QID|nightly|weekly|once|every|q\d+h)\b'),
               (r'\bdos(?:e|age)\b',r'\d\s*(?:mg|mcg|g|units?|mL)\b')]
        if home_meds:
            tests.append((r'\bhome\b',r'\b(?:home|outpatient)\b[^.?!]{0,60}\b(?:medicin\w*|medication\w*|regimen|drugs?)\b'))
            tests.append((r'\bplan\b',r'\b(?:review|confirm|reconcil\w*|continu\w*|resume|hold|withhold|stop|restart|adjust)\b'))
    else:
        tests=[(r'\b'+word+r'\b',r'\b(?:'+pattern+r')\b') for word,pattern in
               [('weight','weight|weights'),('symptoms','symptoms?|asymptomatic'),('breathing','breathing|dyspnea'),
                ('edema','edema|swelling')]]
        if home_meds:
            tests.extend([
                (r'\b(?:new|chronic|long.term) dose\b',r'\b(?:prescrib\w*|start\w*|increas\w*|decreas\w*|adjust\w*|chang\w*|continu\w*)\b[^.?!]{0,60}\bdos\w*\b|\bdos\w*\b[^.?!]{0,60}\b(?:prescrib\w*|start\w*|increas\w*|decreas\w*|adjust\w*|chang\w*|continu\w*)\b'),
                (r'\bfollow[ -]?up\b',r'\b(?:review\w*|confirm\w*|reconcil\w*|titra\w*|adjust\w*|reassess\w*)\b[^.?!]{0,100}\bfollow[ -]?up\b|\bfollow[ -]?up\b[^.?!]{0,100}\b(?:review\w*|confirm\w*|reconcil\w*|titra\w*|adjust\w*|reassess\w*)\b')])
    return bool(text) and all(not re.search(term,criterion,re.I) or re.search(evidence,text,re.I) for term,evidence in tests)


def execute(question, args, db, steps, select):
    records=note_rows(db,args,select)
    if not records:return None
    if args['end']>str(store.as_of(db)):return None
    labs=source_measurements.stay_comparison(db,args['patient'],args['concept'],args['start'],args['end'],args['lookback'],select)
    if labs is None:return None
    role={r['record_id']:r['note_type'] for r in records}
    criterion=args['criterion']
    initial=encounter_note_review.review(criterion,list(role),db,steps)
    decisions={r['record_id']:dict(r) for r in initial}
    for rid,r in decisions.items():
        r['note_type']=role[rid]
        if r['state']=='no_match' or (r['state']=='matched' and not covers_fields(role[rid],criterion,r['quotes'])):
            r['state']='unresolved'
    final=encounter_note_review.resolve_unread(criterion,decisions,db,{},steps,time.monotonic()+60)
    for rid,row in final.items():
        if row['state']=='matched' and not covers_fields(role[rid],criterion,row['quotes']):
            row['state']='unresolved'
    ask_context.remember('episode_comparison_note_review',dict(initial=initial,final=list(final.values())))
    headings=[];missing=[]
    for r in records:
        rid=r['record_id'];row=final[rid]
        label='Admission H&P' if role[rid]=='admission_history_and_physical' else 'Discharge summary'
        if row['state']=='matched':
            words=' '.join('“'+quote+'”' for quote in dict.fromkeys(row['quotes']))
            headings.append(f"{label}, {r['event_date']}: {words}")
        elif row['state']=='no_match':
            headings.append(f"{label}, {r['event_date']}: the requested details were not established in this note.")
        else:missing.append('Requested details in '+label+' ('+rid+') remain unresolved.')
    headings.append(source_measurements.describe_stay_comparison(labs,args['concept'],args['start'],args['end']))
    cols=['period','event_date','value','value_text','value_censor','unit','result_status','record_id']
    tables=[dict(title='Laboratory results by collection date and eligibility',columns=cols,rows=[[r[c] for c in cols] for r in labs]),
            dict(title='Original notes reviewed',columns=['document','date','record_id','decision','source words'],
                 rows=[[role[rid],v['date'],rid,v['state'],' '.join(v['quotes'])] for rid,v in final.items()])]
    return '\n\n'.join(headings),tables,missing
