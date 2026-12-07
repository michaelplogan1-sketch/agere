"""A queryable inventory of received fields inside an operator-registered one-patient file."""
import hashlib
import json
import os
from pathlib import Path
import re
from collections import defaultdict, Counter
from math import log1p

from .. import phi_route

FIELDS='chart_field'
PASSAGE=re.compile(r'(?:^|_)(?:text|body|message|note|comment|narrative|passage|quote|content)(?:$|_)',re.I)

def r4_metadata(db):
    if not db.execute("SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='meta'").fetchone():
        return {}
    meta=dict(db.execute("SELECT key,value FROM main.meta WHERE key IN ('coverage','version')"))
    return meta if meta.get('coverage') and meta.get('version') in ('epic-smart-patient-r4/1','r4-patient-snapshot/1') else {}


def scalar_name(key, parent_path):
    """An array value belongs to its named field, while fullkey retains its ordinal."""
    if not isinstance(key,int):
        return str(key or '')
    match=re.search(r'\.([A-Za-z_][\w-]*)(?:\[\d+\])*$',str(parent_path))
    return match[1] if match else str(key)

def registered_subject(db,cohort):
    if len(cohort or [])!=1 or phi_route.phi_flagged() or os.environ.get('AGERE_HOSTED')=='1':
        return
    location=os.environ.get('AGERE_GPT_WAREHOUSE_CONFIG')
    if not location:return
    cfg=json.loads(Path(location).read_text())
    if cfg.get('synthetic') is not True:return
    path=Path(next(r[2] for r in db.execute('pragma database_list') if r[1]=='main')).resolve()
    chart=cfg.get('synthetic_planner_charts',{}).get(str(path))
    if not chart or chart['patient']!=cohort[0]:return
    with path.open('rb') as stream:
        if hashlib.file_digest(stream,'sha256').hexdigest()!=chart['sha256']:return
    if db.execute('select patient_id from main.patient limit 2').fetchall()!=[(cohort[0],)]:return
    return True


def install(db,cohort):
    if not registered_subject(db,cohort):
        return
    # Read-only main database. Only scalar fields in this selected patient's received records enter the transient index.
    db.create_function('is_chart_passage',2,lambda key,v:int(isinstance(v,str) and (len(v)>200 or bool(PASSAGE.search(str(key))))),deterministic=True)
    db.create_function('chart_scalar_name',2,scalar_name,deterministic=True)
    db.execute('create temp table chart_subject(patient_id text primary key)')
    db.execute('insert into chart_subject values(?)',(cohort[0],))
    db.execute("""create temp table chart_field as select r.record_id,r.stream,r.event_date,
      j.fullkey as field_path,chart_scalar_name(j.key,j.path) as field_name,
      case when is_chart_passage(chart_scalar_name(j.key,j.path),j.atom) then null else j.atom end as value,
      is_chart_passage(chart_scalar_name(j.key,j.path),j.atom) as is_passage
      from main.record r join chart_subject s on s.patient_id=r.patient_id
      join json_tree(case when json_valid(r.payload) then r.payload else '{}' end) j
      where j.type not in ('array','object')""")
    db.execute('create index temp.chart_field_lookup on chart_field(stream,field_name,record_id)')
    # A read-only analyst can select several fields from one original record in a
    # single query. Only the scalar fields already admitted to this patient's index
    # are materialized here. Document passages remain on the dated note-reading path.
    db.execute("""CREATE TEMP TABLE chart_record AS
        WITH scalars AS (SELECT record_id,json_group_object(field_name,value) AS fields
            FROM chart_field WHERE is_passage=0 AND substr(field_name,1,1)<>'_'
            AND field_path IN ('$.'||field_name,'$.'||json_quote(field_name)) GROUP BY record_id)
        SELECT r.record_id,r.patient_id,r.stream,r.event_date,r.recorded_date,r.available_date,
               coalesce(s.fields,'{}') AS fields
        FROM main.record r JOIN chart_subject a USING(patient_id) LEFT JOIN scalars s USING(record_id)""")
    db.execute('CREATE INDEX temp.chart_record_date ON chart_record(stream,event_date,record_id)')

    # Project only structured FHIR result and prescription fields. Narrative notes
    # remain on the document-reader path. Keep each dosage line on its own row.
    if r4_metadata(db):
        db.execute("""CREATE TEMP TABLE chart_order_supply AS
            SELECT r.record_id,r.patient_id,r.event_date,
                   json_extract(r.payload,'$.dispenseRequest.quantity.value') AS ordered_quantity,
                   coalesce(json_extract(r.payload,'$.dispenseRequest.quantity.unit'),
                            json_extract(r.payload,'$.dispenseRequest.quantity.code')) AS quantity_unit,
                   json_extract(r.payload,'$.dispenseRequest.expectedSupplyDuration.value') AS supply_duration,
                   coalesce(json_extract(r.payload,'$.dispenseRequest.expectedSupplyDuration.unit'),
                            json_extract(r.payload,'$.dispenseRequest.expectedSupplyDuration.code')) AS duration_unit,
                   json_extract(r.payload,'$.dispenseRequest.numberOfRepeatsAllowed') AS refills_allowed
            FROM main.record r JOIN chart_subject s USING(patient_id)
            WHERE r.stream='prescriptions' AND json_valid(r.payload)
            AND json_extract(r.payload,'$.resourceType')='MedicationRequest'""")
        db.execute("""CREATE TEMP TABLE chart_order_directions AS
            SELECT r.record_id,r.patient_id,r.event_date,j.key AS line,
                   json_extract(j.value,'$.text') AS instructions,
                   CASE WHEN json_type(j.value,'$.timing.repeat.timeOfDay')='array'
                        THEN json_extract(j.value,'$.timing.repeat.timeOfDay') END AS times_of_day
            FROM main.record r JOIN chart_subject s USING(patient_id)
            JOIN json_each(r.payload,'$.dosageInstruction') j
            WHERE r.stream='prescriptions' AND json_extract(r.payload,'$.resourceType')='MedicationRequest'""")
    db.execute("""CREATE TEMP VIEW chart_record_link AS
        SELECT f.record_id AS source_record_id,f.stream AS source_stream,f.event_date AS source_date,
               f.field_name AS relationship,f.value AS target_record_id,
               t.record_id AS resolved_record_id,t.stream AS target_stream,t.event_date AS target_date
        FROM chart_field f LEFT JOIN chart_record t ON t.record_id=f.value
        WHERE f.is_passage=0 AND typeof(f.value)='text' AND length(trim(f.value))>0
        AND substr(f.field_name,-10)='_record_id' AND f.field_path IN ('$.'||f.field_name,'$.'||json_quote(f.field_name))""")
    db.execute("""CREATE TEMP VIEW chart_dispense_event AS
        SELECT record_id,event_date,json_extract(fields,'$.medication_order_record_id') AS order_record_id,
               json_extract(fields,'$.fill_id') AS fill_id,json_extract(fields,'$.medication_name') AS drug_as_written,
               json_extract(fields,'$.rxcui') AS rxcui,json_extract(fields,'$.payment_channel') AS payment_channel,json_extract(fields,'$.status') AS event_status
        FROM chart_record WHERE stream='pharmacy_dispenses'""")


def medication_transactions(question,db):
    """Expose original order relationships and completed pickups at their source grain."""
    from . import bound_evidence,store
    if not active(db):
        return []
    q=question.casefold()
    replacements = bool(re.search(r'\b(?:replac\w*|supersed\w*)',q) and re.search(r'\b(?:orders?|prescriptions?)\b',q))
    payments = bool(re.search(r'pharmac|dispens|pick.?up',q) and re.search(r'insurance|payment|cash|paid',q))
    recent = bool(re.search(r'pharmac|dispens|\bfill(?:ed|s)?\b|pick.?up', q)
                  and re.search(r'\b(?:last|latest|since|after|before|subsequent|ever)\b', q))
    if not (replacements or payments or recent):
        return []
    entries=[]
    if recent and db.execute("SELECT 1 FROM chart_record WHERE stream='pharmacy_dispenses' LIMIT 1").fetchone():
        sql = """WITH finished AS (
                SELECT *,dense_rank() OVER (PARTITION BY coalesce(nullif(rxcui,''),lower(drug_as_written))
                    ORDER BY event_date DESC) AS recency FROM chart_dispense_event
                WHERE lower(event_status)='dispensed' AND event_date IS NOT NULL)
            SELECT drug_as_written,rxcui,event_date AS actual_dispense_date,record_id AS dispense_record_id,
                   order_record_id AS linked_order_record_id FROM finished WHERE recency=1
            ORDER BY actual_dispense_date DESC,drug_as_written,dispense_record_id"""
        entries.append(('Latest completed pharmacy dispensing by drug in the available chart, including tied dates. '
                        'These are dispense event dates; a linked order date is not a fill date, and prepared or reversed rows do not establish a pickup.',sql))
    if replacements:
        sql="""SELECT n.record_id AS replacement_order,n.event_date AS order_date,json_extract(n.fields,'$.medication_name') AS drug_as_written,
          l.relationship,l.target_record_id AS earlier_order,o.event_date AS earlier_order_date,json_extract(o.fields,'$.medication_name') AS earlier_drug,
          COUNT(DISTINCT coalesce(d.fill_id,d.record_id)) AS linked_completed_dispensings,
          MIN(d.event_date) AS first_completed_dispensing,MAX(d.event_date) AS last_completed_dispensing
          FROM chart_record_link l JOIN chart_record n ON n.record_id=l.source_record_id
          LEFT JOIN chart_record o ON o.record_id=l.resolved_record_id AND o.stream='medication_orders'
          LEFT JOIN chart_dispense_event d ON d.order_record_id=n.record_id AND lower(d.event_status)='dispensed'
          WHERE l.source_stream='medication_orders' AND l.relationship='replaces_order_record_id'
          GROUP BY n.record_id,l.relationship,l.target_record_id ORDER BY n.event_date,n.record_id"""
        entries.append(('Received prescription orders that explicitly replace an earlier order, with completed pharmacy dispensings linked to the replacement.',sql))
    if payments:
        sql="""SELECT MIN(drug_as_written) AS drug_as_written,payment_channel,COUNT(DISTINCT coalesce(fill_id,record_id)) AS distinct_completed_fills
           FROM chart_dispense_event WHERE lower(event_status)='dispensed'
           GROUP BY CASE WHEN nullif(trim(rxcui),'') IS NOT NULL THEN 'rx:'||rxcui ELSE 'label:'||lower(trim(drug_as_written)) END,
                    payment_channel ORDER BY MIN(drug_as_written),payment_channel"""
        entries.append(('Completed pharmacy dispensings by recorded RxCUI (otherwise matching label) and payment channel, with a source label for each medication. Prepared, claim-only and reversed transactions are separate events. Dispensing does not establish ingestion.',sql))
    out=[]
    for title,sql in entries:
        try:
            packet = bound_evidence.packet(db,title,sql,{})
            if 'dispense_record_id' in packet['columns']:
                packet['supplement'] = True
            out.append(packet)
        except (ValueError,store.RecipeError):
            continue
    return out


def active(db):
    return bool(db.execute("select 1 from sqlite_temp_master where name='chart_subject'").fetchone())

def dated_encounter(question, db):
    """Return bounded scalar evidence for the named day and explicitly linked encounters."""
    from . import bound_evidence
    dates, _ = bound_evidence.dates_in(question)
    if len(dates) != 1 or not active(db):
        return []
    day = next(iter(dates))
    sql = """WITH linked AS (
        SELECT DISTINCT value AS encounter_id FROM chart_field
        WHERE event_date=:day AND field_name='encounter_id' AND instr(field_path,'_warehouse')=0 AND value IS NOT NULL
    ), included AS (
        SELECT DISTINCT record_id FROM chart_field WHERE event_date=:day
        UNION SELECT f.record_id FROM chart_field f JOIN linked l ON f.value=l.encounter_id
          WHERE f.field_name='encounter_id' AND instr(f.field_path,'_warehouse')=0
    )
    SELECT f.record_id,f.stream,f.event_date,
        json_group_object(substr(f.field_path,3),f.value) FILTER (WHERE f.is_passage=0 AND f.value IS NOT NULL) AS recorded_fields,
        group_concat(DISTINCT f.field_path) FILTER (WHERE f.is_passage=1) AS narrative_fields_to_read
    FROM chart_field f JOIN included i ON f.record_id=i.record_id
    WHERE instr(f.field_path,'_warehouse')=0 AND f.field_name NOT IN
      ('record_id','stream','event_date','patient_id','source_patient_id','synthetic','source_system','source_table','identity_status','identity_link_basis')
    GROUP BY f.record_id,f.stream,f.event_date ORDER BY f.event_date,f.stream,f.record_id LIMIT 33"""
    source = (f'Received scalar fields on {day} or sharing an explicit encounter identifier with that day. '
              'Only populated scalar fields are listed. Date, time and version fields retain their original meanings. Narrative fields are locators; use the reader for their text. '
              'Records outside this episode remain queryable. Check the wider chart for comparisons, absence, and later adjudication.')
    packet = bound_evidence.packet(db,source,sql,{'day':day})
    def fits(rows):
        return bool(rows) and len(rows)<=32 and len(json.dumps(rows,ensure_ascii=False).encode())<=16000
    if fits(packet['rows']):
        return [packet]
    # Link expansion can bring many later billing versions. Keep an exact-day
    # observation with its own predicates. It makes no claim about later records.
    day_sql = sql[sql.index('SELECT f.record_id,f.stream'):].replace(
        'JOIN included i ON f.record_id=i.record_id', '').replace('WHERE instr(f.field_path', 'WHERE f.event_date=:day AND instr(f.field_path')
    direct = bound_evidence.packet(db, f'Received populated scalar fields for events on {day} only. '
                                  'Check linked or earlier/later records separately when requested. Narrative fields locate source text.', day_sql, {'day':day})
    return [direct] if fits(direct['rows']) else []


# These are record families and their source roles. The normalized claims
# projection handles versions, dates and money. Original clinic transactions
# retain separate clocks and identifiers, even when the dates or amounts agree.
def subject_sources(question, db):
    from . import bound_evidence, scoped_analytics
    if not active(db):
        return []
    families = (
        (r'\breferr\w*\b', r'^(?:referral|specialty_referral)'),
        (r'\b(?:allerg\w*|reaction history)\b', r'^allerg'),
        (r'\b(?:appointment\w*|schedule[d]?|no.show)\b', r'^appointment'),
        (r'\b(?:bill\w*|balance|owe|statement|financ\w+ assistance|paid|payment)\b',r'^(?:patient_billing|patient_payment|medical_payment|billing_service_disposition|billing_document)'),
        (r'\b(?:benefits?|eligib\w*|insurance coverage|enroll\w*)\b',r'^(?:coverage|enrollment)'),
    )
    patterns = [streams for terms,streams in families if re.search(terms,question,re.I)]
    finance = re.search(r'\b(?:claim\w*|insur\w*|payer)\b',question,re.I) and re.search(r'\b(?:allow\w*|pays?|paid|owe|responsibility|bill\w*)\b',question,re.I)
    utilization = re.search(r'\b(?:hospital\w*|emergency|inpatient|observation stays?|ED visits?|admi(?:t|ssion)\w*)\b',question,re.I)
    out = utilization_sources(db) if utilization else []
    if re.search(r'\b(?:demographic\w*|personal details|birth ?date|date of birth|marital status|given name|family name)\b',question,re.I):
        demographics = bound_evidence.packet(db,'Structured identity fields on the received patient record. Array positions keep '
                         'given and family names together with name use; meta.lastUpdated is the source update time.',
                         """SELECT record_id,field_path,value FROM chart_field
                            WHERE stream='patients' AND is_passage=0 AND (
                            field_path LIKE '$.name[%' OR field_path LIKE '$.maritalStatus.%'
                            OR field_path IN ('$.birthDate','$.gender','$.meta.versionId','$.meta.lastUpdated'))
                            ORDER BY record_id,field_path LIMIT 81""",{})
        if 0<len(demographics['rows'])<=80:
            demographics.update(input_only=True,bound=True)
            out.append(demographics)
    if not (patterns or finance or out):
        return []
    period = scoped_analytics.calendar_period(question)
    # Apply a service-date filter only when a service period is specified.
    service_period = re.search(r'\b(?:service[- ]from(?: dates?)?|service dates?|services?)(?:\s+(?:I had|I received|provided|dated|rendered))?'
                               r'\s+(?:in|during|from|between|of)\s+(?:calendar year\s+)?(?:[a-z]{3,9}\s+)?(?:19|20)\d{2}\b',question,re.I)
    if finance and period and service_period and re.search(r'\bcurrent\b',question,re.I) and re.search(r'\bfinal[- ]paid\b',question,re.I):
        required = {'payer_claim_id','service_from','counts_in_metrics','version_status','final_status','allowed_cents','paid_cents','patient_responsibility_cents'}
        if required <= {c[1] for c in db.execute('PRAGMA table_info(payer_claim)')}:
            params = {'start':period[0],'end':period[1]}
            sql = """SELECT count(*) AS claims,
                     round(sum(allowed_cents)/100.0,2) AS allowed_dollars,
                     round(sum(paid_cents)/100.0,2) AS payer_paid_dollars,
                     round(sum(patient_responsibility_cents)/100.0,2) AS claim_patient_responsibility_dollars,
                     count(allowed_cents) AS claims_with_allowed_amount,count(paid_cents) AS claims_with_paid_amount,
                     count(patient_responsibility_cents) AS claims_with_responsibility
                     FROM payer_claim WHERE counts_in_metrics=1 AND version_status='current'
                     AND lower(final_status)='paid' AND service_from BETWEEN :start AND :end"""
            out.append(bound_evidence.packet(db,'Current counted final-paid medical claims, service-from '
                       +period[0]+' through '+period[1]+'. Source sums are in dollars. Do not equate these amounts with a clinic bill.',sql,params))
    streams = [row[0] for row in db.execute('SELECT DISTINCT stream FROM chart_field ORDER BY stream')
               if any(re.search(p,row[0]) for p in patterns)]
    # Billing entries are versions and transactions. A matrix preserves
    # their monetary fields and explicit identifiers without re-sending every
    # field name for every transaction. The original remains queryable.
    monetary = {'patient_billing_accounts','patient_payments','medical_payment_plans','billing_documents','billing_service_dispositions'}
    money_streams = sorted(monetary.intersection(streams))
    if money_streams:
        stream_params = {f's{i}':name for i,name in enumerate(money_streams)}
        names = ','.join(':'+key for key in stream_params)
        fields = [row[0] for row in db.execute("SELECT DISTINCT field_name FROM chart_field WHERE stream IN ("+names+
            ") AND (field_name LIKE '%_cents' OR field_name IN ('claim_id','payer_claim_id','account_id','previous_account_record_id',"
            "'supersedes_record_id','care_record_id','encounter_id','event_time','component','status','currency','payment_basis','service','billing_disposition')) "
            "AND field_path IN ('$.'||field_name,'$.'||json_quote(field_name)) AND is_passage=0 AND value IS NOT NULL ORDER BY field_name",stream_params)
            if re.fullmatch(r'[a-z][a-z0-9_]{0,60}',row[0])]
        if fields and len(fields)<=35:
            columns=','.join("max(CASE WHEN field_name='"+field+"' AND field_path IN ('$.'||field_name,'$.'||json_quote(field_name)) THEN value END) AS "+field for field in fields)
            sql = 'SELECT record_id,stream,event_date,'+columns+' FROM chart_field WHERE stream IN ('+names+') GROUP BY record_id,stream,event_date ORDER BY event_date,record_id LIMIT 33'
            money = bound_evidence.packet(db,'Original clinic accounting entries and their versions. Amount fields ending in cents are cents, including credits and refunds. '
                    'A dated account balance is a snapshot. Actual patient payments and insurer claim obligations are separate. Reconcile on explicit source identifiers.',sql,stream_params)
            if len(money['rows'])<=32 and len(json.dumps(money['rows']).encode())<=10000:
                money.update(input_only=True, compact_scope='All original accounting rows across the selected streams and all event dates. Monetary fields are per source record; use account identifiers and dates for a balance.')
                out.append(money)
                streams = [name for name in streams if name not in monetary]
    if not streams:
        return out
    params = {f'stream{i}':stream for i,stream in enumerate(streams)}
    names = ','.join(':'+key for key in params)
    sql = """SELECT record_id,stream,event_date,
            json_group_object(substr(field_path,3),value) FILTER (WHERE is_passage=0 AND value IS NOT NULL) AS fields,
            group_concat(DISTINCT field_path) FILTER (WHERE is_passage=1) AS narrative_fields_to_read
            FROM chart_field WHERE stream IN ("""+names+""") AND instr(field_path,'_warehouse')=0
            AND field_name NOT IN ('record_id','stream','event_date','patient_id','source_patient_id','synthetic','source_system',
                 'source_table','identity_status','identity_link_basis')
            GROUP BY record_id,stream,event_date ORDER BY event_date,stream,record_id LIMIT 25"""
    pkt=bound_evidence.packet(db,'Original scalar records for '+', '.join(streams)+
            ', including earlier and later updates. Filter by the clock in the question. A source date, balance, or amount is not itself a link. '
            'Other source families and the full narrative remain queryable.',sql,params)
    if pkt['rows'] and len(pkt['rows'])<25 and len(json.dumps(pkt['rows'],ensure_ascii=False).encode())<=10000:
        pkt.update(input_only=True, compact_scope='All source rows from the explicitly listed streams, with populated scalar fields. Narrative field names are locators for the read tool.')
        out.append(pkt)
    return out


def grouped_claim_amounts(question, db, patient):
    """Offer the complete scoped service-period financial table to the usual scope reviewer."""
    from . import bound_evidence, store
    q = question.casefold()
    if not (re.search(r'\bmedical claims?\b', q) and re.search(r'\bcurrent\b', q)
            and re.search(r'\bfinal[- ]paid\b', q)
            and re.search(r'\b(?:paid|owe[ds]?|responsibility|liability)\b', q)):
        return None
    by_year = re.search(r'\b(?:each|by|per) (?:service |calendar )?year\b|year to year|year.over.year|annually', q)
    by_month = re.search(r'\b(?:each|by|per) (?:service |calendar )?month\b|month to month|monthly', q)
    if bool(by_year) == bool(by_month):
        return None
    # Other subgroups, time bounds and source restrictions remain the scope reviewer's job.
    needed = {'patient_id','service_from','counts_in_metrics','version_status','final_status','paid_cents','patient_responsibility_cents'}
    if not needed <= {c[1] for c in db.execute('PRAGMA table_info(payer_claim)')}:
        return None
    grain = 'service_year' if by_year else 'service_month'
    width = 4 if by_year else 7
    sql = f"""SELECT substr(service_from,1,{width}) AS {grain}, count(*) AS claims,
        round(sum(paid_cents)/100.0,2) AS recorded_plan_paid_dollars,
        round(sum(patient_responsibility_cents)/100.0,2) AS recorded_patient_responsibility_dollars,
        count(*)-count(paid_cents) AS claims_missing_plan_amount,
        count(*)-count(patient_responsibility_cents) AS claims_missing_patient_amount
        FROM payer_claim WHERE patient_id=:patient AND counts_in_metrics=1
        AND version_status='current' AND lower(final_status)='paid' GROUP BY 1 ORDER BY 1"""
    title = ('All current counted final-paid medical claim headers for this patient, across all payers and service dates, '
             'grouped by '+grain.replace('_',' ')+'. Dollars sum recorded amounts. Nulls are unknown, and a recorded zero is zero.')
    try:
        pkt = bound_evidence.packet(db, title, sql, {'patient':patient})
    except (ValueError, store.RecipeError):
        return None
    if not pkt['rows']:
        return None
    summary = []
    previous = None
    for period, count, plan, responsibility, blank_plan, blank_patient in pkt['rows']:
        plan_amount = 'unknown' if plan is None else f'${plan:,.2f}'
        patient_amount = 'unknown' if responsibility is None else f'${responsibility:,.2f}'
        line = (f'{period or "Unknown service period"} — {count} claims, plan paid {plan_amount}, '
                f'patient responsibility {patient_amount}. Missing amounts: {blank_plan} plan and {blank_patient} patient.')
        if period and previous is not None and responsibility is not None and not blank_patient:
            change = responsibility - previous
            line += (f' Recorded responsibility rose by ${change:,.2f}.' if change > 0 else
                     f' Recorded responsibility fell by ${-change:,.2f}.' if change < 0 else ' Recorded responsibility was unchanged.')
        if blank_plan or blank_patient:
            line += ' Totals include known amounts only.'
        previous = responsibility if period and not blank_patient else None
        summary.append(line)
    pkt['computed_report'] = ' '.join(summary)
    return pkt


def utilization_sources(db):
    """Keep the different clocks and units for the selected chart's utilization evidence."""
    from . import store
    if not active(db):
        return []
    # Include all observed categories. An unfamiliar source term can still be
    # clinically relevant, and an outpatient facility claim is not an admission.
    definitions = (
        ('Clinic visit records by setting, status and place of service', 'visit',
         ('type','setting','status','place_of_service'), 'event_date','end_date'),
        ('Grouped stays by ED, observation and inpatient flag', 'visit_group',
         ('visit_class','has_ed','has_observation','has_inpatient'), 'start_date','end_date'),
        ('Received hospital ADT visits by final patient class', 'adt_visit',
         ('final_patient_class','discharge_known'), 'admit_date','discharge_date'),
        ('Insurer claim headers, all statuses, by service setting and presence of admission dates', 'payer_claim',
         ('claim_type','place_of_service','admission_date IS NOT NULL AS has_admission_date',
          'discharge_date IS NOT NULL AS has_discharge_date'), 'service_from','service_to'),
    )
    observed=[]
    person=db.execute('SELECT patient_id FROM chart_subject').fetchone()[0]
    for title,table,dimensions,start,end in definitions:
        fields={r[1] for r in db.execute('PRAGMA table_info('+table+')')}
        if not {'patient_id',start,end,*(d.split()[0] for d in dimensions)} <= fields:
            continue
        sql=('SELECT '+','.join(dimensions)+', count(*) AS source_records, min('+start+
             ') AS first_source_date,max('+end+') AS last_source_date FROM '+table+
             ' WHERE patient_id=:person GROUP BY '+
             ','.join(str(n+1) for n in range(len(dimensions))))
        params={'person':person}
        columns,rows=store.run('SELECT * FROM ('+sql+') LIMIT 41',params,db)
        if len(rows)>40:
            continue
        observed.append({'sql':sql,'params':params,'columns':columns,'rows':rows,'source':title,
            'input_only':True,'compact_scope':title+'. All dates for the registered patient. Empty means no matching source rows. '
            'Claim headers, ADT stays and clinic visits have different grains. For a date, particular diagnosis, or linked visit use scoped SQL.'})
    return observed


def ranked_streams(db, question):
    """Rank original sources by names and fields actually present in the selected chart."""
    from .models import _words
    requested = _words(question) - {'patient','record','chart','documented','recorded','source','date'}
    # Source roles are vocabulary for retrieval. They never determine a clinical finding.
    for pattern,words in (
            (r'telephone|phoned?|call(?:s|ed)?|reach(?:ed)? out|contact(?:ed|s)?|messages?', 'telephone message communication contact outreach request response'),
            (r'insurance|coverage|eligibility|covered', 'coverage verification enrollment eligibility'),
            (r'bill(?:s|ing)?|payment|balance|owe', 'billing account payment remittance'),
            (r'visit text|excerpt|chief complaint', 'encounter fragment chief complaint'),
            (r'condition|problem list', 'condition problem diagnosis')):
        if re.search(pattern,question,re.I):
            requested.update(words.split())
    if not requested:
        return [],{}
    catalog = defaultdict(dict)
    for stream, name, passage in db.execute("""select stream,field_name,max(is_passage)
        from chart_field where field_name glob '*[A-Za-z]*' group by stream,field_name"""):
        catalog[stream][name] = passage
    terms = {stream: _words(' '.join([stream,*names]).replace('_',' ')) for stream,names in catalog.items()}
    frequency = Counter(word for group in terms.values() for word in group & requested)
    weight = {word:log1p(len(catalog)/count) for word,count in frequency.items()}
    def score(words):
        return sum(weight.get(word,0) for word in words & requested)
    ranked = sorted(((score(words)+2*score(_words(stream.replace('_',' '))),stream)
                     for stream,words in terms.items()), key=lambda item:(-item[0],item[1]))
    names=[name for weight,name in ranked if weight>0]
    return names,{k:sorted(catalog[k],key=lambda name:(-score(_words(name.replace('_',' '))),name)) for k in names}


def navigation(db, question):
    ranked,fields_by_stream=ranked_streams(db,question)
    result={}
    has_links = {r[1] for r in db.execute("PRAGMA main.table_info(link)")} >= {'field','stream','target_record_id'}
    for stream in ranked[:4]:
        names=fields_by_stream[stream]
        links = db.execute("""select distinct l.field,t.stream from main.link l
            join main.record t on t.record_id=l.target_record_id where l.stream=? order by 1,2 limit 12""",(stream,)).fetchall() if has_links else None
        result[stream] = {'fields':[name for name in names[:20]], 'linked_sources':links}
    return ('\nLikely source fields and outgoing links on this chart (metadata only): '+json.dumps(result,separators=(',',':'))
            if result else '')


def source_records(db, selection):
    """Open one bounded page of received rows on an explicitly named chart stream."""
    from datetime import date
    if not active(db) or not isinstance(selection, dict):
        raise ValueError('Select one source from the bound chart.')
    stream = selection.get('stream')
    if not isinstance(stream,str) or not db.execute('SELECT 1 FROM chart_field WHERE stream=? LIMIT 1',(stream,)).fetchone():
        raise ValueError('Use an exact source name in the chart inventory.')
    clock = selection.get('clock','event_date')
    if clock not in ('event_date','recorded_date','available_date'):
        raise ValueError('Choose event_date, recorded_date, or available_date.')
    offset = selection.get('offset',0)
    if type(offset) is not int or not 0<=offset<=100000:
        raise ValueError('Use a nonnegative integer offset.')
    params={'stream':stream};predicates=['r.stream=:stream']
    for key,op in (('start','>='),('end','<=')):
        if key not in selection:continue
        value=selection[key]
        if not isinstance(value,str) or date.fromisoformat(value).isoformat()!=value:
            raise ValueError('Use an ISO YYYY-MM-DD date bound.')
        predicates.append('r.'+clock+op+':'+key);params[key]=value
    if params.get('start','')>params.get('end','9999-12-31'):
        raise ValueError('The start must precede the end.')
    source=' FROM main.record r JOIN chart_subject s ON r.patient_id=s.patient_id WHERE '
    where=' AND '.join(predicates)
    total=db.execute('SELECT count(*)'+source+where,params).fetchone()[0]
    missing=db.execute('SELECT count(*)'+source+'r.stream=:stream AND r.'+clock+' IS NULL',params).fetchone()[0]
    sql='SELECT r.record_id,r.event_date,r.recorded_date,r.available_date'+source+where+' ORDER BY r.'+clock+',r.record_id LIMIT 12 OFFSET :offset'
    rows=db.execute(sql,{**params,'offset':offset}).fetchall()
    records=[]; used=0; notes=[]
    for rid,event,recorded,available in rows:
        fields={}; passages=[]
        for name,path,value,narrative in db.execute("""SELECT field_name,field_path,value,is_passage FROM chart_field
            WHERE record_id=? AND instr(field_path,'_warehouse')=0 ORDER BY field_path""",(rid,)):
            if name in ('record_id','event_date','patient_id','source_patient_id','identity_status','identity_link_basis',
                        'source_system','source_table','available_date','recorded_date','synthetic'):
                continue
            if narrative:passages.append(path)
            else:
                simple=path in ('$.'+name,'$.'+json.dumps(name,ensure_ascii=False))
                fields[name if simple else path]=value
        entry={'id':rid,'event':event,'entered':recorded,'available':available,'fields':fields}
        if passages:entry['narrative_paths']=passages
        size=len(json.dumps(entry,ensure_ascii=False))
        if used+size>6500:
            if records:break
            entry={'id':rid,'event':event,'entered':recorded,'available':available,
                   'fields_omitted':'This individual record exceeds the inline limit. Read this record by ID or select fields in SQL.'}
        used+=len(json.dumps(entry));records.append(entry)
        if passages:notes.append(rid)
    return ({'stream':stream,'clock':clock,'filters':params,'total_matching':total,
             'undated_in_stream_on_this_clock':missing,'records':records,
             'next_offset':offset+len(records) if offset+len(records)<total else None},notes)


def inventory(db, question=None):
    streams=[f'{name} ({count})' for name,count in db.execute('select stream,count(*) from main.record join chart_subject using(patient_id) group by stream order by stream')]
    return ('Native sources in this selected chart: '+', '.join(streams)+
        '. All received records are discoverable, including sources absent from the normalized document catalog. '
         'Query chart_record(record_id,patient_id,stream,event_date,recorded_date,available_date,fields) for one row per received record. '
        "Use SQLite json_extract on fields to select multiple original top-level scalar values together. "
        'Text passages and source-adapter metadata are omitted. For nested scalar paths use '
        'chart_field(record_id, stream, event_date, field_path, field_name, value, is_passage). '

        'Discover fields with {"fields":["exact_stream_name"]}. Use chart_record_link for received top-level record references. An unavailable link index does not imply there are no related records. '
        'Read relevant streams together with {"sources":[{"stream":"exact source","clock":"event_date","start":"YYYY-MM-DD","end":"YYYY-MM-DD"}]}. '
        'Dates are optional. Every page states its total and next offset. Open original narrative fields with {"read":["record_id"]}; the clinical document catalog covers only some streams. '
        'A table name or a field list is never an answer. Return every requested field, source link and date, and preserve supported unknowns.'
        + (navigation(db,question) if question else ''))

def fields(db,names):
    wanted=[v for v in names[:6] if isinstance(v,str)]
    if not wanted:return []
    marks=','.join('?' for _ in wanted)
    return db.execute('select distinct stream,field_name,is_passage from chart_field where stream in ('+marks+') order by stream,field_name',wanted).fetchall()

def compact_originals(db, ids, allowance):
    """Open complete short narrative fields on the bound chart, preserving their source and date."""
    ids = list(dict.fromkeys(ids))
    if not ids or len(ids)>12 or allowance<=0 or not active(db):
        return []
    rows=[]
    marks=','.join('?' for _ in ids)
    for rid,stream,day,payload in db.execute(f"""SELECT r.record_id,r.stream,r.event_date,r.payload
        FROM main.record r JOIN chart_subject s USING(patient_id) WHERE r.record_id IN ({marks})
        ORDER BY r.event_date,r.record_id""",ids):
        try:
            record=json.loads(payload)
        except (ValueError,TypeError):
            continue
        if not isinstance(record,dict):
            continue
        for key,value in record.items():
            if (key.startswith('_') or not re.search(r'(?:^|_)(?:text|body|narrative|message|impression|findings|interpretation)$',key,re.I)
                    or not isinstance(value,str) or not value.strip() or len(value)>min(1000,allowance)):
                continue
            rows.append([rid,stream,day,key,value])
            allowance-=len(value)
    return rows


def passages(db,ids):
    if not ids or not active(db):return {}
    marks=','.join('?' for _ in ids)
    rows=db.execute(f"""select r.record_id,r.stream,r.event_date,r.payload
        from main.record r join chart_subject s on s.patient_id=r.patient_id
        where r.record_id in ({marks})""",ids)
    notes={}
    for rid,stream,day,payload in rows:
        try:item=json.loads(payload or '{}')
        except (ValueError,TypeError):continue
        if not isinstance(item,dict):
            continue
        received={field:value for field,value in item.items() if not field.startswith('_')}
        notes[rid]={'source':stream,'event_date':day,'text':json.dumps(received,ensure_ascii=False,separators=(',',':'))}
    return notes
