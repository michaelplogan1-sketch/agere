"""Compile explicit counts over mapped semantic tables into parameterized SQLite."""
from dataclasses import dataclass
import re
import sqlite3

from . import governed, primary_findings, scoped_analytics, store


COUNT = re.compile(r'^\s*(?:how many|count|give (?:me )?the (?:number|count) of)\b', re.I)
FRONTED_COHORT = re.compile(r'^(?:among|for)\s+(.+?\bproblem[- ]lists?)\s*,\s*(.+)$')
CODE = re.compile(r'(?<![\w.-])(?:[A-Z]\d[A-Z0-9](?:\.[A-Z0-9]{1,4})?)(?![\w.-])', re.I)
PROBLEM_LIST = re.compile(r'\bproblem[- ]lists?\b')
YEAR = re.compile(r'\b(?:19|20)\d{2}\b')
PERSON = re.compile(r'^\s*(?:(?:distinct|unique|individual|eligible|recorded)\s+)*(?:patients?|people|persons?|individuals?)\b')
ORDER = re.compile(r'\b(?:prescription orders?|orders?|prescriptions?|prescribed)\b')
RESULT = re.compile(r'\b(?:results?|observations?|tests?|measurements?)\b')
UNSUPPORTED = re.compile(r'\b(?:not|without|excluding|unless|except|only if|percent(?:age)?|rate|mean|average|median|'
                         r'group(?:ed)? by|breakdown|by each|by month|listed by|latest|first|last|per patient|'
                         r'discharge|readmission|unlinked|filled|dispens\w*|taking|compared|versus|'
                         r'notes?|text|cite|estimate|forecast|our last|those|these|them|previous)\b')
CONDITION_NAMES = {
    'E119': ('type 2 diabetes mellitus', 'type 2 diabetes'),
    'I10': ('essential hypertension', 'hypertension'),
    'N1831': ('stage 3a chronic kidney disease', 'chronic kidney disease stage 3a', 'stage 3a ckd', 'ckd stage 3a'),
    'J45909': ('unspecified asthma', 'asthma'),
    'I5022': ('chronic systolic heart failure',),
    'E785': ('hyperlipidemia',),
    'I4891': ('atrial fibrillation',),
}
ENCOUNTERS = {
    'office': r'(?:outpatient )?office (?:visits?|encounters?)',
    'emergency': r'(?:emergency department|ed|emergency) (?:visits?|encounters?)',
    'inpatient': r'(?:hospital inpatient|inpatient) (?:admissions?|stays?|visits?|encounters?)',
}
LABS = {
    '4548-4': (r'(?:hemoglobin )?a1c|hba1c', r'%', ('%',)),
    '2823-3': (r'potassium', r'mmol\s*/\s*l', ('mmol/l',)),
    '2160-0': (r'creatinine', r'mg\s*/\s*dl', ('mg/dl',)),
    '33914-3': (r'egfr|estimated glomerular filtration rate',
                r'ml\s*/\s*min\s*/\s*1\.73\s*m(?:\^?2|²)', ('ml/min/1.73m2',)),
}
THRESHOLD = re.compile(r'\b(at or above|at or below|greater than or equal to|less than or equal to|'
                       r'at least|at most|greater than|less than|above|below|over|under)\s+(\d+(?:\.\d+)?)')
OPERATORS = {'at or above':'>=', 'at least':'>=', 'greater than or equal to':'>=',
             'at or below':'<=', 'at most':'<=', 'less than or equal to':'<=',
             'greater than':'>', 'above':'>', 'over':'>', 'less than':'<', 'below':'<', 'under':'<'}
GRAMMAR = ('distinct unique separate once recorded record records completed completion calendar full year '
           'count counting total number at least one had showed reported documented has any with across '
           'received snapshot source all dates entry entries entire patients individuals encounters visits '
           'orders dated order prescriptions person people eligible both among code codes')
RANKED_ORDERS = re.compile(
    r'^which (?P<limit>two|three|four|five|six|[1-9]|1[0-2]) (?:calendar )?months '
    r'(?:of|in) (?P<year>20\d{2}) had the most (?P<drug>[\w -]+?) (?:prescription )?orders?\s*\?\s*'
    r'(?:give (?:both |the |all )?monthly counts\.\s*)?use (?:the )?authored order date '
    r'and break ties by (?:the )?earliest month\s*[.?]?$', re.I)
MONTH_LIMITS = dict(two=2,three=3,four=4,five=5,six=6)


@dataclass(frozen=True)
class CountQuery:
    kind: str
    sql: str
    params: dict
    grain: str
    rebind: tuple


def _remove(text, phrase):
    return re.sub(r'(?<!\w)'+phrase+r'(?!\w)', ' ', text)


def _conditions(text, db):
    """Return the named exact codes, admitting descriptions attached to those codes."""
    codes = tuple(dict.fromkeys(match.group().replace('.','').upper() for match in CODE.finditer(text)
                               if match.group().casefold()!='a1c'))
    if not codes or len(codes)>2 or not PROBLEM_LIST.search(text):
        return (), text
    residual = CODE.sub(lambda match: match.group() if match.group().casefold()=='a1c' else ' ',
                        PROBLEM_LIST.sub(' ',text))
    residual = re.sub(r'\bicd[- ]?10(?:[- ]?cm)?\b',' ',residual)
    names = {name.casefold() for code in codes for name in CONDITION_NAMES.get(code,())}
    for code in codes:
        rows = db.execute("SELECT DISTINCT label FROM problem_list_entry WHERE replace(upper(icd10),'.','')=?", (code,))
        names.update(row[0].casefold() for row in rows if row[0])
    for name in sorted(names,key=len,reverse=True):
        residual = _remove(residual,re.escape(name))
    return codes,residual


def _period(period, params, column):
    first,last = period
    if first[5:]=='01-01' and last[5:]=='12-31':
        params['year']=first[:4]
        return f"{column} BETWEEN :year||'-01-01' AND :year||'-12-31'", ('year',)
    params.update(start=first,end=last)
    return f'{column} BETWEEN :start AND :end', ()


def _field_type(table, db):
    # A missing feed must not be reported as a measured zero.
    return bool(db.execute(f'SELECT EXISTS(SELECT 1 FROM {table} LIMIT 1)').fetchone()[0])


def _ranked_orders(matched, db):
    year = matched['year']
    if year+'-12-31' > store.as_of(db):
        return None
    drug = ' '.join(matched['drug'].casefold().split())
    if not db.execute("SELECT 1 FROM prescription WHERE lower(trim(drug_name))=? "
                      "AND ordered_date BETWEEN ? AND ? LIMIT 1",(drug,year+'-01-01',year+'-12-31')).fetchone():
        return None
    limit = int(matched['limit']) if matched['limit'].isdigit() else MONTH_LIMITS[matched['limit'].casefold()]
    sql = """SELECT substr(ordered_date,1,7) AS month,count(DISTINCT record_id) AS orders
             FROM prescription WHERE lower(trim(drug_name))=:drug
             AND ordered_date BETWEEN :year||'-01-01' AND :year||'-12-31'
             GROUP BY month ORDER BY orders DESC,month ASC LIMIT :limit"""
    return CountQuery('prescription',sql,dict(drug=drug,year=year,limit=limit),'monthly_order_ranking',('year',))


def compile_count(question, db):
    text = question.casefold().strip()
    ranked = RANKED_ORDERS.fullmatch(text)
    if ranked:
        try:
            return _ranked_orders(ranked,db)
        except sqlite3.OperationalError:
            return None
    cohort = FRONTED_COHORT.match(text)
    if cohort:
        text = cohort[2].rstrip('? ')+' among '+cohort[1]
    first = COUNT.match(text)
    if not first or '?' in text.rstrip('?') or UNSUPPORTED.search(text):
        return None
    text = text[first.end():].strip()
    try:
        return _compile(text, db)
    except sqlite3.OperationalError:
        return None  # optional mapped table or field absent


def _compile(text, db):
    codes, rest = _conditions(text, db)
    if PROBLEM_LIST.search(rest) or (not codes and CODE.search(_remove(rest,'a1c'))):
        return None
    if len(codes)==2 and not re.search(r'\bboth\b|\band\b',rest):
        return None
    if codes and re.search(r'\b(?:or|either)\b',rest):
        return None
    active = bool(re.search(r'\bactive\b',rest)) and bool(codes)
    if active:
        rest = _remove(rest,'active')
    params = {f'code{i}':code for i,code in enumerate(codes)}
    conditions = [f"""EXISTS (SELECT 1 FROM problem_list_entry d WHERE d.patient_id=r.patient_id
                           AND replace(upper(d.icd10),'.','')=:code{i}"""
                  + (" AND lower(trim(d.clinical_status))='active'" if active else '') + ')'
                  for i in range(len(codes))]
    encounter = [(value,phrase) for value,phrase in ENCOUNTERS.items() if _remove(rest,phrase)!=rest]
    tests = [(key,phrase,unit,units) for key,(phrase,unit,units) in LABS.items() if _remove(rest,phrase)!=rest]
    has_order = bool(ORDER.search(rest))
    subjects = bool(PERSON.match(text))
    if sum(map(bool,(encounter, tests,has_order)))>1 or len(encounter)>1 or len(tests)>1:
        return None
    if active and (encounter or tests or has_order):
        return None

    if encounter:
        value, phrase = encounter[0]
        if not re.search(r'\bcompleted\b',rest):
            return None
        table, event, grain='encounter','event_date','encounter_records'
        params['type']=value
        conditions.extend(("r.type=:type", "lower(r.status)='completed'"))
        rest = _remove(rest,phrase)

    elif tests:
        code, phrase, unit, units = tests[0]
        if not RESULT.search(rest):
            return None
        table, event, grain='measurement','event_date','observation_records'
        params['loinc']=code
        if not db.execute('SELECT 1 FROM measurement WHERE loinc=? LIMIT 1',(code,)).fetchone():
            return None
        conditions.append('r.loinc=:loinc')
        rest = _remove(rest,phrase)
        finals = re.search(r'\bfinal(?:ized)?(?: or corrected)?\b',rest)
        if finals:
            conditions.append("lower(r.result_status) IN ('final','corrected','amended')" if 'corrected' in finals[0]
                              else "lower(r.result_status)='final'")
            rest = rest[:finals.start()]+' '+rest[finals.end():]
        if re.search(r'\bcurrent\b',rest):
            conditions.append('r.result_current=1')
            rest = _remove(rest,'current')
        threshold = THRESHOLD.search(rest)
        if threshold:
            units_match = re.match(r'\s*(?:'+unit+r')(?![a-z0-9/])',rest[threshold.end():])
            if not units_match:
                return None
            params.update(threshold=float(threshold[2]), unit=units[0])
            conditions.extend((f'r.value {OPERATORS[threshold[1]]} :threshold',
                "replace(replace(replace(lower(r.unit),' ',''),'²','2'),'^','')=:unit",
                'r.value_censor IS NULL', 'r.excluded_reason IS NULL'))
            rest = rest[:threshold.start()]+' '+rest[threshold.end()+units_match.end():]
        rest = RESULT.sub(' ',rest)

    elif has_order:
        table, event, grain='prescription','ordered_date','order_records'
        names = [row[0] for row in db.execute("SELECT DISTINCT lower(trim(drug_name)) FROM prescription WHERE trim(drug_name)<>''")]
        mentioned = [(name,_remove(rest,re.escape(name))) for name in names if _remove(rest,re.escape(name))!=rest]
        if len(mentioned)!=1:
            return None
        params['drug'],rest = mentioned[0]
        conditions.append('lower(trim(r.drug_name))=:drug')
        rest = ORDER.sub(' ',rest)
        # Authored order date is supported. EHR audit entry/creation time is separate.
        if re.search(r'\b(?:entered|created|submitted|received)\b',rest):
            return None
        rest = _remove(rest,'authored')

    elif codes and subjects and not YEAR.search(rest):
        table, event, grain='patient',None,'distinct_patients'
    else:
        return None

    if not subjects and not re.search(r'\b(?:records?|orders?|observations?|results?|visits?|encounters?|admissions?)\b',text):
        return None
    if re.search(r'[<>+=/]|\d|\b(?:or|before|after|since|between|until)\b',YEAR.sub('',rest)):
        return None
    # Once the named source descriptors and a single period are bound, reject remaining qualifiers.
    if not primary_findings.covers(rest,GRAMMAR):
        return None
    if not _field_type('problem_list_entry' if table=='patient' else table,db):
        return None
    rebind = ()
    if event:
        period = scoped_analytics.calendar_period(rest)
        if period is None:
            return None
        start,end = period
        if end > store.as_of(db) or not db.execute(
            f'SELECT 1 FROM {table} WHERE {event} BETWEEN ? AND ? LIMIT 1',
            (start[:4]+'-01-01',start[:4]+'-12-31'),
        ).fetchone():
            return None
        dates,rebind = _period(period,params,f'r.{event}')
        conditions.append(dates)
    elif YEAR.search(rest):
        return None
    grain = 'distinct_patients' if subjects else grain
    value = 'DISTINCT r.patient_id' if subjects else 'DISTINCT r.record_id'
    where = ' AND '.join(f'({predicate})' for predicate in conditions)
    sql = f'SELECT count({value}) AS {grain} FROM {table} r WHERE {where}'
    if governed.check(text,sql,params):
        return None
    return CountQuery(table,sql,params,grain,rebind)
