"""Read a scalar value or order status from one explicitly named original chart resource."""
from contextlib import closing
import math
import re

from ..clinical import ask_context
from . import bound_evidence, chart_citations, primary_findings, store


REFERENCE = re.compile(
    r'(?<![\w/.-])((?:Observation|MedicationRequest)/[a-z0-9](?:[a-z0-9.-]{0,62}[a-z0-9])?|AGR-[a-f0-9]{24})(?![\w/-]|\.[a-z0-9])',re.I)
OBSERVATION_ID = """coalesce(json_extract(payload,'$.source_observation_id'),
    CASE WHEN json_extract(payload,'$.resourceType')='Observation' THEN 'Observation/'||json_extract(payload,'$.id') END)"""
ORDER_ID = """coalesce(json_extract(payload,'$.source_medication_request_id'),
    CASE WHEN json_extract(payload,'$.resourceType')='MedicationRequest' THEN 'MedicationRequest/'||json_extract(payload,'$.id')
    WHEN json_extract(payload,'$.prescription_id') LIKE 'fhir:fhir:%'
      THEN 'MedicationRequest/'||substr(json_extract(payload,'$.prescription_id'),11) END)"""
NUMERIC_SCOPE = 'dated result number value unit units actually recorded observation cite exact original measurement recorded reading'
TEXT_SCOPE = 'dated chart observation original text recorded quote verbatim cite exact source recorded wording'
ORDER_SCOPE = ('charted order status cite specific exact original distinguish taking taken taking medicine '
               'documented medication record order administration given dose actually')
TEMPORAL = re.compile(r'\b(?:latest|most recent|first|compare|previous|prior|before|after|trend)\b',re.I)
ICD10 = re.compile(r'\bicd[ -]?10(?:[ -]cm)?\b',re.I)


def _label_scope(question, label, terms):
    remaining = REFERENCE.sub('',question)
    remaining = re.sub(r'(?<!\w)'+re.escape(label)+r'(?!\w)','',remaining,flags=re.I)
    return primary_findings.covers(remaining,terms)


def inpatient_sepsis(question, patient, trace):
    """Read charted sepsis records linked to one dated original inpatient encounter."""
    if not (chart_citations.requested(question) and ICD10.search(question)
            and re.search(r'\bsepsis\b',question,re.I)
            and re.search(r'\binpatient (?:encounter|admission|stay)\b',question,re.I)):
        return None
    days,_=bound_evidence.dates_in(question)
    if len(days)!=1:
        return None
    day,=days
    wording=ICD10.sub('ICD',question.replace(day,''))
    if re.search(r'\d',wording) or not primary_findings.covers(wording,
            'sepsis diagnosis diagnoses coded code icd inpatient encounter admission stay use charted chart '
            'documented recorded cite exact original condition record records'):
        return None
    sql="""WITH episode AS (
             SELECT DISTINCT encounter_id FROM encounter
             WHERE patient_id=:patient AND event_date=:day
               AND type_concept='inpatient_admission' AND encounter_id IS NOT NULL
           )
           SELECT r.record_id,r.event_date,json_extract(r.payload,'$.description') AS diagnosis,
                  json_extract(r.payload,'$.icd10') AS code,
                  json_extract(r.payload,'$._lineage[0].file') AS file
           FROM record r JOIN episode e ON json_extract(r.payload,'$.encounter_id')=e.encounter_id
           WHERE r.patient_id=:patient AND r.stream='conditions' AND (SELECT count(*) FROM episode)=1
             AND replace(upper(json_extract(r.payload,'$.icd10')),'.','') GLOB 'A4[01]*'
             AND nullif(trim(json_extract(r.payload,'$.description')),'') IS NOT NULL
           ORDER BY r.event_date,r.record_id"""
    params={'patient':patient,'day':day}
    with closing(store.connect(cohort=[patient])) as db:
        if not {'record','encounter'} <= {x[0] for x in db.execute(
                "SELECT name FROM sqlite_master WHERE name IN ('record','encounter')")}:
            return None
        rows=primary_findings.read(db,sql,params,[patient])
    if not rows:
        return None
    sources,findings,lines=[],[],[]
    for rid,documented,label,code,file_name in rows:
        numbers=[]
        for field,value in (('description',label),('icd10',code)):
            number=len(sources)+1
            numbers.append(number)
            sources.append({'number':number,'record_id':rid,'date':documented,'title':'Chart condition',
                            'source_id':rid,'file':file_name,'field':field,'excerpt':value})
        finding=f'The {day} inpatient encounter has a charted diagnosis of {label} (ICD-10-CM {code}), recorded on {documented}.'
        findings.append({'finding':finding,'citations':numbers})
        lines.append(f'{finding} [{numbers[0]}] [{numbers[1]}]')
    route='dated_inpatient_sepsis'
    result=primary_findings.deliver(question,[patient],route,{},None,'\n'.join(lines),
        [primary_findings.table('Original chart condition records',('Record ID','Recorded date','Diagnosis','ICD-10-CM'),
                                (row[:4] for row in rows))],
        'Read diagnosis and code fields from original conditions explicitly linked to the dated inpatient encounter.')
    result['answer']['sources']=[row[0] for row in rows]
    result['record_citations']={'findings':findings,'sources':sources}
    trace.append({'component':route,'record_ids':result['answer']['sources'],'outcome':'verified'})
    return result


def answer(question,patient,trace):
    refs = set(REFERENCE.findall(question))
    wording = REFERENCE.sub('',question)
    dates,_ = bound_evidence.dates_in(wording)
    if len(refs)!=1 or len(dates)!=1 or TEMPORAL.search(wording) or not chart_citations.requested(question):
        return None
    reference, = refs
    day, = dates
    order=bool(re.search(r'\border status\b',question,re.I))
    quote=bool(re.search(r'\bquote\b',question,re.I) and re.search(r'\bverbatim\b',question,re.I))
    params={'patient':patient,'day':day,'ref':reference}
    if order:
        if not (reference.startswith('AGR-') or reference.startswith('MedicationRequest/')):
            return None
        fields=f"""coalesce(json_extract(payload,'$.medication_name'),json_extract(payload,'$.drug_name')) AS label,
                    coalesce(json_extract(payload,'$.order_status'),json_extract(payload,'$.status')) AS value,
                    {ORDER_ID} AS source_id,
                    CASE WHEN json_extract(payload,'$.order_status') IS NOT NULL THEN 'order_status' ELSE 'status' END AS field,
                    NULL AS unit"""
        condition=f"""stream IN ('medication_orders','prescriptions')
            AND (record_id=:ref OR ({ORDER_ID})=:ref)"""
        route='original_medication_order_status'
    else:
        if not reference.startswith('Observation/') or not (quote or re.search(r'\b(?:number|value) and units?\b',question,re.I)):
            return None
        fields=f"""coalesce(json_extract(payload,'$.name'),json_extract(payload,'$.test'),json_extract(payload,'$.code.text')) AS label,
                    coalesce(json_extract(payload,'$.value'),json_extract(payload,'$.valueQuantity.value'),
                             json_extract(payload,'$.valueString')) AS value,
                    {OBSERVATION_ID} AS source_id,
                    CASE WHEN json_type(payload,'$.value') IS NOT NULL THEN 'value'
                         WHEN json_type(payload,'$.valueString')='text' THEN 'valueString' ELSE 'valueQuantity.value' END AS field,
                    coalesce(json_extract(payload,'$.unit'),json_extract(payload,'$.valueQuantity.unit'),
                             json_extract(payload,'$.valueQuantity.code')) AS unit"""
        condition=f"""stream IN ('labs','vitals') AND ({OBSERVATION_ID})=:ref
            AND coalesce(json_extract(payload,'$.valueQuantity.comparator'),json_extract(payload,'$.value_censor'),'')=''"""
        route='original_observation_text' if quote else 'original_observation_value'
    sql=f"""SELECT record_id,event_date,{fields} FROM record
        WHERE patient_id=:patient AND event_date=:day AND {condition} LIMIT 2"""
    with closing(store.connect(cohort=[patient])) as db:
        cursor=db.execute(sql,params)
        columns=[column[0] for column in cursor.description]
        values=cursor.fetchall()
    if len(values)!=1:
        return None
    rid,record_day,label,value,source,field,unit=values[0]
    terms=ORDER_SCOPE if order else TEXT_SCOPE if quote else NUMERIC_SCOPE
    if not (label and _label_scope(question,label,terms)):
        return None
    extra=''
    if order:
        if not isinstance(value,str) or not value.strip():
            return None
        text=f'The charted {label} order status on {record_day} was {value}.'
        if re.search(r'\b(?:tak(?:e|ing|en)|dose|administration)\b',question,re.I):
            extra=' The order record establishes the order status. Administration records would establish whether a dose was given.'
    elif quote:
        if not isinstance(value,str) or not 1<=len(value.strip())<=600:
            return None
        text=f'“{value}”'
    else:
        if type(value) not in (int,float) or not math.isfinite(value) or not isinstance(unit,str) or not unit.strip():
            return None
        text=f'The original {label} observation records {value} {unit} on {record_day}.'
    ask_context.query_result(sql,params,columns,[list(row) for row in values],[patient])
    cited={'number':1,'record_id':rid,'date':record_day,'title':label,'source_id':source or rid,
           'file':None,'field':field,'excerpt':str(value)}
    result=primary_findings.deliver(question,[patient],route,{},None,f'{text} [1]{extra}',
        [primary_findings.table('Original chart record',('Record ID','Original source','Field','Value','Unit'),
         ((rid,source or rid,field,value,unit),))],
        'Bound directly to the explicit original resource in the selected patient chart.')
    result['answer']['sources']=[rid]
    result['record_citations']={'findings':[{'finding':text,'citations':[1]}],'sources':[cited]}
    trace.append({'component':route,'record_id':rid,'outcome':'verified'})
    return result
