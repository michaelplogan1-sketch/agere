"""Bounded warehouse computations that can be handed to the answer writer as complete SQL tables."""
import re
from . import store

def diagnosis_predicate(question,params):
    codes=list(dict.fromkeys(re.findall(r'\b[A-Z][0-9]{2}(?:\.[A-Z0-9]+)?\b',question)))
    if not codes or len(codes)>8 or not re.search(r'\bprincipal\b',question,re.I):
        return None
    for i,code in enumerate(codes):
        params['code'+str(i)]=code+'%'
    return '('+' OR '.join('principal_icd10 LIKE :code'+str(i) for i in range(len(codes)))+')'


def return_window_counts(question, db):
    """Return a disclosed base cohort, never assume extra qualifiers have been applied."""
    from . import warehouse_prompt
    if not warehouse_prompt.inpatient_return_count(question):
        return []
    q = question.casefold()
    if re.search(r'\bed.only\b|\binpatient absent\b|\bdifferent (?:hospital|facility|organization)\b',q):
        return []
    years = re.findall(r'\b(?:19|20)\d{2}\b', q)
    # A whole-year projection cannot answer a fiscal period, month or as-of question.
    from .bound_evidence import calendar_months
    if len(years) != 1 or calendar_months(q) or re.search(r'\b(?:fiscal|quarter|ytd|as of|since)\b|\d{4}-\d{2}', q, re.I):
        return []
    from .scoped_analytics import clinical_codes
    params = {}
    diagnosis = clinical_codes(question, params)
    if not diagnosis or re.search(r'\b(?:exact|exclude\w*|except|secondary|only alive|surviving|planned|unplanned|elective|all-cause mortality)\b', q):
        return []
    codes = [value[:-1] for value in params.values()]
    # Count any later inpatient group in each interval, even when a different return
    # occurred earlier. A first-return-only view cannot answer arbitrary ranges.
    intervals = [(int(a), int(b)) for a,b in re.findall(r'\bdays?\s+(\d{1,3})\s*(?:[-–—]|through|to)\s*(\d{1,3})\b', q)]
    intervals.extend((1,int(n)) for n in re.findall(r'\bwithin\s+(\d{1,3})\s+days?\b', q))
    intervals = list(dict.fromkeys(intervals))
    if not intervals or len(intervals) > 8 or not all(1 <= a <= b for a,b in intervals):
        return []
    year = int(years[0])
    params.update(period_start=f'{year}-01-01', period_end=f'{year+1}-01-01')
    fields = ['count(*) AS eligible_index_discharges']
    for a,b in intervals:
        first,last = f'first_{a}_{b}', f'last_{a}_{b}'
        params[first],params[last] = f'+{a} days',f'+{b} days'
        fields.append(f"""count(CASE WHEN EXISTS (
            SELECT 1 FROM visit_group n WHERE n.patient_id=i.patient_id AND n.has_inpatient=1
            AND n.start_date BETWEEN date(i.end_date,:{first}) AND date(i.end_date,:{last})
        ) THEN 1 END) AS returns_days_{a}_to_{b}""")
    query = ('SELECT '+', '.join(fields)+' FROM visit_group i WHERE i.has_inpatient=1 AND i.discharge_known=1 '
             'AND i.end_date>=:period_start AND i.end_date<:period_end AND '+diagnosis)
    try:
        columns,rows = store.run(query,params,db)
    except store.RecipeError:
        return []
    source = (f'Known inpatient discharges in calendar {year}, all facilities and dispositions, principal code '
              f'prefixes {", ".join(c.upper() for c in codes)}. Each index discharge counts once per inclusive '
              'return window. Any later inpatient admission can qualify, including one in the following year. '
              'No further patient, site, payer, admission-type or outcome restriction has been applied.')
    total,*counts = rows[0]
    windows = ', '.join(f'{count} in days {a}–{b}' for (a,b),count in zip(intervals,counts))
    report = (f'Of {total} known inpatient discharges in {year} with a principal diagnosis matching '
              f'{"/".join(c.upper() for c in codes)}, the number with an observed inpatient return was '
              f'{windows}. Each discharge can count in every window it meets.')
    return [{'source':source,'columns':columns,'rows':rows,'sql':query,'params':params,
             'interval_counts':True,'bound':True,'scope_check_required':True,
             'aggregate_description':report,'structured_fields':('principal diagnosis','index discharge','inpatient return windows')}]

def prepare(question,tables,db):
    years=set(re.findall(r'\b(?:19|20)\d{2}\b',question))
    if len(years)!=1:
        return []
    year=years.pop()
    params={'begin':year+'-01-01','end':str(int(year)+1)+'-01-01'}
    if set(tables) == {'inpatient_transition','visit_group'}:
        observed = return_window_counts(question, db)
        if observed:
            return observed
    if {'member_month','wellness_visit'} <= set(tables):
        payers = set(re.findall(r'\bWH-PAYER-[A-Z0-9]+\b',question,re.I))
        if len(payers)!=1 or not re.search(r'\b(?:annual wellness|AWV)\b',question,re.I):
            return []
        params['payer']=payers.pop().upper()
        sql="""WITH months AS (SELECT DISTINCT patient_id,month FROM member_month WHERE payer_id=:payer
                   AND month>=substr(:begin,1,7) AND month<substr(:end,1,7)),
               members AS (SELECT DISTINCT patient_id FROM months),
               events AS (SELECT DISTINCT w.patient_id FROM wellness_visit w JOIN months m
                   ON w.patient_id=m.patient_id AND substr(w.event_date,1,7)=m.month
                   WHERE w.awv=1 AND w.status='completed')
               SELECT count(*) AS attributed_people,count(e.patient_id) AS people_with_completed_awv,
                   round(100.0*count(e.patient_id)/nullif(count(*),0),1) AS percent
               FROM members m LEFT JOIN events e USING(patient_id)"""
        source='Distinct attributed people and completed annual wellness visits in matching payer member-months'
    elif 'visit_group' in tables and re.search(r'with and without an? (?:ed|emergency department) component',question,re.I):
        diagnosis=diagnosis_predicate(question,params)
        if not diagnosis: return []
        sql="""WITH bins(has_ed) AS (VALUES (0),(1)), idx AS (
            SELECT patient_id,visit_group_id,has_ed FROM visit_group
            WHERE has_inpatient=1 AND discharge_known=1 AND end_date>=:begin AND end_date<:end AND """+diagnosis+""")
            SELECT b.has_ed AS has_ed_component,count(i.visit_group_id) AS discharge_count,
                   count(DISTINCT i.patient_id) AS distinct_patient_count
            FROM bins b LEFT JOIN idx i ON i.has_ed=b.has_ed GROUP BY b.has_ed ORDER BY b.has_ed"""
        source='All known principal-diagnosis inpatient discharges, counted within each requested ED-component group'
    elif 'therapy_barrier' in tables:
        sql="""WITH pillars AS (SELECT DISTINCT gdmt_pillar FROM therapy_barrier WHERE gdmt_pillar IS NOT NULL),
          evidence AS (SELECT patient_id,gdmt_pillar,barrier_type FROM therapy_barrier
             WHERE event_date>=:begin AND event_date<:end AND assertion='affirmed' AND experiencer='patient'
             AND coalesce(negated,0)=0 AND coalesce(historical,0)=0 AND coalesce(hypothetical,0)=0)
          SELECT p.gdmt_pillar,count(DISTINCT e.patient_id) AS people_with_current_personal_barrier,
             count(DISTINCT CASE WHEN e.barrier_type='cost_access' THEN e.patient_id END) AS people_with_cost_or_access_barrier
          FROM pillars p LEFT JOIN evidence e ON p.gdmt_pillar=e.gdmt_pillar GROUP BY p.gdmt_pillar ORDER BY p.gdmt_pillar"""
        source='Affirmed current personal therapy barriers by pillar and first evidence year '+year
    elif 'inpatient_transition' in tables and re.search(r'\bejection fraction\b',question,re.I):
        delay=re.search(r'(?:preceding|prior|previous|last)\s+(\d{1,3})\s+days?',question,re.I)
        threshold=re.search(r'(\d{1,3}(?:\.\d+)?)\s*%\s*(?:or lower|or less|or below)',question,re.I)
        filter_sql=diagnosis_predicate(question,params)
        if not delay or not threshold or not filter_sql:
            return []
        if float(threshold[1])>100:
            return []
        params.update(window='-'+delay[1]+' days',cutoff=float(threshold[1]))
        sql="""WITH index_events AS (SELECT patient_id,discharge_date FROM inpatient_transition
                 WHERE discharge_date>=:begin AND discharge_date<:end AND ("""+filter_sql+""")),
             findings AS (SELECT i.*,EXISTS(SELECT 1 FROM note_fact f WHERE f.patient_id=i.patient_id
                  AND f.fact_type='ejection_fraction' AND f.negated=0 AND f.temporality='current'
                  AND typeof(f.value) IN ('real','integer') AND f.value<=:cutoff
                  AND f.event_date BETWEEN date(i.discharge_date,:window) AND i.discharge_date) AS present
                  FROM index_events i)
             SELECT count(*) AS eligible_index_discharges,count(CASE WHEN present THEN 1 END) AS with_qualifying_ef,
                    count(CASE WHEN NOT present THEN 1 END) AS without_qualifying_ef FROM findings"""
        source='Principal-diagnosis inpatient visit groups and qualifying dated EF findings through the discharge day'
    elif {'inpatient_transition','appointment'} <= set(tables) and re.search(r'\bkept appointments?\b',question,re.I):
        window=re.search(r'\bdays?\s+(\d{1,3})\s*(?:[-–—]|through|to)\s*(\d{1,3})\s+after discharge\b',question,re.I)
        filter_sql=diagnosis_predicate(question,params)
        if not filter_sql or not window or int(window[1])>int(window[2]):
            return []
        params.update(first='+'+window[1]+' days',last='+'+window[2]+' days')
        # Each qualified discharge remains in the denominator. An appointment
        # determines membership in the numerator only. Several visits still count once.
        sql="""WITH index_events AS (SELECT patient_id,discharge_date FROM inpatient_transition
                 WHERE discharge_date>=:begin AND discharge_date<:end AND """+filter_sql+"""),
             observed AS (SELECT EXISTS(SELECT 1 FROM appointment a
                 WHERE a.patient_id=i.patient_id AND a.outcome='kept' AND a.scheduled_date
                 BETWEEN date(i.discharge_date,:first) AND date(i.discharge_date,:last)) AS kept
                 FROM index_events i)
             SELECT count(*) AS eligible_index_discharges,count(CASE WHEN kept THEN 1 END) AS with_kept_appointment,
                    count(CASE WHEN NOT kept THEN 1 END) AS without_kept_appointment FROM observed"""
        source='All qualifying principal-diagnosis index discharges, including every disposition; kept follow-up by the requested day window'
    else:
        return []
    try:
        cols,rows=store.run(sql,params,db)
    except store.RecipeError:
        return []
    if not rows or len(rows)>16:
        return []
    return [{'source':source,'sql':sql,'params':params,'columns':cols,'rows':rows}]


def missing_review_register(question, db):
    """An exact committee count needs a linked, enumerated adjudication source."""
    q = question.lower()
    if not (re.search(r'avoidab|preventab', q) and re.search(r'adjudicat|committee.{0,30}(?:judg|determin|classif)', q)
            and re.search(r'return|readmi', q)):
        return None
    # Mixed questions can require counts we can compute even when adjudication is unavailable.
    if len(re.findall(r'\bhow many\b|\bwhat (?:number|percentage|share|proportion)\b', q)) != 1:
        return None
    if re.search(r'\b(?:also (?:give|count|report)|compare|by hospital|breakdown|quote|notes? (?:say|mention)|and how|as well as)\b', q):
        return None
    if not re.search(r'(?:can|could|does|do) (?:the|these|our) (?:data|records|warehouse)|what record|what evidence', q):
        return None
    catalog = db.execute("SELECT name,sql FROM sqlite_master WHERE type IN ('table','view')").fetchall()
    names = ' '.join(str(value or '') for row in catalog for value in row).lower()
    if not all(re.search(r'\b'+name+r'\b', names) for name in ('visit_group','record','clinical_note')):
        return None
    marker = r'avoidab|preventab|quality[_ ](?:committee|review)|committee[_ ](?:review|decision)|readmi(?:t|ssion)[_ ](?:audit|review|adjudication)|peer[_ ]review|case[_ ]review|morbidity[_ ]and[_ ]mortality'
    if re.search(marker,names):
        return None
    streams = db.execute('SELECT DISTINCT stream FROM record').fetchall()
    if not streams or any(re.search(marker,str(row[0]),re.I) for row in streams):
        return None
    return ('The connected source catalog provides inpatient returns but identifies no episode-linked quality-committee '
            'adjudication register. An exact count requires a completed review linked to each return, its avoidability '
            'decision and the review criteria. A return or an individual narrative alone cannot establish that count.')


def missing_outputs(question, columns, rows, text):
    """Check explicit requests against visible outputs. Intermediate SQL is never evidence of display."""
    q = question.lower()
    labels = ' '.join(columns).lower().replace('_',' ')
    if re.search(r'\b(?:discharge and scheduled|scheduled and discharge) dates\b',q):
        dates = re.findall(r'\b\d{4}-\d{2}-\d{2}\b',text)
        has_dates = all(re.search(p,labels) for p in (r'discharg',r'schedul|appointment date'))
        if not has_dates and (len(dates)<2 or not re.search(r'discharg',text,re.I)):
            return 'Show both the discharge date and the scheduled appointment date, using the previously selected index.'
    if re.search(r'with and without an? (?:ed|emergency department) component',q):
        idx = next((i for i,c in enumerate(columns) if re.search(r'\bed\b|emergency|route|group|component',c.lower().replace('_',' '))),None)
        vals={str(r[idx]).lower().strip() for r in rows} if idx is not None else set()
        absent=any(v in ('0','false','no') or re.search(r'without|no ed|non.ed',v) for v in vals)
        present=any(v in ('1','true','yes','ed') or re.search(r'\bwith (?:an? )?ed',v) for v in vals)
        if not (absent and present) and not (re.search(r'without|no ed|non.ed|lacked',text,re.I) and re.search(r'\bwith\b|\bincluded\b',text,re.I)):
            return 'Report both requested ED-component groups, including an explicit zero when a verified group is empty.'
    return None

