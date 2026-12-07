"""A row-preserving measurement contract for the authorized SQLite connection."""
import re
from datetime import date

from . import bound_evidence


def install(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='ask_measurement_result' UNION ALL SELECT 1 FROM sqlite_temp_master WHERE name='ask_measurement_result'").fetchone():
        return
    columns = {col[1] for col in db.execute('PRAGMA table_info(measurement)')}
    if not {'record_id', 'patient_id', 'event_date', 'concept', 'result_current',
            'result_status', 'excluded_reason', 'unit', 'unit_canonical'} <= columns:
        return
    previous_reason = "nullif(trim(m.supersede_reason),'')" if 'supersede_reason' in columns else 'NULL'
    db.execute("""CREATE TEMP VIEW ask_measurement_result AS
        SELECT m.*, CASE WHEN """ + bound_evidence.FINAL + """ THEN 1 ELSE 0 END AS current_final,
            CASE WHEN """ + bound_evidence.FINAL + """ THEN 'current_final'
                 WHEN excluded_reason IS NOT NULL OR result_current=0 OR
                      (result_status IS NOT NULL AND lower(result_status) NOT IN ('final','amended','corrected'))
                 THEN 'set_aside' ELSE 'unverified' END AS review_state,
            CASE WHEN excluded_reason IS NOT NULL THEN excluded_reason
                 WHEN result_current IS NULL THEN 'current status unknown'
                 WHEN result_current<>1 THEN coalesce(""" + previous_reason + """,'not current')
                 WHEN result_status IS NULL THEN 'final status unknown'
                 WHEN lower(result_status) NOT IN ('final','amended','corrected') THEN result_status
            END AS set_aside_reason
        FROM measurement m""")


def unit_counts(question, db, period, concepts):
    """Return the entire final/set-aside distribution. The scope reviewer owns phrasing and restrictions."""
    import re
    from . import scoped_analytics
    text = question.casefold()
    if (not period or not concepts or not re.search(r'\bunits?\b', text)
            or not re.search(r'\b(?:number|counts?|how many)\b', text)
            or not re.search(r'\bfinal(?:ized|ised)?\b', text)
            or not db.execute("SELECT 1 FROM sqlite_temp_master WHERE name='ask_measurement_result'").fetchone()):
        return []
    params = {'start':period[0], 'end':period[1]}
    params.update({f'concept{i}':value for i,value in enumerate(concepts)})
    marks = ','.join(':'+k for k in params if k.startswith('concept'))
    sql = """WITH scoped AS (
        SELECT * FROM ask_measurement_result WHERE event_date BETWEEN :start AND :end
        AND concept IN (""" + marks + """)
    ) SELECT concept,current_final,review_state,unit AS recorded_unit,unit_canonical AS standardized_unit,
        CASE WHEN current_final=0 THEN result_current END AS set_aside_current_flag,
        CASE WHEN current_final=0 THEN result_status END AS set_aside_result_status,
        CASE WHEN current_final=0 THEN excluded_reason END AS recorded_exclusion_reason,
        set_aside_reason,
        count(*) AS results,count(DISTINCT patient_id) AS distinct_people,
        sum(CASE WHEN unit IS NULL OR trim(unit)='' THEN 1 ELSE 0 END) AS missing_recorded_units
        FROM scoped GROUP BY 1,2,3,4,5,6,7,8,9 ORDER BY 1,2 DESC,3,4,5,6,7,8,9"""
    scope = ('All received '+', '.join(concepts)+' measurements with event date from '+period[0]+' through '+period[1]
             +', across all people and sources. Each result is counted once. People can occur in more than one group. '
             'Current final includes corrected and amended results and requires a known current flag and no exclusion. '
             'Unreturned combinations have zero results. Rows without a status or an exclusion are unverified, separate from records affirmatively set aside.')
    return scoped_analytics.projection(db,scope,sql,params)


def _single_interval(question):
    """Accept one explicit inclusive day range. A second range needs its own scope."""
    month = bound_evidence.MONTH
    day = r'(?:\d{4}-\d\d-\d\d|(?:' + month + r')\.?\s+\d{1,2}(?:,?\s+\d{4})?|\d{1,2}(?:,?\s+\d{4})?)'
    matches = list(re.finditer(r'\b(' + day + r')\s+(?:through|to)\s+(' + day + r')\b', question, re.I))
    if len(matches) != 1:
        return None
    parts = [s.casefold().replace(',', '').replace('.', '') for s in matches[0].groups()]
    year = re.findall(r'\b(?:19|20)\d\d\b', ' '.join(parts))
    month_names = [word for word in ' '.join(parts).split() if word in bound_evidence.MONTHS]
    dates = []
    for s in parts:
        try:
            if '-' in s:
                dates.append(date.fromisoformat(s))
                continue
            words = s.split()
            name = words.pop(0) if words[0] in bound_evidence.MONTHS else None
            if not name and len(set(month_names)) != 1:
                return None
            if len(words) == 1 and len(set(year)) != 1:
                return None
            dates.append(date(int(words[1] if len(words) == 2 else year[0]),
                              bound_evidence.MONTHS[name or month_names[0]], int(words[0])))
        except (ValueError, IndexError):
            return None
    return (dates[0].isoformat(), dates[1].isoformat()) if dates[0] <= dates[1] else None


def named_result_status(question, db, person):
    """Supply date, value, and result version independently of the planner's interpretation."""
    from . import scoped_analytics
    if not re.search(r'\bfinal(?:ized|ised|[- ]type)?\b', question, re.I):
        return []
    # Each requested source can have a different interval. Bind the collection clause on its own.
    collection = re.search(r'\b(?:structured |laboratory |lab |measurement )?results?\s+(?:were\s+)?collected\s+([^?!.;]+)',question,re.I)
    period = _single_interval(collection[0]) if collection else _single_interval(question)
    concepts = scoped_analytics.analytes(question)
    all_results = bool(collection and re.search(r'\b(?:current final|final current) structured results?\b',question,re.I))
    if not period or (not concepts and not all_results) or not db.execute(
            "SELECT 1 FROM sqlite_temp_master WHERE name='ask_measurement_result'").fetchone():
        return []
    params = dict(patient=person, start=period[0], end=period[1])
    params.update({f'concept{i}':c for i,c in enumerate(concepts)})
    marks = ','.join(':'+key for key in params if key.startswith('concept'))
    # Historical availability is a distinct clock. Hand it back with each row.
    cutoff = re.search(r'\b(?:as of|(?:records|data|information) (?:available )?(?:through|by))\s+([^.;?!]{1,80})', question, re.I)
    availability = ''
    if cutoff:
        words = cutoff[1]
        if re.match(r'(?:the|that|this) (?:visit|encounter|discharge) date', words, re.I):
            words = question[:cutoff.start()]
        else:
            date_text = re.match(r'(?:(?:' + bound_evidence.MONTH + r')\.?\s+\d{1,2},?\s+\d{4}|\d{4}-\d{2}-\d{2})\b', words, re.I)
            if not date_text:
                return []
            words = date_text[0]
        days, _ = bound_evidence.dates_in(words)
        if len(days) != 1:
            return []
        params['available_by'] = days.pop()
        availability = ' AND available_date <= :available_by'
    requested_fields = '' if all_results else ' AND concept IN (' + marks + ')'
    sql = """SELECT concept,event_date,available_date,value,unit,result_status,current_final,
        review_state,set_aside_reason,record_id FROM ask_measurement_result
        WHERE patient_id=:patient AND event_date BETWEEN :start AND :end""" + requested_fields + availability + """
        ORDER BY concept,event_date,available_date,record_id"""
    scope = (f"Recorded {', '.join(concepts) if not all_results else 'structured measurements'} for {person}, by event date from {period[0]} through {period[1]}. "
             "A current-final flag of 1 identifies a qualifying result, including a current correction. "
             "An unverified row cannot confirm a final value. Availability dates support separate as-of questions.")
    if availability:
        scope += ' Only rows available by ' + params['available_by'] + ' are shown. Version flags reflect the registered snapshot.'
    # Larger scopes stay on the ordinary paginated query path; never label a sample complete.
    from . import store
    columns, rows = store.run('SELECT * FROM (' + sql + ') LIMIT 41', params, db)
    if len(rows) > 40:
        return []
    state = columns.index('review_state')
    counts = {key:sum(row[state] == key for row in rows) for key in ('current_final','set_aside','unverified')}
    scope += (f" Current final results: {counts['current_final']}. Set aside: {counts['set_aside']}. "
              f"Final status unverified: {counts['unverified']}.")
    return [dict(source=scope, sql=sql, params=params, columns=columns, rows=rows,
                 bound=True, input_only=True, verified_source_section=True)]



def encounter_availability(question, scope, db):
    """Prefetch complete collection-window rows. Posting and discharge have different clocks."""
    from . import scoped_analytics, store
    if 'visit_group_id' not in scope['columns'] or not re.search(r'\bcollected\b',question,re.I):
        return None
    if not re.search(r'\bavailab\w*\b',question,re.I):
        return None
    # Bind these dates to the lab clause, independently of dates in the note request.
    match = re.search(r'\bcollected\b([^;.!?]+)',question,re.I)
    if not match:
        return None
    period = re.sub(r'\b(through|to)\s+the\b',r'\1',match[1],flags=re.I)
    _, years = bound_evidence.dates_in(question)
    if len(years)==1 and not re.search(r'\b(?:19|20)\d{2}\b',period):
        period = re.sub(r'\b((?:'+bound_evidence.MONTH+r')\.?\s+\d{1,2})\b',r'\1, '+next(iter(years)),period,flags=re.I)
    interval = _single_interval(period)
    concepts = scoped_analytics.analytes(question[len(scope['criterion']):]) if question.startswith(scope['criterion']) else []
    if not interval or not concepts:
        return None
    if not {'event_date','available_date','review_state','concept','unit','record_id','value','result_status'} <= {r[1] for r in db.execute('pragma table_info(ask_measurement_result)')}:
        return None
    marks = ','.join(':concept'+str(i) for i in range(len(concepts)))
    params = {f'concept{i}':c for i,c in enumerate(concepts)}
    params.update(patient=scope['params']['patient'],visit=scope['params']['visit'],begin=interval[0],finish=interval[1])
    sql = """SELECT m.concept,m.event_date AS collected,m.value,m.unit,m.result_status,m.available_date,
        g.discharge_time,m.review_state,m.set_aside_reason,
        CASE WHEN g.discharge_time IS NULL OR m.available_date IS NULL THEN 'unknown'
             WHEN date(m.available_date)<date(g.discharge_time) THEN 'before discharge'
             WHEN date(m.available_date)>date(g.discharge_time) THEN 'after discharge'
             WHEN length(m.available_date)<=10 OR length(g.discharge_time)<=10 THEN 'same day, time unknown'
             WHEN datetime(m.available_date)<datetime(g.discharge_time) THEN 'before discharge'
             WHEN datetime(m.available_date)=datetime(g.discharge_time) THEN 'at discharge'
             WHEN datetime(m.available_date)>datetime(g.discharge_time) THEN 'after discharge' ELSE 'unknown' END AS posting,
        m.record_id FROM ask_measurement_result m JOIN visit_group g ON g.patient_id=m.patient_id
        WHERE m.patient_id=:patient AND g.visit_group_id=:visit AND m.event_date BETWEEN :begin AND :finish
        AND m.concept IN (""" + marks + """) ORDER BY m.event_date,m.concept,m.record_id LIMIT 101"""
    try:
        cols,rows = store.run(sql,params,db)
    except store.RecipeError:
        return None
    if len(rows)>100:
        return None
    return dict(sql=sql,params=params,columns=cols,rows=rows,operation='encounter_lab_availability',
                source='Chart measurements by collection date, result version and posting relative to discharge')


def covers_availability(request, relation):
    """Only own a request for named collections, posting, statuses and their limits."""
    from ..clinical.local_compiler import MEASUREMENT_ALIAS_ORDER
    # No unknown analyte or new clinical task may disappear just because some labs matched.
    concepts = {v for k,v in relation['params'].items() if k.startswith('concept')}
    rest = request.casefold().replace('’',"'")
    for concept, aliases in MEASUREMENT_ALIAS_ORDER:
        if concept in concepts:
            for alias in aliases:
                rest = re.sub(r'(?<!\w)'+re.escape(alias.casefold())+r's?(?!\w)',' ',rest)
    rest = re.sub(r'\b(?:'+bound_evidence.MONTH+r')\b|\b\d{4}-\d{2}-\d{2}\b',' ',rest,flags=re.I)
    # Numeric thresholds and ranking change the question. Only the dates already
    # bound by the collection-window query can consume a number.
    for day in (relation['params']['begin'],relation['params']['finish']):
        year,_,number=day.split('-')
        rest=re.sub(r'\b(?:'+year+'|0?'+str(int(number))+r')\b',' ',rest)
    words=set(re.findall(r"[\w']+",rest))
    supported=set("""does do did the this that my their chart record records show hold have has contain contains
        any a an all of or and in from through to between during on at by with for please what which whether when
        each give me list report provide tell say count how many were are was is there it we can can't cannot
        if none as separately results result labs lab measured collected collection collected posted posting dates
        date values value units unit status statuses became available availability before after discharge stay ended end
        set aside set_aside unknown final current recorded numbers time times""".split())
    if not words<=supported or not re.search(r'\bcollected\b',request,re.I):
        return False
    # Summary output does not implement subgroup-only or alternate-clock collection queries.
    return not re.search(r'\b(?:only|except|exclude|excluding|without|since|until|signed)\b',request,re.I)


def availability_counts(relation):
    """Derive rollups from the same complete rows that are displayed to the requester."""
    from collections import Counter
    values=[dict(zip(relation['columns'],row)) for row in relation['rows']]
    groups={field:Counter(v[field] for v in values) for field in ('concept','posting','review_state')}
    groups['status']=Counter('unknown' if str(v['result_status'] or '').strip().casefold() in ('','unknown','unverified')
                             else 'recorded' for v in values)
    return groups


def availability_finding(relation, table, parts):
    counts=availability_counts(relation)
    concepts=[v for k,v in relation['params'].items() if k.startswith('concept')]
    totals=', '.join(f"{'eGFR' if c=='egfr' else c.replace('_',' ')} {counts['concept'][c]}" for c in concepts)
    posting=counts['posting']
    other=', '.join(f"{k} {v}" for k,v in posting.items() if k not in ('before discharge','after discharge'))
    state=counts['review_state']
    text=(f"Lab results collected from {relation['params']['begin']} through {relation['params']['finish']}: "
          f"{len(relation['rows'])} ({totals}). {posting['before discharge']} posted before discharge and "
          f"{posting['after discharge']} after discharge." + (f" Other posting times: {other}." if other else '') +
          f" Current final: {state['current_final']}. Set aside: {state['set_aside']}. "
          f"Unknown result status: {counts['status']['unknown']}. Unverified finality: {state['unverified']}. "
          "The table shows each recorded value, unit, status and availability date. "
          "An absent result leaves its value unknown. Posting does not establish when a clinician saw a result "
          "or whether the documented plan was carried out before treatment.")
    return dict(text=text,tables=[table],display=[table],sources=['ask_measurement_result','visit_group'],parts=parts)


def stay_comparison(db, patient, concept, start, end, lookback, select):
    """Select all in-window current/final results and the last prior collection day in one read."""
    params=dict(patient=patient,concept=concept,start=start,end=end,lookback=lookback)
    sql="""WITH samples AS (
        SELECT record_id,event_date,value,value_text,value_censor,unit,result_status,
               CASE WHEN """+bound_evidence.FINAL+""" THEN 1 ELSE 0 END AS qualifying FROM measurement
        WHERE patient_id=:patient AND concept=:concept AND event_date BETWEEN :lookback AND :end
        )
        SELECT CASE WHEN qualifying=0 THEN 'discharge day, set aside'
                    WHEN event_date<:start THEN 'prior' ELSE 'in stay' END AS period,
               record_id,event_date,value,value_text,value_censor,unit,result_status
        FROM samples WHERE event_date=:end OR (qualifying=1 AND (event_date>=:start OR
            event_date=(SELECT max(event_date) FROM samples WHERE qualifying=1 AND event_date<:start)))
        ORDER BY event_date,record_id LIMIT 501"""
    rows=select(db,sql,params,None)
    return rows if len(rows)<=500 else None


def measurement_change(before, after):
    """Subtract recorded decimals only for two comparable, uncensored measurements."""
    from decimal import Decimal
    if not before.get('unit') or before['unit']!=after.get('unit'):
        return None
    for row in (before,after):
        if (type(row.get('value')) not in (int,float) or row.get('value_censor') not in (None,'','=','eq')
                or re.match(r'\s*[<>≤≥]',str(row.get('value_text') or ''))
                or not Decimal(str(row['value'])).is_finite()):
            return None
    return Decimal(str(after['value']))-Decimal(str(before['value']))


def verified_sql_change(relation, text):
    """Recognize a rounded, unit-bearing delta only when subtraction is reproducible from its cited rows."""
    from decimal import Decimal
    columns=relation['columns']
    period=next((c for c in ('period','side') if c in columns),None)
    if not period or not {'value','unit','record_id','event_date','change'}<=set(columns):
        return set()
    rows=[dict(zip(columns,row)) for row in relation['rows']]
    prior=[r for r in rows if r[period] in ('prior','pre')]
    stay=[r for r in rows if r[period] in ('in stay','in_stay')]
    if len(prior)!=1 or not stay or any(not r['event_date'] or not r['record_id'] for r in rows):
        return set()
    first_day=min(r['event_date'] for r in stay)
    first=[r for r in stay if r['event_date']==first_day]
    if len(first)!=1 or prior[0]['event_date']>=first_day:return set()
    a,b=prior[0],first[0]
    delta=measurement_change(a,b)
    if delta is None or b['change']!=b['value']-a['value']:return set()
    # A wrong sign anywhere on the same printed magnitude must not borrow support
    # from a second occurrence. No global tolerance is applied to other numbers.
    admitted=set()
    for match in re.finditer(r'(?<![\w.])([+-]?\d+(?:\.\d+)?)\s*'+re.escape(a['unit'])+r'(?!\w)',text,re.I):
        value=Decimal(match[1])
        if value==delta:admitted.add(match[1].lstrip('+-'))
        elif abs(value)==abs(delta):return set()
    return admitted


def describe_stay_comparison(rows, concept, start, end=None):
    """Keep collection clocks, units and censoring with each endpoint."""
    label=concept.replace('_',' ')
    prior=[r for r in rows if r['period']=='prior']
    stay=[r for r in rows if r['period']=='in stay']
    first=[r for r in stay if r['event_date']==stay[0]['event_date']] if stay else []
    def recorded(row):
        numeric=row['value']
        value=row['value_text'] if numeric is None else str(numeric)
        if row['value_censor'] and row['value_censor'] not in ('=','eq'):
            value=row['value_text'] or str(row['value_censor'])+' '+str(numeric)
        return f"{row['event_date']}: {value if value is not None else 'value unknown'} {row['unit'] or '(unit unknown)'}"
    message=[f"Last prior final {label}: "+('; '.join(map(recorded,prior)) or 'none recorded in the requested lookback')+'.',
             f"Final {label} during the stay: "+('; '.join(map(recorded,stay)) or 'none recorded')+'.']
    if len(prior)==len(first)==1:
        a,b=prior[0],first[0]
        delta=measurement_change(a,b)
        if delta is not None:
            message.append(f"Change from prior to first in-stay result: {delta:+f} {a['unit']}.")
            if end:
                from ..clinical import ask_context
                ask_context.remember('verified_lab_change',dict(concept=concept,prior=a['record_id'],first=b['record_id'],
                    operands=[a['value'],b['value']],unit=a['unit'],change=format(delta,'+f')))
        else:
            message.append('A numeric change requires comparable units and two uncensored numeric values.')
    else:
        message.append('The prior-to-first change is undetermined without a uniquely timed value at both endpoints.')
    later=[r for r in stay if r['event_date']>start]
    if end:
        discharge=[recorded(r) for r in stay if r['event_date']==end]
        other=sum(r['period']=='discharge day, set aside' for r in rows)
        if other:
            discharge.append(f'{other} additional discharge-day record(s) did not qualify as current and final')
        message.append(f"Discharge day ({end}): "+('; '.join(discharge) or f'no {label} collection was recorded')+'.')
    if not later:
        message.append(f"No later final {label} was collected during the stay after admission day. The labs cannot establish whether it stayed stable.")
    else:
        message.append('Subsequent values are shown by collection date. Clinical stability requires interpreting the size and timing of any change.')
    return ' '.join(message)
