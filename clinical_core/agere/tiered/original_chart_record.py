"""Read a scalar value or order status from one explicitly named original chart resource."""
from contextlib import closing
import json
import math
import re

from ..clinical import answer_release, ask_context, healthcare_learning
from . import bound_evidence, chart_citations, primary_findings, store


REFERENCE = re.compile(
    r'(?<![\w/.-])((?:Observation|MedicationRequest)/[a-z0-9](?:[a-z0-9.-]{0,62}[a-z0-9])?|AGR-[a-f0-9]{24})(?![\w/-]|\.[a-z0-9])',re.I)
FHIR_REFERENCE = re.compile(r'(?<![\w/.-])((?:DiagnosticReport|MedicationAdministration|ImagingStudy|ServiceRequest|Specimen)'
                            r'/[a-z0-9](?:[a-z0-9.-]{0,62}[a-z0-9])?)(?![\w/-]|\.[\w.-])', re.I)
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
RESULT_REQUEST = re.compile(r'\b(?:results?|(?:a|linked|final|diagnostic|attached) reports?)\b', re.I)
ADMINISTRATION_MEANING = {
    'completed': 'This record documents a completed administration.',
    'in-progress': 'This record shows administration in progress. It does not document a completed dose.',
    'not-done': 'This record documents that the administration was not performed.',
    'on-hold': 'This record shows the administration on hold. It does not document a completed dose.',
    'stopped': 'This record shows the administration was stopped. It does not document a completed dose.',
    'entered-in-error': 'This record was entered in error and cannot establish that the dose was given.',
}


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


def received_fhir_resource(question, patient, trace):
    """Read recorded fields from one explicitly named FHIR resource."""
    references = set(FHIR_REFERENCE.findall(question))
    wording = FHIR_REFERENCE.sub('', question)
    dates, _ = bound_evidence.dates_in(wording)
    if len(references) != 1 or REFERENCE.search(wording) or len(dates) > 1 or TEMPORAL.search(wording):
        return None
    reference, = references
    kind = reference.split('/', 1)[0]
    sql = """SELECT record_id,event_date,payload FROM record WHERE patient_id=:patient
             AND json_extract(payload,'$.source_fhir_reference')=:ref
             AND (:day IS NULL OR event_date=:day) LIMIT 2"""
    params = {'patient': patient, 'ref': reference, 'day': next(iter(dates), None)}
    with closing(store.connect(cohort=[patient])) as db:
        rows = db.execute(sql, params).fetchall()
    if len(rows) != 1:
        return None
    rid, date, body = rows[0]
    item = json.loads(body)
    administration = kind == 'MedicationAdministration'
    conclusion = item.get('conclusion')
    label_field = 'medication_name' if administration else 'name'
    label = item.get(label_field)
    status = item.get('source_fhir_status')
    event = item.get('source_fhir_event_time')
    issued = item.get('source_fhir_issued_time')
    common = ('original received dated chart exact cite citation record recorded documented list '
              'show status time date when says say findings finding description verbatim quote report source field value')
    terms = ('medication administration administered timestamp drug given dose confirm confirms establish '
             'completed completion still in progress performed shows show' if administration else
             'diagnostic report radiology radiograph x ray imaging study order request specimen '
             'final conclusion impression issued published examination effective collection collected '
             'establish establishes confirms confirm result results linked attached associated have')
    # A user can describe an airway specimen culture at the broader respiratory level.
    if kind == 'ServiceRequest' and RESULT_REQUEST.search(wording) and re.search(
            r'\b(?:endotracheal|tracheal) aspirate\b.*\bculture\b', label or '', re.I):
        terms += ' respiratory'
    source_words = re.findall(r'[a-z]+', f'{label or ""} {conclusion or ""}'.lower())
    if not primary_findings.covers(wording, ' '.join((common, terms, *source_words))):
        return None
    if not status or (administration and not label):
        return None
    if kind == 'DiagnosticReport' and not conclusion and not re.search(r'\b(?:status|issued|time|date)\b', wording, re.I):
        return None
    values = [(label_field, label), ('source_fhir_status', status), ('source_fhir_event_time', event),
              ('source_fhir_issued_time', issued), ('conclusion', conclusion)]
    fields = [(field, value) for field, value in values if value is not None]
    heading = f'{label or kind} was recorded as {status}.'
    if event:
        clock = {'MedicationAdministration': ('Administration time' if status == 'completed' else 'Recorded effective time'),
                 'DiagnosticReport': 'Effective time',
                 'ImagingStudy': 'Study started', 'ServiceRequest': 'Order authored', 'Specimen': 'Specimen collected'}[kind]
        heading += f' {clock}: {event}.'
    if issued:
        heading += f' Issued: {issued}.'
    if conclusion:
        heading += f' Original conclusion: “{conclusion}”'
    missing = []
    if administration and not event and re.search(r'\b(?:when|time|timestamp|date)\b', wording, re.I):
        missing.append('The original administration record does not state an administration time.')
    source_rows = [(rid, reference, field, value) for field, value in fields]
    ask_context.query_result(sql, params, ['record_id','event_date','payload'], [list(rows[0])], [patient])
    route = 'original_fhir_record'
    citations = [{'number': index, 'record_id': rid, 'source_id': reference, 'date': date,
                  'title': label or kind, 'field': field, 'excerpt': str(value)}
                 for index, (field, value) in enumerate(fields, 1)]
    markers = ' '.join(f'[{entry["number"]}]' for entry in citations)
    result = primary_findings.deliver(question, [patient], route, {}, None, f'{heading} {markers}',
        [primary_findings.table('Original FHIR evidence', ('record_id','source_id','field','value'), source_rows)],
        'Read the original FHIR field values in the selected chart.', unmet=missing)
    result['answer']['sources'] = [rid]
    result['record_citations'] = {'findings': [{'finding': heading, 'citations': list(range(1, len(citations) + 1))}],
                                  'sources': citations}
    if administration:
        interpretation = ADMINISTRATION_MEANING.get(status, 'The recorded status does not confirm a completed dose.')
        result['answer']['headline'] += ' ' + interpretation
        healthcare_learning.record_application(result, 'research-fhir-medication-events',
                                                'Used the original administration status to assess completion.')
    elif kind == 'ServiceRequest' and RESULT_REQUEST.search(wording):
        _linked_reports(result, patient, reference)
    if result['answer']['status'] == 'answered':
        answer_release.bind_computation(question, result, route, [patient])
    else:
        result['planner_receipt'].pop('verified_output', None)
    trace.append({'component': route, 'record_id': rid, 'outcome': 'verified'})
    return result


def _linked_reports(result, patient, request_reference):
    """Use original report-to-order references for result questions."""
    sql = """SELECT r.record_id,r.event_date,json_extract(r.payload,'$.source_fhir_reference') source_id,
                    json_extract(r.payload,'$.source_fhir_status') status,
                    json_extract(r.payload,'$.conclusion') conclusion
             FROM record r WHERE r.patient_id=:patient AND r.stream='diagnostic_test_reports'
               AND EXISTS (SELECT 1 FROM json_each(r.payload,'$.source_fhir_links.basedOn') j WHERE j.value=:order)
             ORDER BY r.event_date,r.record_id LIMIT 101"""
    params = {'patient': patient, 'order': request_reference}
    with closing(store.connect(cohort=[patient])) as db:
        rows = primary_findings.read(db, sql, params, [patient])
    answer = result['answer']
    if len(rows) > 100:
        answer['status'] = 'partial'
        answer['missing'] = ['More than 100 linked reports matched. Narrow the report scope to review the results.']
        return
    healthcare_learning.record_application(result, 'research-fhir-service-request-result',
                                            'Checked the status of reports explicitly linked to the original order.')
    if not rows:
        answer['headline'] += ' The received chart has no linked diagnostic report for this order. A final result is not confirmed.'
        return
    citations = result['record_citations']
    for rid, day, source, status, conclusion in rows:
        status = status or 'unspecified'
        evidence = [('source_fhir_status', status)]
        # Unset status cannot be presented as a literal field value. Cite the
        # exact source identity when the record lacks a status.
        if status == 'unspecified':
            evidence = [('source_fhir_reference', source or rid)]
        if conclusion:
            evidence.append(('conclusion', conclusion))
        numbers = []
        for field, value in evidence:
            n = len(citations['sources']) + 1
            numbers.append(n)
            citations['sources'].append({'number': n, 'record_id': rid, 'source_id': source or rid, 'date': day,
                                         'title': 'Linked diagnostic report', 'field': field, 'excerpt': value})
        finding = f'The linked diagnostic report {source or rid} has recorded status {status}.'
        if status in ('final', 'amended', 'corrected', 'appended') and conclusion:
            finding += f' Original conclusion: “{conclusion}”'
        citations['findings'].append({'finding': finding, 'citations': numbers})
        answer['headline'] += ' ' + finding + ' ' + ' '.join(f'[{n}]' for n in numbers)
        answer['sources'].append(rid)
    if not any(status in ('final', 'amended', 'corrected', 'appended') for _, _, _, status, _ in rows):
        answer['headline'] += ' These reports do not confirm a final result.'
    answer['evidence_tables'].append(primary_findings.table('Linked original diagnostic reports',
        ('Record ID', 'Date', 'Original source', 'Status'), (row[:4] for row in rows)))


def immunization_inventory(question, patient, trace):
    """Return received immunization records and their dates without interpretation."""
    if not (re.search(r'\b(?:immunization|vaccination) records?\b', question, re.I)
            and primary_findings.covers(question, 'received chart contain record records immunization vaccination '
                  'count list exact original date dates documented cite reference source vaccine vaccines')):
        return None
    sql = """SELECT record_id,coalesce(json_extract(payload,'$.source_fhir_reference'),record_id) AS source_id,
             json_extract(payload,'$.vaccine') AS vaccine, event_date,
             json_extract(payload,'$.administration_status') AS recorded_status
             FROM record WHERE patient_id=:patient AND stream='immunizations'
             ORDER BY event_date,record_id LIMIT 201"""
    parameters = {'patient': patient}
    with closing(store.connect(cohort=[patient])) as db:
        cursor = db.execute(sql, parameters)
        columns = [field[0] for field in cursor.description]
        rows = cursor.fetchall()
    if len(rows) > 200:
        return None
    ask_context.query_result(sql, parameters, columns, [list(row) for row in rows], [patient])
    route = 'original_immunization_inventory'
    headline = f'The received chart contains {len(rows)} immunization {"record" if len(rows) == 1 else "records"}.'
    if dated := [date for _, _, _, date, _ in rows if date]:
        headline += ' Recorded dates: ' + ', '.join(dated) + '.'
    undated = sum(date is None for _, _, _, date, _ in rows)
    if undated:
        headline += f' {undated} of those records lack an event date.'
    trace.append({'component': route, 'record_ids': [row[0] for row in rows], 'outcome': 'verified'})
    result = primary_findings.deliver(question, [patient], route, None, None, headline,
        [primary_findings.table('Original immunization records', columns, rows)],
        'Counted and listed the immunization records in the selected chart.')
    result['answer']['sources'] = [row[0] for row in rows]
    if chart_citations.requested(question):
        result['record_citations'] = {'sources': [
            {'number': number, 'record_id': rid, 'source_id': source, 'date': date, 'title': vaccine or 'Immunization',
             'field': 'event_date', 'excerpt': date}
            for number, (rid, source, vaccine, date, _) in enumerate(rows, 1) if date],
            'findings': [{'finding': headline, 'citations': [n for n, row in enumerate(rows, 1) if row[3]]}]}
    return result


def answer(question,patient,trace):
    if FHIR_REFERENCE.search(question) and chart_citations.requested(question):
        return received_fhir_resource(question, patient, trace)
    inventory = immunization_inventory(question, patient, trace)
    if inventory is not None:
        return inventory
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
