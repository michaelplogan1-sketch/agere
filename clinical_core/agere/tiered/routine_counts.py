"""Closed, source-bound counts for routine warehouse questions."""

from contextlib import closing
from dataclasses import dataclass
import re
import sqlite3

from sqlglot import exp

from ..clinical import ask_context
from ..clinical.local_compiler import MEASUREMENT_ALIASES
from . import governed, primary_findings, store, structured_workflows


COUNT = re.compile(r'\b(?:how many|count(?:s|ing)?|number of|give the (?:total|count))\b',re.I)
PATIENTS = re.compile(r'\b(?:patients?|people|persons?|members?)\b',re.I)
BLOCKED = re.compile(r'\b(?:our|their earlier|previous|saved|prior result|excluding|except|unless|only if|without|earlier|latest result|'
    r'average|mean|median|percent(?:age)?|rate|estimate|forecast|rank|list|per (?:patient|month|provider)|group(?:ed)? by|by each|'
    r'clinical advice|should|recommend\w*|diagnos(?:e|ing) them|contact|outreach|worklist|prove|prior period)\b',re.I)
WORDING = ('count counts counting distinct unique number total totals tally deduplicate duplicate once each patients '
    'patient members member record records rows row warehouse chart current table snapshot recorded documented '
    'exactly explicit use using based included only relevant represented represent calendar year period during through '
    'until inclusive start started starting end dates date event events numeric at least same clinical two separately '
    'within had have more observed measurement measured measurements observation observations result results '
    'value values test tests tested with without received report care completed visit visits counted encounter encounters among even '
    'final status scheduled still marked which any derive alongside')
CODE = re.compile(r'\b(?:starting with|starting|beginning with|begins with|prefix)\s+(?:icd[- ]?10(?:[- ]cm)?\s+)?([a-z]\d[a-z0-9])\b',re.I)
YEARS = re.compile(r'\b20\d{2}\b')
ISODATE = re.compile(r'\b20\d{2}-\d\d-\d\d\b')
VISIT_TYPES = {
    'emergency_visit':r'(?:emergency department|ed|emergency) (?:visits?|encounters?)',
    'inpatient_admission':r'(?:hospital )?inpatient (?:admissions?|visits?)',
    'primary_care_visit':r'primary care visits?',
    'urgent_care_visit':r'urgent care visits?',
    'telehealth_contact':r'telehealth (?:contacts?|visits?)',
}
APPOINTMENT = {'no_show':r'no[- ]shows?', 'cancelled':r'cancel(?:l)?ed', 'fulfilled':r'fulfilled',
               'attended':r'attended', 'booked':r'booked'}
PREFIX_NAMES = {'I50':'heart failure', 'E11':'type 2 diabetes(?: mellitus)?', 'N18':'chronic kidney disease|ckd',
                'J45':'asthma', 'I10':'(?:essential )?hypertension', 'D64':'anemia'}
MEASURES = {c:aliases for c,aliases in MEASUREMENT_ALIASES.items()
            if c in {'hba1c','creatinine','egfr','potassium','hemoglobin','sodium','systolic_bp','diastolic_bp','weight'}}
ALIASES = {alias:concept for concept,aliases in MEASURES.items() for alias in aliases}
MEASURE_NAME = re.compile(r'(?<!\w)(?:'+'|'.join(map(re.escape,sorted(ALIASES,key=len,reverse=True)))+r')(?!\w)')
NUMERIC = "typeof(value) IN ('integer','real')"
PATIENT_AGE = (
    r'(?:(?:with |of )?(?:a |an )?(?:recorded )?(?:latest )?age (?:of )?|(?:aged? )?|(?:are ))'
    r'(?P<minimum>at least |over |under )?(?P<age>\d{1,3})(?: years?(?: old)?)?'
    r'(?P<suffix> (?:or older|and older|and over|or younger)|\+)?'
)
COVERAGE_LABEL = r'(?:medicaid|medicare|commercial|uninsured)'
RECORDED_COVERAGE = (
    rf'(?: (?:who )?(?:have|with) (?:a |an )?recorded coverage type of (?P<coverage>{COVERAGE_LABEL})'
    rf'| (?:who )?(?:are )?(?:listed|recorded) as (?:having )?(?P<listed>{COVERAGE_LABEL}))'
)
AGE_FILTER = re.compile(
    r'(?:distinct |unique )?patients? ' + PATIENT_AGE + RECORDED_COVERAGE
)
DIAGNOSIS = "(is_diagnosis=1 OR (is_diagnosis IS NULL AND diagnosis_basis='ehr_problem_list'))"


@dataclass(frozen=True)
class RoutineCount:
    kind: str
    sql: str
    params: dict
    tables: tuple
    labels: tuple
    basis: str

    def render(self,row):
        finding = '. '.join(f'{value:,} {name}' for value,name in zip(row,self.labels))
        window = (f' From {self.params["start"]} through {self.params["end"]}.' if 'start' in self.params else '')
        return finding[0].upper()+finding[1:]+'.'+window+' '+self.basis


def strip(text, pattern):
    return re.sub(r'(?<!\w)(?:'+pattern+r')(?!\w)',' ',text)


def take(text, patterns):
    hits=[(value,strip(text,pattern)) for value,pattern in patterns.items() if strip(text,pattern)!=text]
    return hits[0] if len(hits)==1 else (None,text)


def bounded(text, extras=''):
    return not re.search(r'\d',text) and primary_findings.covers(text,WORDING+' '+extras)


def patients_plan(text):
    if not PATIENTS.search(text) or ISODATE.search(text) or YEARS.search(text):
        return None
    scope=re.sub(r'\b(?:how many|count|number of|give the count of)\b',' ',text)
    scope=re.sub(r'[.?]','',scope).strip().removeprefix('the ')
    if re.fullmatch(r'(?:distinct |unique )?patients? (?:are )?(?:in|on) (?:the |this )?(?:current )?(?:warehouse(?: patient)? table|warehouse|patient (?:table|roster))',scope):
        sql,params,label='SELECT count(DISTINCT patient_id) FROM patient',{},'distinct patients in the received patient table'
    elif filters:=AGE_FILTER.fullmatch(scope):
        value, prefix, suffix = filters['age'], filters['minimum'], filters['suffix']
        if not value or int(value)>125 or (prefix is not None)==(suffix is not None):
            return None
        operator = {'at least ': '>=', 'over ': '>', 'under ': '<'}.get(prefix, '<=' if suffix == ' or younger' else '>=')
        coverage = filters['coverage'] or filters['listed']
        age = int(value)
        sql = f'SELECT count(DISTINCT patient_id) FROM patient WHERE age_latest{operator}:age AND coverage_type=:coverage'
        params = {'age': age, 'coverage': coverage}
        label = f'distinct patients with recorded latest age {operator} {age} and recorded coverage type {coverage.title()}'
    elif age:=re.fullmatch(r'(?:distinct |unique )?patients? (?:have (?:a |an )?(?:recorded )?(?:latest )?age of |with (?:a |an )?(?:recorded )?(?:latest )?age of |are )(\d{1,3}) (?:years? )?(?:or older|and older|and over)',scope):
        age_limit=int(age[1])
        if age_limit>125:
            return None
        sql,params,label='SELECT count(DISTINCT patient_id) FROM patient WHERE age_latest>=:age',{'age':age_limit},f'distinct patients with recorded latest age {age_limit} or older'
    elif flag:=re.fullmatch(r'(?:distinct |unique )?patients? (?:have|with) (female|male) (?:recorded )?as (?:their )?sex(?: in (?:this|the) warehouse)?',scope):
        sql,params,label='SELECT count(DISTINCT patient_id) FROM patient WHERE sex_reported=:sex',{'sex':flag[1][0].upper()},f'distinct patients with {flag[1]} recorded as their sex'
    elif flag:=re.fullmatch(r'(?:distinct |unique )?patients? (?:have|with) (medicaid|medicare|commercial|uninsured) (?:recorded )?as (?:their )?coverage type',scope):
        sql,params,label='SELECT count(DISTINCT patient_id) FROM patient WHERE coverage_type=:coverage',{'coverage':flag[1]},f'distinct patients with {flag[1]} recorded as their coverage type'
    elif re.fullmatch(r'(?:distinct |unique )?patients? (?:have|with) no (?:recorded )?primary care clinician id(?: recorded)?(?: (?:on|in) (?:their|the) (?:warehouse )?patient record)?',scope):
        sql,params,label="SELECT count(DISTINCT patient_id) FROM patient WHERE nullif(trim(pcp_clinician_id),'') IS NULL",{},'distinct patients with a missing primary care clinician ID'
    else:
        return None
    return RoutineCount('routine_patient_count',sql,params,('patient',),(label,),
                       'This uses the received patient snapshot and the latest recorded age when an age filter is requested.')


def routine_plan(question):
    text=' '.join(question.casefold().split())
    if not COUNT.search(text) or BLOCKED.search(text):
        return None
    simple=patients_plan(text)
    if simple is not None:
        return simple
    period=structured_workflows.period(text)
    if not period:
        return None
    params=dict(start=period[0],end=period[1]); rest=YEARS.sub(' ',ISODATE.sub(' ',text))
    measures={ALIASES[match] for match in MEASURE_NAME.findall(rest)}
    if len(measures)>1:
        return None
    measure=next(iter(measures),None)
    without_measure=MEASURE_NAME.sub(' ',rest)
    if measure and re.search(r'\b(?:current|final|corrected|preliminary|amended|excluding)\b',text):
        return None
    prefix=CODE.search(text)
    if prefix and len(CODE.findall(text))==1 and PATIENTS.search(text) and re.search(r'\bdiagnos(?:is|es)\b',text):
        code=prefix[1].upper()
        words=strip(CODE.sub(' ',without_measure),r'icd[- ]?\s*10(?:[- ]cm)?')
        if code in PREFIX_NAMES:
            words=strip(words,PREFIX_NAMES[code])
        if not bounded(words,'icd diagnosis diagnoses diagnosed code codes prefix beginning begins starting cohort denominator'):
            return None
        params['code']=code+'%'
        common=f'''WITH people AS (
            SELECT patient_id,max(CASE WHEN {DIAGNOSIS} THEN 1 ELSE 0 END) AS diagnosis
            FROM condition WHERE upper(icd10) LIKE :code AND event_date BETWEEN :start AND :end
            AND patient_id IS NOT NULL GROUP BY patient_id)'''
        if measure and 'numeric' in text:
            params['measure']=measure
            sql=common+f''', tested AS (SELECT DISTINCT patient_id FROM measurement WHERE concept=:measure AND {NUMERIC}
                AND event_date BETWEEN :start AND :end)
                SELECT count(CASE WHEN diagnosis=1 AND tested.patient_id IS NOT NULL THEN 1 END),
                count(CASE WHEN diagnosis=1 THEN 1 END),count(tested.patient_id),count(*) FROM people LEFT JOIN tested USING (patient_id)'''
            return RoutineCount('routine_diagnosed_measurement_counts',sql,params,('condition','measurement'),
                ('diagnosed patients with a recorded numeric result','patients with a recorded diagnosis',
                 'coded patients with a recorded numeric result','patients with any matching coded condition row'),
                'The diagnosis cohort uses explicit diagnosis flags or EHR problem-list entries. The wider coded cohort is shown separately. Both diagnosis and result use their recorded event dates.')
        if measure:
            return None
        return RoutineCount('routine_diagnosis_counts',common+' SELECT count(CASE WHEN diagnosis=1 THEN 1 END),count(*) FROM people',
            params,('condition',),('distinct patients with a recorded diagnosis','distinct patients with any matching coded condition row'),
            'The diagnosis count uses explicit diagnosis flags or EHR problem-list entries. The wider coded count can include other evidence types.')
    visit,without_visit=take(rest,VISIT_TYPES)
    if visit and PATIENTS.search(text) and re.search(r'\bcompleted\b',text) and bounded(without_visit,'admission admissions'):
        params['type']=visit
        return RoutineCount('routine_completed_visit_counts',
            "SELECT count(*),count(DISTINCT patient_id) FROM visit WHERE type_concept=:type AND status='completed' AND event_date BETWEEN :start AND :end",
            params,('visit',),('completed recorded visits','distinct patients'),
            'Counts use recorded visit rows, the completed status, and the visit start date.')
    appointment,without_status=take(rest,APPOINTMENT)
    if appointment and PATIENTS.search(text) and re.search(r'\bappointments?\b',text) and bounded(without_status,'appointment appointments outcome outcomes'):
        params['status']=appointment
        return RoutineCount('routine_appointment_counts',
            'SELECT count(*),count(DISTINCT patient_id) FROM appointment WHERE final_status=:status AND scheduled_date BETWEEN :start AND :end',
            params,('appointment',),(f'appointments marked {appointment.replace("_","-")}','distinct patients'),
            'Counts use scheduled dates and the recorded final status.')
    if (measure and not prefix and PATIENTS.search(text) and 'numeric' in text and bounded(without_measure)
            and not re.search(r'\b(?:how many|count|number of) (?:recorded )?(?:measurements?|results?|observations?|rows?)\b',text)):
        params['measure']=measure
        return RoutineCount('routine_numeric_measurement_count',
            f'SELECT count(DISTINCT patient_id) FROM measurement WHERE concept=:measure AND {NUMERIC} AND event_date BETWEEN :start AND :end',
            params,('measurement',),('distinct patients with a recorded numeric result',),
            'Repeated results count once per patient. The date range uses measurement event dates.')
    return None


def supported_row(plan,rows):
    return len(rows)==1 and len(rows[0])==len(plan.labels) and all(type(n) is int and n>=0 for n in rows[0])


def deliver(question,plan,row):
    table=primary_findings.table('Verified counts',tuple(plan.labels),[row])
    return primary_findings.deliver(question,None,plan.kind,{},None,plan.render(row),[table],plan.basis)


def answer(question):
    plan=routine_plan(question)
    if plan is None or store.foreign() or store.mapping():
        return None
    try:
        with closing(store.connect()) as db:
            if not all(db.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone() for table in plan.tables):
                return None
            if plan.params.get('end','')>store.as_of(db) and plan.params.get('status')!='booked':
                return None
            if plan.kind == 'routine_patient_count' and {'age', 'coverage'} <= plan.params.keys():
                if ask_context.bind_execution_scope(plan.kind, clock='snapshot', as_of=store.as_of(db),
                        filters={'age': plan.params['age'], 'coverage_type': plan.params['coverage']}):
                    return None
            rows=primary_findings.read(db,plan.sql,plan.params)
    except sqlite3.OperationalError:
        return None
    return deliver(question,plan,rows[0]) if supported_row(plan,rows) else None


def sql_identity(sql,params):
    """Compare statements after resolving bound literals and projection aliases."""
    statement=governed._sql_tree(sql)
    if not isinstance(statement,exp.Select):
        return None
    for literal in list(statement.find_all(exp.Placeholder)):
        key=literal.name
        if key not in params or type(params[key]) not in (str,int):
            return None
        literal.replace(exp.convert(params[key]))
    statement.set('expressions',[p.this if isinstance(p,exp.Alias) else p for p in statement.expressions])
    return statement.sql(dialect='sqlite',normalize=True)


def recover(question, observations):
    """Reuse only a complete unrestricted read matching a vetted plan and its parameters."""
    plan=routine_plan(question)
    if plan is None or store.foreign() or store.mapping():
        return None
    identity=sql_identity(plan.sql,plan.params)
    if not identity:
        return None
    matches=[]
    for observation in observations:
        if observation['kind']!='read_only_query' or observation.get('cohort_digest') is not None:
            continue
        item=observation['evidence']
        if (item.get('complete') and supported_row(plan,item.get('rows') or [])
                and sql_identity(item.get('sql') or '',item.get('params') or {})==identity):
            matches.append(tuple(item['rows'][0]))
    if matches and len(set(matches))==1:
        return deliver(question,plan,matches[0])
    return None
