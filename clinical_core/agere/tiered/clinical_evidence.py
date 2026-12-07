"""Read-only specialist projections. Every projection is evidence for the original Ask."""
import json
import re
from . import store

# Only these short source fields are available in addition to normalized relations.
SOURCE_FIELDS = frozenset('verification_status requested_tests_local scheduled_date status purpose dose frequency sig strength label_dose label_frequency days_supply days_supply_reported quantity_dispensed quantity_unit indication name drug_name medication_name referral_type specialty specialty_requested destination_status appointment_status reason_code'.split())
SOURCE_FIELDS |= frozenset(
    ('status_source service_performed_confirmed completed_encounter_date consult_report_received '
     'collection_status reason_reported specimen_type collected_time '
     'received_by_lab_time result_status value unit resulted_time request_reason outside_use_reported '
     'days_used_reported interruption_reason_reported outside_dispensing_independently_verified '
     'new_prescription_issued quantity_ordered transaction_status claim_status payer_paid_delta_cents').split()
)


def install(db):
    from ..clinical import dose
    db.create_function("dispense_daily_mg",6,lambda *args:dose.dispense_amount(*args)[0],deterministic=True)
    # Each dispense can have multiple received sources. Bind both identity and availability
    # before using any dose field. Only short allowlisted fields can cross this projection.
    db.execute("""CREATE TEMP VIEW ask_dispense_source AS
        SELECT f.patient_id,f.fill_id,f.fill_date,f.supply_end,f.drug_name,f.drug_class,
               f.rxnorm_ingredient,r.record_id,r.stream,r.available_date,
               clinical_field(r.record_id,r.patient_id,'label_dose') AS label_dose,
               clinical_field(r.record_id,r.patient_id,'label_frequency') AS label_frequency,
               clinical_field(r.record_id,r.patient_id,'quantity_dispensed') AS quantity,
               clinical_field(r.record_id,r.patient_id,'quantity_unit') AS quantity_unit,
               clinical_field(r.record_id,r.patient_id,'days_supply') AS source_days,
               clinical_field(r.record_id,r.patient_id,'days_supply_reported') AS reported_days
        FROM fill f JOIN json_each('[' || replace(json_quote(f.record_ids), ',', '","') || ']') j
        JOIN record r ON r.record_id=trim(j.value) AND r.patient_id=f.patient_id""")
    db.execute("""CREATE TEMP VIEW ask_schedule_event AS
        SELECT record_id,patient_id,organization_id,available_date,event_date,
            source_link_value(record_id,patient_id,'appointment_id') AS appointment_id,
            source_link_value(record_id,patient_id,'clinician_id') AS clinician_id,
            clinical_field(record_id,patient_id,'scheduled_date') AS scheduled_date,
            clinical_field(record_id,patient_id,'status') AS status
        FROM record WHERE stream='appointments'""")
    db.execute("""CREATE TEMP VIEW ask_medication_evidence AS
        SELECT m.patient_id,m.record_id,m.evidence,m.drug_name,m.drug_class,m.status,
            m.event_date,m.available_date,
            clinical_field(m.record_id,m.patient_id,'dose') AS dose,
            clinical_field(m.record_id,m.patient_id,'frequency') AS frequency
        FROM medication m""")
    db.execute("""CREATE TEMP VIEW ask_kidney_referral AS
        SELECT record_id,patient_id,stream,event_date,available_date,
            clinical_field(record_id,patient_id,'referral_type') AS referral_type,
            clinical_field(record_id,patient_id,'specialty') AS specialty,
            clinical_field(record_id,patient_id,'status') AS status,
            clinical_field(record_id,patient_id,'destination_status') AS destination_status
        FROM record WHERE stream IN ('referrals','referral_status_updates')""")


def chart_history(question,db,patient):
    if not (re.search(r'blood pressure|\bbp\b|systolic|diastolic',question,re.I)
            and re.search(r'a1c|glycat',question,re.I)):
        return []
    blood="""SELECT event_date,concept,value,unit,record_id FROM measurement
        WHERE patient_id=:person AND concept IN ('systolic_bp','diastolic_bp','hba1c')
        AND coalesce(result_current,1)=1 AND excluded_reason IS NULL
        AND value IS NOT NULL ORDER BY event_date,record_id,concept"""
    meds="""SELECT coalesce(event_date,available_date) AS chart_date,available_date,evidence,drug_name,
        status,dose,frequency,record_id FROM ask_medication_evidence WHERE patient_id=:person
        AND evidence IN ('listed','reported','ordered') ORDER BY chart_date,record_id"""
    trajectory = """WITH readings AS (SELECT event_date,concept,value,unit,record_id,
            row_number() OVER (PARTITION BY concept ORDER BY event_date,record_id) AS first_seen,
            row_number() OVER (PARTITION BY concept ORDER BY event_date DESC,record_id DESC) AS last_seen
        FROM measurement WHERE patient_id=:person AND concept IN ('systolic_bp','diastolic_bp','hba1c')
        AND coalesce(result_current,1)=1 AND excluded_reason IS NULL AND event_date IS NOT NULL
        AND typeof(value) IN ('real','integer') AND ((concept='hba1c' AND unit='%')
            OR (concept IN ('systolic_bp','diastolic_bp') AND unit='mmHg')))
        SELECT concept,unit,count(*) AS readings,min(event_date) AS first_date,max(event_date) AS last_date,
        max(CASE WHEN first_seen=1 THEN value END) AS first_value,
        max(CASE WHEN last_seen=1 THEN value END) AS last_value,
        CASE WHEN count(DISTINCT event_date)>1 THEN round(max(CASE WHEN last_seen=1 THEN value END)
            -max(CASE WHEN first_seen=1 THEN value END),2) END AS observed_change
        FROM readings GROUP BY concept,unit"""
    if re.search(r'final(?:iz(?:ed|ation))?|finalised',question,re.I):
        status=" AND (concept!='hba1c' OR (result_current=1 AND lower(result_status) IN ('final','corrected','amended'))) "
        blood=blood.replace('ORDER BY event_date',status+' ORDER BY event_date',1)
        trajectory=trajectory.replace('AND typeof(value)',status+' AND typeof(value)',1)
    result=[]
    for name,sql in [('Full available chart endpoints per measurement, irrespective of a narrower requested period',trajectory),
                     ('Dated blood pressure components and A1c',blood),('Dated medication sources',meds)]:
        params={'person':patient}
        columns,rows=store.run(sql,params,db)
        # Long tables stay queryable. Never present a truncated series as complete.
        if len(rows)<=55:
            result.append(dict(source=name,sql=sql,params=params,columns=columns,rows=rows))
    return result


def guide(question):
    q=question.lower()
    guides=[]
    if re.search(r'fill|dispens|daily dose|mg/day',q):
        guides.append("ask_dispense_source provides each fill's linked label_dose, label_frequency, quantity, source_days, drug_name, record_id and available_date. Join by patient and fill, apply the requested cutoff to the source, use dispense_daily_mg(drug_name,label_dose,label_frequency,quantity,quantity_unit,coalesce(source_days,reported_days)) on complete rows. A fill may have more than one source.")
    if re.search(r'final(?:ized|ised)?|set aside|superseded|corrected',q):
        guides.append('For measurements, ask_measurement_result contains every original row and all measurement columns. current_final=1 requires result_current=1, a final/amended/corrected status and no exclusion. For set-aside groups inspect the original flags, status and excluded_reason. A missing status cannot establish finality. For a time window use date(anchor, modifier) or julianday(), preserving the requested collection, report or availability clock.')
    if re.search(r'rosters?|panels?|pcp|assigned practice',q):
        guides.append('PCP rosters are patient.pcp_practice_id and patient.pcp_clinician_id. A zero from payer member_month attribution cannot answer a question about a clinical roster.')
    if re.search(r'blood pressure|\bbp\b|a1c',q):
        guides.append("measurement(concept=systolic_bp,diastolic_bp,hba1c, value,unit,event_date,result_current,excluded_reason,record_id). Compare dated paired BP and A1c endpoints, including magnitude in percentage points when asked. Use matching time windows. Dated medications can change; distinguish prescriptions, fills and reported use. ask_medication_evidence adds dose and frequency.")
    if re.search(r'gdmt|pillars?|hfref|max(?:imally|imum)?.{0,12}tolerat',q):
        guides.append("HFrEF: retain requested scope and inclusion definition. note_fact(fact_type='ejection_fraction',value,negated,temporality,event_date,record_id), condition(icd10,patient_id,event_date). Four pillars: RAAS/ARNI (drug_class arni,arb,ace_inhibitor), evidence-based beta blocker (hf_evidence_based_beta_blocker), MRA (mra), SGLT2i (sglt2_inhibitor). Reconcile current medication list, reported use, prescriptions and fills, as requested. ask_medication_evidence(patient_id,record_id,drug_name,drug_class,evidence,status,dose,frequency,event_date,available_date). therapy_barrier(patient_id,gdmt_pillar,barrier_type,record_id,event_date,evidence_text,assertion,experiencer,negated,historical,hypothetical); note_therapy_change adds action,target,drug_key,reason. Use the patient's note, date, and reason for the precise drug/pillar. A below-target dose or missing note alone does not establish the patient's maximum tolerated dose. Hand missing facts back explicitly.")
    if re.search(r'ckd|kidney|nephrol',q):
        guides.append("For tomorrow's clinic start with the requested day's appointment roster. appointment(appointment_id,patient_id,scheduled_date,booked_date,final_status,clinician_id,organization_id,outcome). ask_schedule_event provides received dated status versions; for an as-of schedule use only events available by the cutoff and rank per appointment. Do not look ahead to final attendance. Apply the requested clinician/practice. CKD G3b+ includes N18.32,N18.4,N18.5,N18.6; a single eGFR does not establish chronicity. Check documented stage as of the visit. SGLT2i drug_class=sglt2_inhibitor; distinguish list/order/use. Join visit.attending_clinician_id to clinician.clinician_id and specialty to identify completed nephrology visits. ask_kidney_referral gives the received referral type/status, which alone does not demonstrate established care. Distinguish unknown outside follow-up from a documented absence.")
    if re.search(r'attribut|mssp|aco\b',q):
        guides.append("For observed ACO counts use member_month(patient_id,month,payer_id,line_of_business,attribution_practice_id), joining events on patient and effective month. An observed MSSP roster is queryable without choosing a policy year. Inspect the actual payer/product categories and keep all eligible denominator rows.")
    return '\n'.join(guides)

def received_records(db, ids):
    """Open explicit record IDs in the selected population and retain the source's own fields."""
    ids = list(dict.fromkeys(ids))
    if not ids:
        return {}
    if not {'record_id','stream','event_date','payload'}<={row[1] for row in db.execute('PRAGMA table_info(record)')}:
        return {}
    marks=','.join('?' for _ in ids)
    rows=db.execute(f'SELECT record_id,stream,event_date,payload FROM record WHERE record_id IN ({marks})',ids)
    result={}
    for rid,stream,day,raw in rows:
        item=json.loads(raw or '{}')
        fields=item.get('_warehouse_fields') or []
        if not isinstance(fields,list) or stream=='scanned_documents':
            continue
        evidence={k:item[k] for k in fields if isinstance(k,str) and not k.startswith('_') and k in item}
        if evidence:
            result[rid]={'source':stream,'event_date':day,'text':json.dumps(evidence,ensure_ascii=False)}
    return result


def worklist(question,db):
    """Look up identified people or a dated clinic list, leaving the final inclusion decision to Ask."""
    from ..clinical.patient_ids import NAMED_FORMAT
    patients=sorted(set(p.upper() for p in NAMED_FORMAT.findall(question)))
    records=[]
    def collect(label, sql, params, limit=35):
        # A bounded preview must never acquire a complete-table handle.
        try:
            cols, rows=store.run('SELECT * FROM ('+sql+') LIMIT '+str(limit+1),params,db)
        except store.RecipeError:
            return
        if len(rows)<=limit:
            records.append(dict(source=label,sql=sql,params=params,columns=cols,rows=rows))
    if patients and len(patients)<=12 and re.search(r'pillars?|gdmt|hfref|tolerat',question,re.I):
        params={f'p{i}':pid.upper() for i,pid in enumerate(patients)}
        marks=','.join(':'+k for k in params)
        collect('Recorded HF pillar barriers for the named people; verify subject, timing and original note',
                f"""SELECT patient_id,event_date,gdmt_pillar,barrier_type,assertion,experiencer,negated,
                historical,hypothetical,record_id,evidence_text FROM therapy_barrier
                WHERE patient_id IN ({marks}) ORDER BY patient_id,event_date""",params)
        collect('Received list entries and patient reports of pillar medicines for named people',
                f"""SELECT patient_id,coalesce(event_date,available_date) AS chart_date,drug_name,drug_class,
                evidence,status,dose,frequency,record_id FROM ask_medication_evidence
                WHERE patient_id IN ({marks}) AND drug_class IN
                ('ace_inhibitor','arb','arni','hf_evidence_based_beta_blocker','mra','sglt2_inhibitor')
                AND evidence IN ('listed','reported') ORDER BY patient_id,chart_date""",params)
    if re.search(r'ckd|kidney|nephrol',question,re.I) and re.search(r'tomorrow|next day|schedule|clinic|booked|appointment',question,re.I):
        from datetime import date,timedelta
        days=set(re.findall(r'\b20\d{2}-\d{2}-\d{2}\b', question))
        if not days and re.search(r'tomorrow|next day',question,re.I):
            days={str(date.fromisoformat(store.as_of(db))+timedelta(days=1))}
        scopes=set(re.findall(r'\bWH-(?:PRACTICE|CLIN)-[\w-]+',question,re.I))
        if 0<len(days)<=3 and len(scopes)<=1:
            for day in sorted(days):
                try: cutoff=str(date.fromisoformat(day)-timedelta(days=1))
                except ValueError: continue
                params={'day':day,'cutoff':cutoff}
                restriction=''
                if scopes:
                    scope=next(iter(scopes))
                    field='organization_id' if 'PRACTICE' in scope.upper() else 'clinician_id'
                    restriction=' AND '+field+'=:owner COLLATE NOCASE'
                    params['owner']=scope
                # Do not use the final appointment disposition to reconstruct a past schedule.
                # Only appointments ever scheduled for this date by the cutoff can qualify;
                # their subsequent versions up to the cutoff settle cancellations or moves.
                collect('Schedule on '+day+' from source events available through '+cutoff,
                    """WITH candidates AS MATERIALIZED (SELECT DISTINCT patient_id,appointment_id FROM
                    ask_schedule_event WHERE available_date<=:cutoff AND scheduled_date=:day),
                    ranked AS (SELECT e.*,row_number() OVER (PARTITION BY e.patient_id,e.appointment_id
                    ORDER BY e.available_date DESC,e.event_date DESC,e.record_id DESC) AS seq
                    FROM candidates c JOIN ask_schedule_event e ON e.patient_id=c.patient_id
                    AND e.appointment_id=c.appointment_id WHERE e.available_date<=:cutoff)
                    SELECT appointment_id,patient_id,clinician_id,organization_id,scheduled_date,status,
                    available_date,record_id FROM ranked WHERE seq=1 AND scheduled_date=:day"""+restriction+
                    " ORDER BY patient_id,appointment_id",params)
    return records
