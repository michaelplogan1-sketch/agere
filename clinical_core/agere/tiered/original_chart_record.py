"""Read a scalar value or order status from one explicitly named original chart resource."""
from contextlib import closing
import json
import math
import re
from decimal import Decimal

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
TYPED_REFERENCE = re.compile(r'(?<![\w./-])[A-Z][A-Za-z]{2,}/[A-Za-z0-9](?:[A-Za-z0-9.-]{0,62}[A-Za-z0-9])?(?![\w/-]|\.[\w.-])')
ADMIN_FIELDS = re.compile(r'\b(?:status|state|time|timing|clock|timestamp|reason|why|giv(?:en|e)|administrations?|delivered|completed|held|stopped|administered|performed|occurred)\b', re.I)
ORDER_LINK = re.compile(r'\b(?:medication (?:request|order)|order (?:reference|directions|instructions|status)|(?:linked|related) (?:order|request)|prescrib(?:ed|e))\b', re.I)
STATUS_REASON = re.compile(r'\b(?:reason|why)\b', re.I)
DOSE_ACTION = re.compile(r'^\s*(?:please\s+)?(?:give|administer|prescribe|order|stop)\s+(?:the\s+|a\s+|another\s+)?(?:\w+\s+){0,2}(?:dose|medication|drug)\b', re.I)
OBS_VALUE = re.compile(r'\b(?:values?|numbers?|units?|readings?|measurements?|higher|lower|increase\w*|decrease\w*|larger|smaller|difference|change\w*)\b', re.I)
OBS_COMPARE = re.compile(r'\b(?:compar\w*|higher|lower|increase\w*|decrease\w*|larger|smaller|rose|fell|rise|fall|difference|change\w*|same)\b', re.I)
REPORT_FIELDS = re.compile(r'\b(?:status|state|time|clock|timestamp|issued|conclusion|findings?|result|final|version|impression)\b', re.I)
DRUG = r'(?P<drug>[a-z][a-z0-9.-]*(?: [a-z0-9][a-z0-9.%-]*){0,6})'
ORDER_DAY = r'(?:dated|on|from) (?P<day>20\d{2}-\d{2}-\d{2})'
ORDER_STATUS_READ = re.compile(rf'(?:what (?:was|is) the (?:recorded )?status of|give the (?:recorded )?status of|'
    rf'tell me the (?:recorded )?status of) the {DRUG} (?:medication )?order {ORDER_DAY}',re.I)
ORDER_USE_READ = re.compile(rf'(?:does|can) the {DRUG} (?:medication )?order {ORDER_DAY} (?:by itself |alone )?'
    r'(?:tell (?:us|me)|show|establish|prove|confirm) (?:that the patient (?:took|swallowed) (?:it|that dose|the dose)|'
    r'(?:the (?:exact )?time|exactly when|when|whether) the patient (?:took|swallowed) (?:it|that dose|the dose))',re.I)
ORDER_USE_FOLLOWUP = re.compile(r'(?:does|can) (?:that|the) order (?:by itself |alone )?(?:establish|show|confirm|prove) '
    r'(?:that|whether) the patient (?:took|swallowed) (?:it|that dose|the dose)',re.I)
DRUG_PRESENTATION = re.compile(r'\s+\d+(?:\.\d+)?\s*(?:mg|mcg|g|ml|units?|%)\b(?: [a-z-]+){0,4}',re.I)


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


def received_fhir_resource(question, patient, trace, *, linked_order=False, report_version=False, named=False):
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
        return _unresolved_named(question, patient, trace, reference, rows) if named else None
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
    terms = ('medication administration administered timestamp timing final drug given dose confirm confirms establish '
             'completed completion still in progress performed shows show' if administration else
             'diagnostic report radiology radiograph x ray imaging study order request specimen '
             'final conclusion impression issued published examination effective collection collected '
             'establish establishes confirms confirm result results linked attached associated have')
    # A user can describe an airway specimen culture at the broader respiratory level.
    if kind == 'ServiceRequest' and RESULT_REQUEST.search(wording) and re.search(
            r'\b(?:endotracheal|tracheal) aspirate\b.*\bculture\b', label or '', re.I):
        terms += ' respiratory'
    source_words = re.findall(r'[a-z]+', f'{label or ""} {conclusion or ""}'.lower())
    if not named and not primary_findings.covers(wording, ' '.join((common, terms, *source_words))):
        return None
    if not named and (not status or (administration and not label)):
        return None
    if not named and kind == 'DiagnosticReport' and not conclusion and not re.search(r'\b(?:status|issued|time|date)\b', wording, re.I):
        return None
    values = [(label_field, label), ('source_fhir_status', status), ('source_fhir_event_time', event),
              ('source_fhir_issued_time', issued), ('conclusion', conclusion)]
    heading = f'{label or kind} was recorded as {status}.' if status else f'The received {label or kind} record does not state a status.'
    if administration and named and STATUS_REASON.search(wording):
        reason = item.get('source_fhir_status_reason')
        if reason:
            values.append(('source_fhir_status_reason', reason))
            heading += f' Documented status reason: {reason}.'
        else:
            heading += ' The available fields do not document a reason for this status.'
    if kind == 'DiagnosticReport' and named and report_version:
        version = item.get('source_fhir_version')
        if version:
            values.append(('source_fhir_version', version))
            heading += f' Version {version} is displayed in the received record.'
        else:
            heading += ' The received report does not state a version identifier.'
    fields = [(field, value) for field, value in values if value is not None] or [('source_fhir_reference',reference)]
    if event:
        clock = {'MedicationAdministration': ('Administration time' if status == 'completed' else 'Recorded effective time'),
                 'DiagnosticReport': 'Effective time',
                 'ImagingStudy': 'Study started', 'ServiceRequest': 'Order authored', 'Specimen': 'Specimen collected'}[kind]
        heading += f' {clock}: {event}.'
    if issued:
        clock = 'Received' if kind == 'Specimen' else 'Issued'
        heading += f' {clock}: {issued}.'
    if conclusion:
        heading += f' Original conclusion: “{conclusion}”'
    elif kind == 'DiagnosticReport' and named and re.search(r'\b(?:conclusion|findings?|impression)\b', wording, re.I):
        heading += ' The received report does not state a conclusion.'
    missing = []
    if administration and not event and re.search(r'\b(?:when|time|timing|timestamp|date)\b', wording, re.I):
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
        if linked_order:
            _linked_medication_order(result, patient, item)
    elif kind == 'ServiceRequest' and (RESULT_REQUEST.search(wording) or (named and re.search(r'\b(?:report|findings?|conclusion|impression)\b',wording,re.I))):
        _linked_reports(result, patient, reference, version=report_version)
    if result['answer']['status'] == 'answered':
        answer_release.bind_computation(question, result, route, [patient])
    else:
        result['planner_receipt'].pop('verified_output', None)
    trace.append({'component': route, 'record_id': rid, 'outcome': 'verified'})
    return result


def _unresolved_named(question, patient, trace, reference, rows):
    text = (f'More than one record in the selected chart matches {reference}. Which date or version should I use?'
            if rows else f'I could not verify {reference} in the selected chart and requested date scope.')
    route = 'original_fhir_record'
    trace.append({'component': route, 'source_id': reference, 'outcome': 'unverified'})
    return primary_findings.deliver(question, [patient], route, {}, None, text, [],
        'Looked for the exact source identifier in the selected patient chart.', unmet=[text])


def named_observations(question, patient, trace, references, wording):
    if not OBS_VALUE.search(wording) or not primary_findings.covers(wording,
            NUMERIC_SCOPE + ' pull read return report compare paired both lab labs test tests observations results '
            'numbers values readings measurements units higher lower increase increased decrease decreased '
            'larger smaller rose fell rise fall same unchanged differ difference changed change second two '
            'matching respective source original identifier identifiers records amounts look directly tell'):
        return None
    dates, _ = bound_evidence.dates_in(wording)
    if len(dates) > 1 or (len(references) == 1 and OBS_COMPARE.search(wording)):
        return None
    operation = 'original_observation_value'
    sql = f"""SELECT record_id,event_date,payload FROM record
              WHERE patient_id=:patient AND stream='labs' AND ({OBSERVATION_ID})=:reference
                AND (:day IS NULL OR event_date=:day) LIMIT 2"""
    items, evidence, findings, lines, missing = [], [], [], [], []
    with closing(store.connect(cohort=[patient])) as db:
        for ref in references:
            rows = primary_findings.read(db, sql, {'patient':patient, 'reference':ref, 'day':next(iter(dates), None)}, [patient])
            if len(rows) != 1:
                missing.append(f'A unique record for {ref} could not be verified in the selected chart and date scope.')
                continue
            rid, day, body = rows[0]
            item = json.loads(body)
            quantity = item.get('valueQuantity') or {}
            value_field = 'value' if item.get('value') is not None else 'valueQuantity.value'
            unit_field = 'unit' if item.get('unit') else 'valueQuantity.unit' if quantity.get('unit') else 'valueQuantity.code'
            value = item.get('value', quantity.get('value'))
            unit = item.get('unit') or quantity.get('unit') or quantity.get('code')
            label = item.get('name') or item.get('test') or (item.get('code') or {}).get('text')
            if (type(value) not in (float,int) or not math.isfinite(value) or not isinstance(unit,str) or not unit.strip()
                    or item.get('value_censor') or quantity.get('comparator')):
                missing.append(f'{ref} does not provide an exact numeric value with verified units in the received fields.')
                continue
            items.append((rid, value, unit, item.get('loinc') or label))
            first = len(evidence) + 1
            for field, val in ((value_field,value),(unit_field,unit)):
                evidence.append({'number':len(evidence)+1, 'record_id':rid, 'source_id':ref, 'date':day,
                                 'title':label or 'Observation', 'field':field, 'excerpt':str(val)})
            finding = f'{ref} records {value} {unit}' + (f' on {day}.' if day else '.')
            findings.append({'finding':finding, 'citations':[first,first+1]})
            lines.append(f'{finding} [{first}] [{first+1}]')
    if len(references) == 2 and OBS_COMPARE.search(wording):
        if len(items) == 2 and items[0][2:] == items[1][2:] and items[0][3]:
            delta = Decimal(str(items[1][1])) - Decimal(str(items[0][1]))
            direction = 'increased' if delta > 0 else 'decreased' if delta < 0 else 'was unchanged'
            lines.append(f'The second named value {direction}' + (f' by {abs(delta):f} {items[0][2]}.' if delta else '.'))
        else:
            missing.append('A numeric change requires two verified results for the same test with matching units.')
    tables = [primary_findings.table('Original observations', ('Record ID','Original source','Field','Value'),
              ((e['record_id'],e['source_id'],e['field'],e['excerpt']) for e in evidence))] if evidence else []
    result = primary_findings.deliver(question,[patient],operation,{},None,' '.join([*lines,*missing]),tables,
        'Read original observation values and units from the selected patient chart.',unmet=missing)
    result['answer']['sources'] = [r[0] for r in items]
    if evidence:
        result['record_citations'] = {'findings':findings,'sources':evidence}
    trace.append({'component':operation, 'record_ids':result['answer']['sources'], 'outcome':'partial' if missing else 'verified'})
    return result


def named_record(question, patient, trace):
    references = list(dict.fromkeys(TYPED_REFERENCE.findall(question)))
    if not references:
        return None
    wording = TYPED_REFERENCE.sub('',question)
    if all(ref.startswith('Observation/') for ref in references) and len(references) <= 2:
        return named_observations(question, patient, trace, references, wording)
    if len(references) != 1 or not FHIR_REFERENCE.fullmatch(references[0]) or TEMPORAL.search(wording):
        return None
    kind = references[0].split('/')[0]
    if kind == 'MedicationAdministration':
        linked_order = bool(ORDER_LINK.search(wording))
        if DOSE_ACTION.search(wording) or not (ADMIN_FIELDS.search(wording) or linked_order) or not primary_findings.covers(wording,
                'read locate pull cite exact original chart record entry source named matching medication administration '
                'administered effective actual final status state time timing clock timestamp recorded documented filed '
                'event happened occur occurred stopped paused held interrupted ended finished completed performed treated '
                'delivered delivery given dose drug MAR tally count mark consider eligible audit completion confirms '
                'confirm indicate indicates evidence support supports rule out completed completion counted lookup list '
                'reason why cause give report listed field said specifies specify check retrieve verify request linked links '
                'link reference order instructions instruction directions ordered prescribed plan planned '
                'resolve follow trace separate distinguish versus vs context due missing look directly tell well '
                'document documents documentation explanation explains explain describes describe include included resource whether '
                'state stated states return provide identify'):
            return None
        return received_fhir_resource(question, patient, trace, named=True, linked_order=linked_order)
    if (kind=='ServiceRequest' and re.search(r'\bjust an order\b',wording,re.I)
            and RESULT_REQUEST.search(wording)):
        with closing(store.connect(cohort=[patient])) as db:
            labels=db.execute("""SELECT json_extract(payload,'$.name') FROM record
                WHERE patient_id=:patient AND json_extract(payload,'$.source_fhir_reference')=:reference LIMIT 2""",
                {'patient':patient,'reference':references[0]}).fetchall()
        label=labels[0][0] if len(labels)==1 else None
        if label and primary_findings.covers(wording,
                'actual result can give patient just order source linked attached cite '+label):
            return received_fhir_resource(question,patient,trace,named=True)
    if not REPORT_FIELDS.search(wording) or not primary_findings.covers(wording,
            'read locate pull cite exact original chart record entry source named matching status state time clock timestamp '
            'issued effective authored published collected report diagnostic linked tied associated link attached order request '
            'result results final finality preliminary findings finding conclusion impression stated explicitly display displayed '
            'version shown available confirms confirmed confirm follow reported posted reached contain contains show '
            'filed identify include exists recorded documented fields extract received check return report verbatim look directly tell current'):
        return None
    return received_fhir_resource(question, patient, trace, named=True, report_version=bool(re.search(r'\bversion\b',wording,re.I)))


def _append_linked_finding(result, rid, day, source, title, evidence, finding):
    citations = result['record_citations']
    numbers = []
    for field, value in evidence:
        n = len(citations['sources']) + 1
        numbers.append(n)
        citations['sources'].append({'number': n, 'record_id': rid, 'source_id': source or rid, 'date': day,
                                     'title': title, 'field': field, 'excerpt': str(value)})
    citations['findings'].append({'finding': finding, 'citations': numbers})
    result['answer']['headline'] += ' ' + finding + ' ' + ' '.join(f'[{n}]' for n in numbers)
    result['answer']['sources'].append(rid)


def _linked_medication_order(result, patient, administration):
    refs = (administration.get('source_fhir_links') or {}).get('request', [])
    if not refs:
        result['answer']['headline'] += ' The received administration has no linked medication request. The planned order is unverified.'
        return
    if len(refs) != 1 or not re.fullmatch(r'MedicationRequest/[A-Za-z0-9.-]{1,64}', refs[0]):
        result['answer']['headline'] += ' The administration does not identify one resolvable medication request in this chart.'
        return
    source, = refs
    sql = f"""SELECT record_id,event_date,payload FROM record WHERE patient_id=:patient
              AND stream='medication_orders' AND ({ORDER_ID})=:order LIMIT 2"""
    with closing(store.connect(cohort=[patient])) as db:
        rows = primary_findings.read(db, sql, {'patient': patient, 'order': source}, [patient])
    if len(rows) != 1:
        result['answer']['headline'] += f' The administration references {source}. Its order details are unverified in the received chart.'
        return
    rid, day, body = rows[0]
    item = json.loads(body)
    fields = [(field, item[field]) for field in ('order_status', 'order_class', 'sig', 'start_time')
              if isinstance(item.get(field), str) and item[field].strip()]
    if not fields:
        result['answer']['headline'] += f' The administration references {source}. The received order fields do not establish the planned details.'
        return
    pieces = dict(fields)
    finding = f'The originally linked medication request {source} records {pieces.get("order_class", "a request")}.'
    if 'order_status' in pieces:
        finding += f' Order status: {pieces["order_status"]}.'
    if 'sig' in pieces:
        finding += f' Ordered directions: “{pieces["sig"]}”'
    if 'start_time' in pieces:
        finding += f' Order authored: {pieces["start_time"]}.'
    finding += ' These fields document the plan separately from the administration event.'
    result['answer']['evidence_tables'].append(primary_findings.table('Linked original medication request',
        ('Record ID', 'Original source', 'Field', 'Value'), ((rid,source,field,value) for field,value in fields)))
    _append_linked_finding(result,rid,day,source,'Linked medication request',fields,finding)


def _linked_reports(result, patient, request_reference, *, version=False):
    """Use original report-to-order references for result questions."""
    sql = """SELECT r.record_id,r.event_date,json_extract(r.payload,'$.source_fhir_reference') source_id,
                    json_extract(r.payload,'$.source_fhir_status') status,
                    json_extract(r.payload,'$.conclusion') conclusion,
                    json_extract(r.payload,'$.source_fhir_version') source_version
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
    for rid, day, source, status, conclusion, source_version in rows:
        status = status or 'unspecified'
        evidence = [('source_fhir_status', status)]
        # Unset status cannot be presented as a literal field value. Cite the
        # exact source identity when the record lacks a status.
        if status == 'unspecified':
            evidence = [('source_fhir_reference', source or rid)]
        if conclusion:
            evidence.append(('conclusion', conclusion))
        finding = f'The linked diagnostic report {source or rid} has recorded status {status}.'
        if version:
            if source_version:
                evidence.append(('source_fhir_version', source_version))
                finding += f' Version {source_version} is displayed in the received record.'
            else:
                finding += ' The received report does not record a version identifier.'
        if status in ('final', 'amended', 'corrected', 'appended') and conclusion:
            finding += f' Original conclusion: “{conclusion}”'
        _append_linked_finding(result,rid,day,source,'Linked diagnostic report',evidence,finding)
    if version:
        answer['headline'] += ' The received records establish the displayed report state. Full version history is unverified.'
    if not any(status in ('final', 'amended', 'corrected', 'appended') for _, _, _, status, _, _ in rows):
        answer['headline'] += ' These reports do not confirm a final result.'
    answer['evidence_tables'].append(primary_findings.table('Linked original diagnostic reports',
        ('Record ID', 'Date', 'Original source', 'Status'), (row[:4] for row in rows)))
    if version:
        answer['evidence_tables'].append(primary_findings.table('Received report versions',
            ('Record ID', 'Original source', 'Displayed source version'), ((row[0],row[2],row[5]) for row in rows)))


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


def dated_named_order(question, patient, trace):
    """A dated order is prescribing evidence, with its own identity and status."""
    from datetime import date

    wording=' '.join(question.split())
    parts=re.split(r'[.?!]\s+',wording.rstrip(' ?.!'))
    status=ORDER_STATUS_READ.fullmatch(parts[0])
    use=ORDER_USE_READ.fullmatch(parts[0])
    if (not (status or use) or len(parts)>2 or
            (len(parts)==2 and (not status or not ORDER_USE_FOLLOWUP.fullmatch(parts[1])))):
        return None
    match=status or use
    drug,day=match['drug'].casefold(),match['day']
    try:
        date.fromisoformat(day)
    except ValueError:
        return None
    sql='''SELECT record_id,drug_name,status FROM medication WHERE patient_id=:patient
           AND source_stream='medication_orders' AND event_date=:day
           AND (lower(trim(drug_name))=:drug OR lower(trim(drug_name)) LIKE :prefix) LIMIT 25'''
    params={'patient':patient,'day':day,'drug':drug,'prefix':drug+' %'}
    with closing(store.connect(cohort=[patient])) as db:
        if not db.execute("SELECT 1 FROM medication WHERE patient_id=? AND source_stream='medication_orders' LIMIT 1",(patient,)).fetchone():
            return None
        observed=primary_findings.read(db,sql,params,[patient])
    if len(observed)==25:
        return None
    records=[row for row in observed if row[1].strip().casefold()==drug or DRUG_PRESENTATION.fullmatch(row[1].strip()[len(drug):])]
    key='dated_named_medication_order'
    none='A unique order for that medication and date could not be established in the selected chart.'
    if len(records)!=1:
        return primary_findings.deliver(question,[patient],key,{},None,none,[],
            'Checked medication orders in the selected chart for the stated drug and date.',unmet=[none])
    rid,label,state=records[0]
    text=f'The {label} order dated {day} '+(f'has recorded status {state}.' if state else 'has no recorded order status.')
    if use or len(parts)==2:
        text+=' This order documents prescribing intent. The order does not establish that the patient swallowed a dose or when they took it.'
    table=primary_findings.table('Recorded medication order',('Record ID','Medication','Order date','Order status'),[(rid,label,day,state)])
    result=primary_findings.deliver(question,[patient],key,{},None,text,[table],
        'Read the exact dated order in the selected patient chart.')
    result['answer']['sources']=[rid]
    trace.append({'component':key,'record_id':rid,'outcome':'verified'})
    return result


def answer(question,patient,trace):
    direct = named_record(question, patient, trace)
    if direct is not None:
        return direct
    order = dated_named_order(question, patient, trace)
    if order is not None:
        return order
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
