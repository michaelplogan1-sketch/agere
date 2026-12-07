"""Bound original fields and within-day collisions on a physically isolated patient chart."""
import re

from . import chart_packets

def source_reads(question, columns):
    record = set(columns.get('record', ()))
    measurement = set(columns.get('measurement', ()))
    if not {'patient_id','record_id','payload','event_date'} <= record:
        return []
    q = question.casefold()
    concepts = set(chart_packets.measurements(q))
    if re.search(r'\bblood pressure\b|\bbp\b', q):
        concepts.update(('systolic_bp','diastolic_bp'))
    if re.search(r'\b(?:bmi|body mass index)\b',q):
        concepts.update(('height','weight'))
    if re.search(r'\bweigh(?:t|ts|ed|ing|-ins?)?\b',q):
        concepts.add('weight')
    # The compiler supplies identifiers. No question text enters SQL.
    marks = ','.join("'"+c+"'" for c in sorted(concepts) if re.fullmatch(r'[a-z][a-z0-9_]*',c))
    reads = []
    if marks and {'patient_id','record_id','concept','event_date','value','unit'} <= measurement:
        if re.search(r'\b(?:high|low|abnormal|normal|range|ranges|flagged|flags?|interpretation)\b',q):
            sql = """WITH relevant AS (
                SELECT DISTINCT r.record_id,r.event_date,r.payload FROM record r JOIN measurement m
                  ON m.patient_id=r.patient_id AND m.record_id=r.record_id
                WHERE m.concept IN ("""+marks+""") AND json_valid(r.payload)
                    AND json_extract(r.payload,'$.resourceType')='Observation'),
                elements AS (
                SELECT record_id,event_date,'observation' AS field_level,payload AS element FROM relevant
                UNION ALL SELECT r.record_id,r.event_date,'component',c.value FROM relevant r
                    JOIN json_each(r.payload,'$.component') c WHERE c.type='object')
                SELECT record_id,event_date,field_level,
                  coalesce(json_extract(element,'$.code.text'),json_extract(element,'$.code.coding[0].display')) AS recorded_label,
                  json_extract(element,'$.valueQuantity.value') AS recorded_value,
                  json_extract(element,'$.valueQuantity.unit') AS recorded_unit,
                  json_extract(element,'$.interpretation') AS recorded_interpretation,
                  json_extract(element,'$.referenceRange') AS recorded_reference_range
                FROM elements WHERE json_array_length(element,'$.interpretation')>0
                   OR json_array_length(element,'$.referenceRange')>0
                ORDER BY event_date,record_id,field_level,recorded_label"""
            reads.append(('Original observation and component labels, interpretations and reference ranges on the selected measurement records',sql))
        if re.search(r'\b(?:change|changed|consecutive|in a row|between|bmi|body mass index|closest|close together|trend)\b',q):
            sql = """SELECT concept,event_date,unit,count(*) AS recorded_rows, count(DISTINCT value) AS distinct_values,
                    group_concat(DISTINCT value) AS different_values_on_this_date
                FROM measurement WHERE concept IN ("""+marks+""") AND event_date IS NOT NULL
                AND typeof(value) IN ('integer','real') GROUP BY concept,event_date,unit
                HAVING count(DISTINCT value)>1 ORDER BY concept,event_date,unit"""
            reads.append(('Dates with conflicting numeric values for the same measurement and unit. Consult original timestamps before selecting one or reporting a consecutive change.',sql))
    if (re.search(r'\b(?:visits?|encounters?)\b', q) and (concepts or 'vital' in q)
            and {'record_id','patient_id','name','concept','result_status','event_date'} <= measurement):
        reads.append(('Recorded encounter references and observation dates. A reference shared by readings is a source link. '
                      'Without a matching Encounter resource, actual visits and their co-occurrence counts are undetermined.',
            """WITH encounters AS (
                   SELECT DISTINCT patient_id, 'Encounter/' || json_extract(payload,'$.id') AS reference
                   FROM record WHERE json_valid(payload) AND json_extract(payload,'$.resourceType')='Encounter'),
               observations AS (
                   SELECT r.patient_id,r.record_id,nullif(trim(json_extract(r.payload,'$.encounter.reference')),'') AS reference
                   FROM record r WHERE json_valid(r.payload) AND json_extract(r.payload,'$.resourceType')='Observation')
               SELECT o.reference AS visit_reference, count(DISTINCT e.reference) AS resolved_encounter_resources,
                      m.name AS recorded_measurement,m.concept,m.result_status,
                      count(*) AS measurement_rows,count(DISTINCT m.event_date) AS distinct_measurement_days,
                      min(m.event_date) AS first_day,max(m.event_date) AS last_day
               FROM measurement m JOIN observations o ON o.patient_id=m.patient_id AND o.record_id=m.record_id
               LEFT JOIN encounters e ON e.patient_id=o.patient_id AND (o.reference=e.reference OR
                   substr(o.reference,-length(e.reference)-1)='/' || e.reference)
               GROUP BY visit_reference,m.name,m.concept,m.result_status
               ORDER BY visit_reference,m.name,m.result_status"""))
    if re.search(r'\b(?:orders?|prescriptions?|medications?|medicines?|directions|dosage)\b',q) and re.search(
            r'\b(?:status|replac\w*|stopp\w*|discontinu\w*|chang\w*|directions|updated)\b',q):
        reads.append(('Original medication order state and its recorded reason, update time and predecessor link. '
                      'A stop reason and a documented replacement are distinct facts.',
            """SELECT record_id,event_date AS order_day,
                      coalesce(json_extract(payload,'$.medicationCodeableConcept.text'),
                               json_extract(payload,'$.medicationCodeableConcept.coding[0].display'),
                               json_extract(payload,'$.medicationReference.display')) AS medicine,
                      json_extract(payload,'$.status') AS order_status,json_extract(payload,'$.statusReason') AS recorded_status_reason,
                      json_extract(payload,'$.priorPrescription.reference') AS prior_order_reference,
                      json_extract(payload,'$.meta.lastUpdated') AS native_last_updated,
                      json_extract(payload,'$.dosageInstruction') AS original_directions
               FROM record WHERE json_valid(payload) AND json_extract(payload,'$.resourceType')='MedicationRequest'
               ORDER BY event_date,record_id"""))
    if (marks and {'concept','event_date','unit','value','result_current'} <= measurement
            and re.search(r'within (?:the |each |a )?day|same[- ]day|per[- ]day|daily',q)
            and re.search(r'var(?:y|ied|iation)|spread|range|highest.{0,20}lowest',q)
            and not re.search(r'\b(?:since|between|until|before|after|last (?:year|month|week)|(?:19|20)\d{2})\b',q)):
        reads.append(('Recorded within-day variation across this chart, including unusual values. All ties are retained. '
                      'Range uses every current numeric value of the same measure and unit.',
            """WITH daily AS (
                 SELECT concept,unit,event_date,COUNT(*) AS readings,COUNT(DISTINCT value) AS distinct_values,
                        MIN(value) AS lowest,MAX(value) AS highest,MAX(value)-MIN(value) AS spread
                 FROM measurement WHERE concept IN ("""+marks+""") AND result_current=1 AND event_date IS NOT NULL
                   AND typeof(value) IN ('real','integer') GROUP BY concept,unit,event_date),
               ranked AS (SELECT *,COUNT(*) OVER (PARTITION BY concept,unit) AS days_with_measurement,
                      SUM(distinct_values>1) OVER (PARTITION BY concept,unit) AS days_with_distinct_repeats,
                      DENSE_RANK() OVER (PARTITION BY concept,unit ORDER BY spread DESC) AS recorded_rank FROM daily)
               SELECT * FROM ranked WHERE recorded_rank=1 ORDER BY concept,unit,event_date"""))
    if (re.search(r'\b(?:medicines?|medications?|prescriptions?|orders?)\b',q)
            and re.search(r'\b(?:each|all|every|directions?|routes?|as.needed|order days?)\b',q)
            and {'recorded_date','available_date'}<=record):
        reads.append(('All original medication order entries, their status, clocks and written directions. '
                      'Report entered-in-error records separately from genuine orders and current therapy.',
            """SELECT record_id,event_date AS order_day,recorded_date,available_date,
                    cast(julianday(available_date)-julianday(event_date) as integer) AS days_to_snapshot_availability,
                    cast(julianday(recorded_date)-julianday(event_date) as integer) AS days_to_source_recorded_date,
                    json_extract(payload,'$.status') AS source_status,
                    coalesce(json_extract(payload,'$.medicationCodeableConcept.text'),
                             json_extract(payload,'$.medicationReference.display')) AS recorded_medicine,
                    json_extract(payload,'$.dosageInstruction') AS original_directions
               FROM record WHERE json_valid(payload) AND json_extract(payload,'$.resourceType')='MedicationRequest'
               ORDER BY event_date,record_id"""))
    if asks_order_availability(q) and {'recorded_date','available_date'} <= record:
        reads.append(('Order dates and elapsed days in this chart snapshot. The source record date and snapshot availability date measure different events; neither establishes when a person saw an order.',
            """SELECT event_date AS order_date,recorded_date AS source_record_date,available_date AS snapshot_available_date,
                      CAST(julianday(recorded_date)-julianday(event_date) AS INTEGER) AS days_to_source_record,
                      CAST(julianday(available_date)-julianday(event_date) AS INTEGER) AS days_to_available_snapshot,
                      count(*) AS source_entries
               FROM record WHERE json_valid(payload) AND json_extract(payload,'$.resourceType')='MedicationRequest'
               GROUP BY event_date,recorded_date,available_date ORDER BY event_date,recorded_date,available_date"""))
    if re.search(r'\b(?:refills?|quantity|dispense instructions|repeats)\b',q):
        reads.append(('Original prescription dispensing authorization. Authorized repeats and quantities do not establish a dispensing or pickup.',
            """SELECT record_id,event_date,json_extract(payload,'$.medicationCodeableConcept.text') AS medication,
                json_extract(payload,'$.dispenseRequest.numberOfRepeatsAllowed') AS authorized_repeats,
                json_extract(payload,'$.dispenseRequest.quantity.value') AS authorized_quantity,
                json_extract(payload,'$.dispenseRequest.quantity.unit') AS authorized_unit
                FROM record WHERE json_valid(payload) AND json_extract(payload,'$.resourceType')='MedicationRequest'
                ORDER BY event_date,record_id"""))
    return reads


def asks_order_availability(question):
    return (re.search(r'\b(?:orders?|prescriptions?|medicines?|medications?)\b',question,re.I)
            and re.search(r'\b(?:appear(?:ed)?|show(?:ed)? up|became available|become available|availability|enter(?:ed)? (?:the|my) chart)\b',question,re.I))


def positional_readings(question, catalog):
    """Keep original positioned measurements visible when the source left their mapped concept empty."""
    requested = []
    if re.search(r'\bblood pressure\b|\bbp\b|\b(?:systolic|diastolic)\b',question,re.I):
        requested.extend(['systolic blood pressure','diastolic blood pressure'])
    if re.search(r'\b(?:pulse|heart rate)\b',question,re.I):
        requested.extend(['pulse','heart rate'])
    if not requested:
        return None
    fields = set(catalog['columns'].get('measurement',[]))
    needed={'name','record_id','patient_id','event_date','event_time','value','unit','concept','result_status'}
    if not needed <= fields:
        return None
    pattern=r'(?:'+ '|'.join(re.escape(s) for s in requested) +r')(?: (?:sitting|standing|supine|seated|lying))?'
    labels=sorted({label for _,label,_,_,_ in catalog['labels']['rows']
                   if isinstance(label,str) and re.fullmatch(pattern,label,re.I)})
    # Use only observed labels. Repeating large native series already mapped under a
    # canonical concept would spend tokens without supplying additional evidence.
    if not any(re.search(r'\b(?:sitting|standing|supine|seated|lying)\b',s,re.I) for s in labels):
        return None
    literal=','.join("'"+s.replace("'","''")+"'" for s in labels)
    return ('Original position-specific measurements with no mapped concept. For a broad measurement question, '
            'include these rows under the same requested dates, status, unit and patient. Preserve explicit position restrictions.',
            'SELECT event_date,event_time,record_id,name,concept AS original_concept,result_status,value,unit '
            'FROM measurement WHERE concept IS NULL AND name IN ('+literal+') ORDER BY event_date,event_time,record_id,name')
