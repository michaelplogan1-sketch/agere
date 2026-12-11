"""Bind routine warehouse requests to complete, source-specific SQL workflows."""
from calendar import monthrange
from contextlib import closing
from datetime import date
import json
import os
import re
import sqlite3

from ..clinical import ask_context, evaluation
from . import bottles, bound_evidence, ledger, note_sentences, primary_findings, store, structured_workflows

CLAIM_ID = re.compile(r'(?<![\w-])(?:claim(?: id)?\s+|checking\s+)([a-z0-9]+(?:-[a-z0-9]+)+)(?![\w-])', re.I)
CLAIM_REFERENCE = re.compile(r'\b(?:for (?:paid claim )?|claim (?:id )?)'
                             r'(?P<id>(?=[a-z0-9-]*\d)[a-z0-9]+(?:-[a-z0-9]+)+)\b', re.I)
MONTH_REF = r'(?P<month>'+bound_evidence.MONTH+r')(?:\s+(?P<year>20\d{2}))?'
EXACT_CODE = re.compile(r'\bcarried\s+([A-Z]\d[A-Z0-9](?:\.?[A-Z0-9]{1,4})?)\s+exactly as received\b',re.I)
FOLLOW_UP_CALL = re.compile(r'\b(?:post[- ]discharge (?:follow[- ]?up )?calls?|follow[- ]?up calls? after discharge)\b',re.I)
FREEZE = re.compile(r'\b(?:at|as of|by) (?:the )?(.+?) (?:data |extract )?freeze\b', re.I)
A1C = r'\b(?:a1c|hba1c|hemoglobin a1c)\b'
DAYS = structured_workflows.DAYS
COMMON = 'count counts counted total recorded documented data audit source sources exact show include check report ' \
         'numbers figure dashboard file records entries result results received enough still from month monthly'
MEASURED = ("m.concept='hba1c' AND typeof(m.value) IN ('real','integer') "
            "AND coalesce(m.result_current,1)=1 AND m.excluded_reason IS NULL "
            "AND m.event_date BETWEEN :start AND :end AND m.available_date<=:cutoff")
DIABETES = """SELECT DISTINCT patient_id FROM condition WHERE is_diagnosis=1
    AND upper(icd10) LIKE 'E11%' AND event_date BETWEEN :start AND :end AND available_date<=:cutoff"""
INDEX = """SELECT s.patient_id,s.admit_date,s.discharge_date,s.organization_id
    FROM stay s WHERE s.type='inpatient' AND s.discharge_known=1
      AND s.discharge_date BETWEEN :start AND :end AND s.discharge_date<=:cutoff"""


def count_phrase(question, words):
    vocabulary = re.sub(A1C,'hemoglobin',question,flags=re.I)
    return primary_findings.covers(vocabulary, COMMON+' our too '+words)


def month_window(reference, month, year=None):
    number = bound_evidence.MONTHS[month.casefold()]
    anchor = date.fromisoformat(reference)
    year = int(year) if year else anchor.year-(number>anchor.month)
    return (date(year,number,1).isoformat(),date(year,number,monthrange(year,number)[1]).isoformat())


def received_claim_operations(question, db, as_of):
    """Bind posting, service, lab and extract dates independently."""
    q = question.casefold().replace('’',"'")
    claims = set(CLAIM_REFERENCE.findall(question))
    claim = next(iter(claims)).upper() if len(claims)==1 else None
    wording = CLAIM_REFERENCE.sub('claim',q)
    close_dates,_ = bound_evidence.dates_in(q)
    adjustment = re.search(r'\bafter (?:the )?'+MONTH_REF+r'\s+(?:adjustment|reversal)\b',q)
    if (claim and adjustment and len(close_dates)==1 and 'close' in q and 'payer-paid' in q
            and count_phrase(wording,'claim payer paid amount we could see close left adjustment reversal cite two payment events')):
        close = next(iter(close_dates))
        closed = date.fromisoformat(close)
        adjustment_year = adjustment['year'] or closed.year+(bound_evidence.MONTHS[adjustment['month']]<=closed.month)
        start,end = month_window(close,adjustment['month'],adjustment_year)
        if not close<start<=as_of:
            return None
        return ('claim_payment_at_close_and_after_adjustment',"""SELECT a.record_id,a.payer_claim_id,
            a.claim_status,a.paid_date,a.available_date,a.paid_cents
            FROM payer_adjudication a WHERE upper(a.payer_claim_id)=:claim AND a.available_date<=:cutoff
              AND a.available_date<=:end AND (a.paid_date IS NULL OR a.paid_date<=:end)
              AND 1=(SELECT count(DISTINCT patient_id) FROM payer_adjudication WHERE upper(payer_claim_id)=:claim
                    AND available_date<=:cutoff)
            ORDER BY a.available_date,a.sequence,a.record_id""",
            dict(claim=claim,start=start,end=min(end,as_of),cutoff=as_of,close=close,
                 require_two=bool(re.search(r'\b(?:two|2) payment events\b',q))),
            ('record_id',),['Payment record','Claim','Status','Posting date','Availability','Signed cents'])
    lab = re.search(r'\b'+MONTH_REF+r'\s+(?:a1c|hba1c|hemoglobin a1c)\b',q)
    if (claim and lab and 'paid claim' in q and 'received claim' in q and 'version' in q
            and count_phrase(re.sub(r'\b[a-z]\d[a-z0-9](?:\.?[a-z0-9]{1,4})?\b','code',wording),
                             'paid claim diabetes diagnosis code member hemoglobin version lab')):
        header = """SELECT record_id,payer_claim_id,patient_id,service_from,principal_diagnosis_received,
            final_status,final_sequence,version_status FROM payer_claim
            WHERE upper(payer_claim_id)=:claim AND last_available_date<=:cutoff"""
        params = dict(claim=claim,cutoff=as_of)
        headers = db.execute(header,params).fetchmany(2)
        if len(headers)!=1 or not headers[0][3] or not headers[0][4] or headers[0][5]!='paid':
            return None
        _,_,patient,service,*_ = headers[0]
        # Without an explicit year, tie the lab month to the named claim's service year.
        start,end = month_window(service,lab['month'],lab['year'] or service[:4])
        if start>as_of:
            return None
        sql = f"""WITH h AS ({header})
            SELECT h.record_id,h.payer_claim_id,h.principal_diagnosis_received,h.final_status,h.final_sequence,
                h.version_status,m.record_id,m.value,m.unit,m.event_date
            FROM h JOIN measurement m USING(patient_id)
            WHERE h.patient_id=:patient AND {MEASURED}
            AND lower(m.result_status) IN ('final','corrected','amended')
            AND coalesce(m.value_censor,'') IN ('','=')
            ORDER BY m.event_date,m.record_id"""
        return ('named_paid_claim_version_and_a1c',sql,dict(params,start=start,end=min(end,as_of),patient=patient),
            ('claim_record','observation'),['Claim record','Claim','Diagnosis as received','Final status',
                                          'Last adjudication sequence','Version status','Observation','A1c','Units','Lab date'])
    posting = re.search(r'\bposted in '+MONTH_REF+r'\b',q)
    service = re.search(r'\bagainst '+MONTH_REF+r'\s+service\b',q)
    if (posting and service and 'negative payment' in q and 'remittance' in q
            and count_phrase(q,'claim negative payment posted against service amount taken back point remittance row not bill')):
        start,end = month_window(as_of,posting['month'],posting['year'])
        service_start,service_end = month_window(end,service['month'],service['year'])
        if not service_end<start<=as_of:
            return None
        return ('cross_month_negative_remittances',"""SELECT payer_claim_id,record_id,paid_date,service_from,paid_cents
            FROM payer_adjudication WHERE paid_cents<0 AND paid_date BETWEEN :start AND :end
            AND service_from BETWEEN :service_start AND :service_end AND available_date<=:cutoff
            ORDER BY paid_date,payer_claim_id,record_id""",
            dict(start=start,end=min(end,as_of),service_start=service_start,service_end=service_end,cutoff=as_of),
            ('record_id',),['Claim','Remittance record','Posting date','Service date','Signed cents'])
    code = EXACT_CODE.search(question)
    service = re.search(r'\b'+MONTH_REF+r'[- ]service claims\b',q)
    snapshot = re.search(r'\bas of (?:the )?('+bound_evidence.MONTH+r') (\d{1,2})(?:,? (20\d{2}))? snapshot\b',q)
    if (code and service and snapshot and 'distinct' in q and 'ended paid' in q and 'ended reversed' in q
            and count_phrase(EXACT_CODE.sub('carried code as received',q),
                             'distinct service claims carried code snapshot ended paid reversed')):
        requested = date(int(snapshot[3] or as_of[:4]),bound_evidence.MONTHS[snapshot[1]],int(snapshot[2])).isoformat()
        # The header's final_status describes this snapshot. Historical statuses need the event ledger.
        if requested!=as_of:
            return None
        start,end = month_window(as_of,service['month'],service['year'])
        if start>as_of:
            return None
        return ('received_diagnosis_claim_status',"""WITH claims AS (
            SELECT payer_id,payer_claim_id,min(final_status) AS status,count(DISTINCT final_status) AS variants,
                   count(*)-count(final_status) AS missing,json_group_array(record_id) AS records
            FROM payer_claim WHERE service_from BETWEEN :start AND :end AND last_available_date<=:cutoff
              AND (principal_diagnosis_received COLLATE BINARY=:code OR EXISTS (
                SELECT 1 FROM json_each(CASE WHEN json_valid(diagnosis_codes_received)
                    THEN diagnosis_codes_received ELSE '[]' END) WHERE value COLLATE BINARY=:code))
            GROUP BY payer_id,payer_claim_id)
            SELECT payer_id,payer_claim_id,status,records,variants,missing,count(*) OVER (),
                   count(CASE WHEN status='paid' THEN 1 END) OVER (),
                   count(CASE WHEN status='reversed' THEN 1 END) OVER ()
            FROM claims ORDER BY payer_id,payer_claim_id""",
            dict(start=start,end=min(end,as_of),cutoff=as_of,code=code[1]),('payer','claim'),
            ['Payer','Claim','Status','Original claim records'])
    return None


def two_months(question):
    """Accept two named calendar months, with an explicit or shared year."""
    if re.search(r'\b(?:fiscal|rolling|through)\b',question):
        return None
    refs = re.findall(r'\b('+'|'.join(structured_workflows.MONTHS)+r')\b(?:\s+(20\d{2}))?',question)
    explicit_years = set(structured_workflows.YEARS.findall(question))
    if len({name for name,_ in refs})!=2 or not explicit_years:
        return None
    if len(explicit_years)!=1 and any(not year for _,year in refs):
        return None
    default = next(iter(explicit_years))
    months = sorted({(int(year or default),structured_workflows.MONTHS[name]) for name,year in refs})
    if len(months)!=2:
        return None
    return [(date(year,month,1).isoformat(),date(year,month,monthrange(year,month)[1]).isoformat())
            for year,month in months]


def admission_months(question, args, months):
    if not ('admission dates' in question and 'inpatient' in question and 'completed' in question
            and count_phrase(question,'explain change inpatient volume board meeting completed admission admissions '
                             'unique admitted admission dates use both at have admission we')):
        return None
    (start,first_end),(second_start,end) = months
    params = dict(args,first_end=first_end,second_start=second_start)
    visits = """SELECT patient_id,event_date,status FROM visit
        WHERE type_concept='inpatient_admission' AND available_date<=:cutoff
        AND (event_date BETWEEN :start AND :first_end OR event_date BETWEEN :second_start AND :end)"""
    if 'both' in question and 'at all' in question:
        if not re.search(r'\bhow many\b.{0,35}\b'+date.fromisoformat(second_start).strftime('%B').lower()
                         +r'\b.{0,35}\bat all\b',question):
            return None
        return ('inpatient_admission_patient_overlap',f"""WITH v AS ({visits}), later AS (
            SELECT DISTINCT patient_id FROM v WHERE event_date BETWEEN :second_start AND :end
                AND status IN ('completed','in_progress'))
            SELECT count(CASE WHEN EXISTS(SELECT 1 FROM v a WHERE a.patient_id=later.patient_id
                      AND a.status='completed' AND a.event_date BETWEEN :start AND :first_end)
                   AND EXISTS(SELECT 1 FROM v b WHERE b.patient_id=later.patient_id
                      AND b.status='completed' AND b.event_date BETWEEN :second_start AND :end) THEN 1 END),
                   count(*) FROM later""",params,(),['Patients with a completed admission in both months',
                    date.fromisoformat(second_start).strftime('%B %Y')+' patients admitted'])
    if not (re.search(r'\bunique admitted (?:people|patients)\b',question) and 'both' not in question):
        return None
    return ('completed_inpatient_admissions_by_month',f"""WITH v AS ({visits}), m(start,end) AS (
        VALUES(:start,:first_end),(:second_start,:end))
        SELECT substr(m.start,1,7),count(v.event_date),count(DISTINCT v.patient_id)
        FROM m LEFT JOIN v ON v.status='completed' AND v.event_date BETWEEN m.start AND m.end
        GROUP BY m.start ORDER BY m.start""",params,('month',),['Month','Completed admissions','Distinct admitted patients'])


def month_comparison(question, db, args, months):
    result = admission_months(question,args,months)
    if result:
        return result
    first_end,second_start=months[0][1],months[1][0]
    first_month=date.fromisoformat(args['start']).strftime('%B').lower()
    second_month=date.fromisoformat(second_start).strftime('%B').lower()
    threshold = re.search(r'\begfr\s+below\s+(\d{1,3}(?:\.\d+)?)\b',question)
    if (threshold and 'both' in question and re.search(r'\blink\b.{0,30}\b'+second_month+r' results\b',question)
            and count_phrase(question,'egfr below both worklist link qualify')):
        return ('persistent_low_filtration',"""WITH v AS (
            SELECT m.patient_id,m.record_id,m.value,m.unit,m.event_date FROM measurement m WHERE m.concept='egfr'
            AND typeof(m.value) IN ('real','integer') AND m.available_date<=:cutoff
            AND coalesce(m.result_current,1)=1 AND m.excluded_reason IS NULL
            AND coalesce(m.value_canonical,m.value)<:threshold)
            SELECT n.patient_id,n.record_id,n.value,n.unit,n.event_date FROM v n
            WHERE n.event_date BETWEEN :second_start AND :end AND EXISTS (
                SELECT 1 FROM v o WHERE o.patient_id=n.patient_id AND o.event_date BETWEEN :start AND :first_end)
            ORDER BY n.patient_id,n.event_date,n.record_id""",
            dict(args,first_end=first_end,second_start=second_start,threshold=float(threshold[1])),
            ('observation',),['Patient','Observation','eGFR','Units','Date'])
    if ('roster' not in question or 'move from' not in question or 'direction' not in question
            or not re.search(r'\b'+first_month+r'\b.+\bfrom\b.+\b'+second_month+r'\b',question)):
        return None
    rows=db.execute("""SELECT DISTINCT attribution_practice_id FROM member_month
        WHERE month IN (substr(:start,1,7),substr(:end,1,7)) AND attribution_practice_id IS NOT NULL""",args)
    practices=[row[0] for row in rows if re.search(r'(?<!\w)'+re.escape(row[0].casefold())+r'(?!\w)',question)]
    if len(practices)!=2:
        return None
    named = re.sub('|'.join(re.escape(p.casefold()) for p in practices),' practice ',question)
    if not count_phrase(named,'roster move practice other way around direction'):
        return None
    return ('attribution_roster_transitions',"""WITH moves AS (
        SELECT l.patient_id,l.attribution_practice_id AS origin,n.attribution_practice_id AS destination
        FROM member_month l JOIN member_month n ON l.patient_id=n.patient_id AND l.payer_id=n.payer_id
        WHERE l.month=substr(:start,1,7) AND n.month=substr(:end,1,7)
          AND l.record_id IN (SELECT record_id FROM record WHERE available_date<=:cutoff)
          AND n.record_id IN (SELECT record_id FROM record WHERE available_date<=:cutoff)),
        pairs(origin,destination) AS (VALUES(:one,:two),(:two,:one))
        SELECT p.origin,p.destination,count(DISTINCT m.patient_id) FROM pairs p LEFT JOIN moves m
        ON p.origin=m.origin AND p.destination=m.destination GROUP BY p.origin,p.destination ORDER BY p.origin""",
        dict(args,one=practices[0],two=practices[1]),('origin','destination'),
        ['Earlier roster practice','Later roster practice','Distinct members who moved'])


def single_claim(question, db, args):
    claims = CLAIM_ID.findall(question)
    if len(claims) != 1:
        return None
    q = CLAIM_ID.sub('claim',question).lower()
    header = """SELECT p.record_id,p.payer_claim_id,p.final_status,p.principal_diagnosis_received,
        p.patient_id FROM payer_claim p WHERE upper(p.payer_claim_id)=:claim
        AND p.last_available_date<=:cutoff AND
          (p.service_from BETWEEN :start AND :end OR
           p.first_available_date BETWEEN :start AND :end OR p.last_available_date BETWEEN :start AND :end)"""
    params = dict(args,claim=claims[0].upper())
    paid_and_code = re.search(A1C,q) and 'received claim' in q and 'code' in q and count_phrase(
        re.sub(r'\be11(?:\.?9)\b','code',q),
        'paid claim diabetes code member s a1c hemoglobin version lab')
    money_and_code = 'diagnosis code' in q and 'dollar amount' in q and count_phrase(
        q,'m claim contacting payer close paid denied reversed dollar amount pay diagnosis code came header')
    if money_and_code:
        header = header.replace('p.patient_id FROM','p.paid_cents,p.patient_id FROM')
    heads = db.execute(header,params).fetchmany(2)
    if len(heads) != 1:
        return None
    params['patient'] = heads[0][-1]
    if money_and_code and all(heads[0][i] is not None for i in (2,3,4)):
        return ('named_claim_header_payment',header,params,('header_record',),
                ['Claim record','Claim','Final status','Diagnosis as received','Payer-paid cents','Patient'])
    if paid_and_code and heads[0][2]=='paid' and heads[0][3]:
        sql = f"""WITH head AS ({header})
        SELECT h.record_id,h.payer_claim_id,h.principal_diagnosis_received,m.record_id,m.value,m.unit,m.event_date
        FROM head h JOIN measurement m ON h.patient_id=m.patient_id
        WHERE h.patient_id=:patient AND {MEASURED} ORDER BY m.event_date,m.record_id"""
        return ('named_claim_code_and_laboratory_result',sql,params,('claim_record','observation'),
                ['Claim record','Claim','Diagnosis as received','Observation','A1c','Units','Lab date'])
    if (re.search(A1C,q) and 'paid' in q and count_phrase(q,
            'm reconciling chart claim header paid member s a1c hemoglobin lab test clinical')):
        sql = f"""WITH head AS ({header})
        SELECT h.record_id,h.payer_claim_id,h.final_status,m.record_id,m.value,m.unit,m.event_date
        FROM head h JOIN measurement m ON h.patient_id=m.patient_id
        WHERE h.patient_id=:patient AND {MEASURED} ORDER BY m.event_date,m.record_id"""
        return ('named_claim_and_laboratory_result',sql,params,('claim_record','observation'),
                ['Claim record','Claim','Status','Observation','A1c','Units','Lab date'])
    if ('status' in q and 'diagnosis code' in q and count_phrase(q,
            'happened claim final status diagnosis code exactly cite header tell')):
        return ('named_received_claim_header',header,params,('header_record',),
                ['Claim record','Claim','Final status','Diagnosis as received','Patient'])
    return None


def roster(question, db, args):
    if not re.search(r'\b(?:roster|attribution)\b',question) or 'assigned' not in question:
        return None
    labels = [row[0] for row in db.execute(
        "SELECT DISTINCT attribution_practice_id FROM enrollment_span WHERE attribution_practice_id IS NOT NULL")]
    practices = [label for label in labels if re.search(r'(?<![\w-])'+re.escape(label.lower())+r'(?![\w-])',question)]
    if not 1<= len(practices) <= 4:
        return None
    stripped = question
    for label in practices:
        stripped = stripped.replace(label.lower(),' ')
    if not count_phrase(stripped,'assigned attribution versus vs compared payer roster practice panel unique distinct'):
        return None
    params = dict(args)
    choices = structured_workflows.placeholders(params,'practice',sorted(practices))
    return ('received_practice_roster',f"""SELECT attribution_practice_id,count(DISTINCT patient_id)
        FROM enrollment_span WHERE attribution_practice_id IN ({choices})
        AND coverage_start<=:end AND (coverage_end IS NULL OR coverage_end>=:start)
        AND available_date<=:cutoff GROUP BY attribution_practice_id ORDER BY attribution_practice_id""",
        params,('practice',),['Practice','Attributed patients'])


def claims(question, args, day):
    if ('net' in question and 'posted' in question and 'payment rows' in question and 'negative' in question
            and count_phrase(question,'payer pay net payment rows posted offsets original negative')):
        return ('net_posted_payer_payments',"""SELECT count(*),sum(paid_cents),count(CASE WHEN paid_cents<0 THEN 1 END),
            count(CASE WHEN paid_cents IS NULL THEN 1 END)
            FROM payer_adjudication WHERE paid_date BETWEEN :start AND :end AND available_date<=:cutoff""",
            args,(),['Posted payment rows','Net payer-paid cents','Negative rows','Rows without a paid amount'])
    if (day and re.search(r'\breversals?\b',question) and re.search(r'\bclaims?\b',question)
            and count_phrase(question,'i need tie out reversal reversals batch claims claim took money back '
                                      'much on each posted adjudication dollars amounts')):
        return ('posted_negative_claim_events',"""SELECT a.claim_id,a.payer_paid_delta_cents,a.record_id
            FROM claim_adjudication a WHERE a.event_date=:day AND a.payer_paid_delta_cents<0
            AND a.event_date<=:cutoff ORDER BY a.claim_id,a.record_id""",
            dict(args,day=day),('claim_record',),['Claim','Signed payer-paid cents','Adjudication record'])
    if ('signed' in question and re.search(r'\b(?:net|sum|total)\b',question) and
            count_phrase(question,'reconciliation reconcile net sum signed payer paid amounts medical '
                                  'adjudication ledger reduced payments payment delta dollars dollars cents')):
        return ('net_signed_medical_payments',"""SELECT 'Received medical adjudication',count(*),
            sum(paid_cents),sum(paid_cents<0),sum(paid_cents IS NULL)
            FROM payer_adjudication WHERE adjudication_date BETWEEN :start AND :end AND available_date<=:cutoff
            AND lower(coalesce(claim_type,'')) NOT IN ('pharmacy','rx')
            UNION ALL
            SELECT 'Normalized medical payment deltas',count(*),sum(payer_paid_delta_cents),
                   sum(payer_paid_delta_cents<0),sum(payer_paid_delta_cents IS NULL)
            FROM claim_adjudication WHERE event_date BETWEEN :start AND :end AND event_date<=:cutoff
            AND claim_source IN ('medical_claims','payer_medical_claims')""",
            args,('basis',),['Ledger basis','Entries','Net payer-paid cents','Negative entries','Unknown paid amount'])
    return None


def pantry_outcomes(question, args):
    if not ('pantry notes' in question and 'picking up' in question and 'referral sent' in question
            and 'declined' in question and count_phrase(question,
                'pantry notes reported picking pick up food referral sent without pickup declined cite underlying '
                'three outcomes')):
        return None
    sql = """SELECT patient_id,record_id,trim(json_extract(payload,'$.text'))
        FROM record WHERE stream='notes' AND patient_id IS NOT NULL
          AND event_date BETWEEN :start AND :end AND available_date<=:cutoff
          AND instr(lower(json_extract(payload,'$.text')),'pantry')>0
        ORDER BY patient_id,event_date,record_id"""
    return ('reported_pantry_outcomes',sql,args,('record_id',),['Patient','Note','Source text'])


def discharge(question, args):
    q = question
    post_discharge_call = FOLLOW_UP_CALL.search(q)
    if not (('discharg' in q and 'inpatient' in q) or 'index discharg' in q or post_discharge_call):
        return None
    if ('full 30-day follow-up' in q and 'another inpatient admission within 30 days' in q
            and count_phrase(q,'inpatient discharges full day follow followup cutoff share another admission '
                             'within days numerator denominator only we')):
        return ('observed_readmission_window',f"""WITH scoped AS ({INDEX})
            SELECT count(*),count(CASE WHEN julianday(:cutoff)-julianday(s.discharge_date)>=30 THEN 1 END),
                count(CASE WHEN EXISTS(SELECT 1 FROM visit v WHERE v.patient_id=s.patient_id
                    AND v.type_concept='inpatient_admission' AND v.status='completed' AND v.available_date<=:cutoff
                    AND v.event_date<=:cutoff AND julianday(v.event_date)-julianday(s.discharge_date) BETWEEN 1 AND 30)
                    THEN 1 END) FROM scoped s""",args,(),['Index discharges','Discharges with full follow-up',
                                                          'Observed discharges with a readmission'])
    if ('readmission rate' in q and re.search(r'\b(?:30|thirty)[ -]day\b',q) and FREEZE.search(q)
            and count_phrase(FREEZE.sub(' at the freeze',q),'we can final day readmission rate discharges data freeze '
                                        'owe follow up followup time index discharge thirty inpatient')):
        return ('readmission_window_maturity',f"""WITH scoped AS ({INDEX})
            SELECT count(*),count(CASE WHEN julianday(:cutoff)-julianday(discharge_date)>=30 THEN 1 END)
            FROM scoped""",args,(),['Index discharges','Discharges with 30 days elapsed'])
    interval = (re.search(r'\bwithin\s+'+DAYS+r'\s+(?:calendar\s+)?days?\b',q)
                or re.search(r'\b(?:calendar )?days? 1 through '+DAYS+r'\b',q))
    week = re.search(r'\bwithin (?:a|one) week\b',q)
    if not (interval or week):
        return None
    duration = (int(interval[1]) if interval[1].isdigit() else int(structured_workflows.NUMBER_WORDS[interval[1]])) if interval else 7
    if not 1<=duration<=90:
        return None
    params = dict(args,days=duration)
    if (post_discharge_call and 'documented completed call' in q and 'attempt' in q and 'scheduled call' in q
            and 'only' in q and count_phrase(q,'m auditing post discharge discharged calls call documented completed '
                             'within days day attempt scheduled separate groups follow only window')):
        sql = f"""WITH scoped AS ({INDEX}), patients AS (
            SELECT patient_id,max(discharge_date) AS last_discharge FROM scoped GROUP BY patient_id),
          relevant AS (
            SELECT DISTINCT s.patient_id,r.record_id,trim(json_extract(r.payload,'$.text')) AS body
            FROM scoped s JOIN record r ON r.patient_id=s.patient_id AND r.stream='notes'
            WHERE r.available_date<=:cutoff AND r.event_date<=:cutoff
              AND julianday(r.event_date)-julianday(s.discharge_date) BETWEEN 1 AND :days
              AND (lower(json_extract(r.payload,'$.note_type'))='transition_follow_up_note'
                OR (lower(json_extract(r.payload,'$.text')) LIKE '%discharg%'
                    AND (lower(json_extract(r.payload,'$.text')) LIKE '%call%'
                      OR lower(json_extract(r.payload,'$.text')) LIKE '%telephone%'
                      OR lower(json_extract(r.payload,'$.text')) LIKE '%phone%'))))
          SELECT p.patient_id,r.record_id,r.body,julianday(:cutoff)-julianday(p.last_discharge)>=:days
          FROM patients p LEFT JOIN relevant r USING (patient_id) ORDER BY p.patient_id,r.record_id"""
        return ('post_discharge_call_completion_and_attempts',sql,params,('patient','record_id'),
                ['Patient','Note','Source text','Full observation window'])
    if (re.search(r'\bcompleted primary care (?:visit|encounter)\b',q) and 'after discharge' in q and count_phrase(q,
            'inpatient discharges a completed primary care visits visit encounter within seven calendar days discharge '
            'as well index including repeat stay qualifies')):
        sql = f"""WITH scoped AS ({INDEX})
            SELECT count(*),count(CASE WHEN EXISTS(SELECT 1 FROM visit v WHERE v.patient_id=s.patient_id
              AND v.type_concept='primary_care_visit' AND v.status='completed' AND v.available_date<=:cutoff
              AND julianday(v.event_date)-julianday(s.discharge_date) BETWEEN 1 AND :days) THEN 1 END)
            FROM scoped s"""
        return ('completed_post_discharge_primary_care',sql,params,(),['Inpatient discharges','Completed primary care'])
    if ('phone call' in q and ('share' in q or 'percent' in q) and count_phrase(q,
            'share percent percentage discharged inpatient care had follow up followup phone telephone call '
            'within week one completed discharges days')):
        # Select actual note sentences in SQL. Distinguish a completed call from
        # a documented attempt, plan, failed call or inferred encounter.
        sql = f"""WITH scoped AS ({INDEX}), relevant AS (
            SELECT DISTINCT s.patient_id,r.record_id,trim(json_extract(r.payload,'$.text')) AS body
            FROM scoped s JOIN record r ON r.patient_id=s.patient_id AND r.stream='notes'
              AND r.available_date<=:cutoff
              AND julianday(r.event_date)-julianday(s.discharge_date) BETWEEN 1 AND :days)
            SELECT p.patient_id,n.record_id,n.body
            FROM (SELECT DISTINCT patient_id FROM scoped) p LEFT JOIN relevant n ON n.patient_id=p.patient_id
            ORDER BY p.patient_id,n.record_id"""
        return ('documented_post_discharge_calls',sql,params,(),['Patient','Note','Source text'])
    return None


def pantry_status(text):
    if not text:
        return None
    spans = note_sentences.split(text)
    if len(spans)==1 and re.fullmatch(
            r'(?:the )?patient (?:reported|said|stated)(?: that)? (?:they |he |she )?(?:had )?'
            r'picked up (?:food|groceries) (?:from|at) (?:the |a )?(?:food )?pantry[.!]?',spans[0],re.I):
        return 'Reported pickup'
    if len(spans)==1 and re.fullmatch(r'(?:the )?patient declined (?:a |the )?(?:food )?pantry referral[.!]?',
                                      spans[0],re.I):
        return 'Declined referral'
    if len(spans)==2 and all(any(re.fullmatch(pattern,span,re.I) for span in spans) for pattern in (
            r'(?:the )?(?:worker|nurse|team|care manager|social worker) (?:sent|placed) (?:a |the )?(?:food )?pantry referral[.!]?',
            r'(?:the )?patient (?:had not|has not|did not) pick(?:ed)? up (?:food|groceries)(?: when reached| yet)?[.!]?')):
        return 'Referral sent without pickup'
    return None


def call_status(text):
    if not text:
        return None
    who = r'(?:(?:the )?(?:nurse|care manager|clinician|team) )?'
    words = r'(?:telephone|phone)'
    if re.fullmatch(who+rf'completed (?:a |the )?(?:{words} follow[- ]up|follow[- ]up (?:{words} )?call)'
                         r'(?: after discharge)?[.!]?',text,re.I):
        return 'Completed call'
    if re.fullmatch(who+r'called(?: once| twice| \d+ times)? and left (?:a )?voicemail'
                         r'(?:[;,.] (?:the )?patient did not answer)?[.!]?',text,re.I):
        return 'Attempt or scheduled only'
    if re.fullmatch(who+r'scheduled (?:a |the )?(?:follow[- ]up )?call[;,.] '
                         r'no call was completed(?: as of this note)?[.!]?',text,re.I):
        return 'Attempt or scheduled only'
    return None


def note_outcomes(name, rows, args):
    pantry = name=='reported_pantry_outcomes'
    classifier = pantry_status if pantry else call_status
    by_person, evidence = {}, []
    for patient,record,text,*context in rows:
        if context and not context[0]:
            return None  # A person-level "only" requires a full post-discharge window.
        if record is None:
            continue
        status=classifier(text)
        if status is None:
            return None  # An in-scope ambiguous note must not silently lower a count.
        by_person.setdefault(patient,set()).add(status)
        evidence.append((patient,status,record,text))
    if pantry:
        if any(len(statuses)>1 for statuses in by_person.values()):
            return None
        completed, sent, declined = (sum(kind in outcomes for outcomes in by_person.values()) for kind in (
            'Reported pickup','Referral sent without pickup','Declined referral'))
        lead = (f'{completed} reported picking up food, {sent} had a pantry referral sent without '
                f'a documented pickup, and {declined} declined a referral.')
        lead = 'Counting distinct patients, '+lead
    else:
        completed = sum('Completed call' in statuses for statuses in by_person.values())
        attempts = len(by_person)-completed
        lead = (f'Within {args["days"]} calendar days after discharge, {completed} distinct patients had a documented '
                f'completed call and {attempts} had only an attempted or scheduled call.')
    return lead,evidence


def population(question, db, args):
    q = question
    if ('completed inpatient admissions' in q and 'patients' in q and count_phrase(q,
            'completed inpatient admissions admission did we accounted have dashboard')):
        return ('completed_inpatient_admission_grains',"""SELECT count(*),count(DISTINCT patient_id)
            FROM visit WHERE type_concept='inpatient_admission' AND status='completed'
            AND event_date BETWEEN :start AND :end AND available_date<=:cutoff""",
            args,(),['Completed admissions','Distinct patients'])
    diagnosed = 'type 2 diabetes' in q and bool(re.search(r'\b(?:documented|recorded|diagnosis)\b',q))
    inclusive = re.search(r'\bat or above\s+(\d{1,2}(?:\.\d+)?)\s*(?:%|percent\b)',q)
    if (diagnosed and inclusive and re.search(A1C,q) and count_phrase(q,
            'among type diabetes diagnosis hemoglobin numeric tested above percent size starting group')):
        return ('documented_diabetes_a1c_denominators',f"""WITH dx AS ({DIABETES}), a AS (
            SELECT m.patient_id,max(coalesce(m.value_canonical,m.value)) AS a1c FROM measurement m
            WHERE {MEASURED} AND coalesce(m.unit_canonical,m.unit)='%' GROUP BY m.patient_id)
            SELECT count(*),count(a.a1c),count(CASE WHEN a.a1c>=:threshold THEN 1 END)
            FROM dx LEFT JOIN a USING(patient_id)""",dict(args,threshold=float(inclusive[1])),(),
            ['Documented type 2 diabetes','Of those, with numeric A1c','Of those tested, at or above threshold'])
    if ('type 2 diabetes' in q and re.search(A1C,q) and 'both' in q and count_phrase(q,
            'type diabetes a1c hba1c hemoglobin checked that both number numbers')):
        return ('documented_diabetes_and_a1c',f"""WITH dx AS (
            SELECT DISTINCT patient_id FROM condition WHERE is_diagnosis=1 AND upper(icd10) LIKE 'E11%'
            AND event_date BETWEEN :start AND :end AND available_date<=:cutoff)
            SELECT count(*),count(CASE WHEN EXISTS(SELECT 1 FROM measurement m WHERE m.patient_id=dx.patient_id
                 AND {MEASURED}) THEN 1 END) FROM dx""",
            args,(),['Patients with documented type 2 diabetes','Of those, patients with A1c'])
    threshold = re.search(r'\b(?:above|over)\s+(\d{1,2}(?:\.\d+)?)\s*(?:%|percent\b)',q)
    if (diagnosed and threshold and re.search(A1C,q) and count_phrase(q,
            'type diabetes diagnosis a1c hba1c hemoglobin above over percent follow followup list should only '
            'qualify qualifying original pull threshold worklist')):
        return ('diagnosed_diabetes_a1c_strict_threshold',f"""WITH dx AS ({DIABETES})
            SELECT DISTINCT m.patient_id,m.record_id,m.value,m.unit,m.event_date
            FROM dx JOIN measurement m USING(patient_id) WHERE {MEASURED}
            AND coalesce(m.value_canonical,m.value)>:threshold AND coalesce(m.unit_canonical,m.unit)='%'
            ORDER BY m.patient_id,m.event_date,m.record_id""",dict(args,threshold=float(threshold[1])),
            ('observation',),['Patient','Observation','A1c','Units','Date'])
    if (threshold and re.search(A1C,q) and 'patients' in q and count_phrase(q,
            'a1c hba1c hemoglobin above should following follow up qualifying lab threshold')):
        return ('a1c_strict_threshold',f"""SELECT DISTINCT m.patient_id,m.record_id,m.value,m.unit,m.event_date
            FROM measurement m WHERE {MEASURED}
            AND coalesce(m.value_canonical,m.value)>:threshold AND coalesce(m.unit_canonical,m.unit)='%'
            ORDER BY m.patient_id,m.event_date,m.record_id""",
            dict(args,threshold=float(threshold[1])),('observation',),['Patient','Observation','A1c','Units','Date'])
    age = re.search(r'\b(\d{1,3}) (?:or older|and over)\b',q)
    if ('medicare' in q and age and 'date of birth' in q and 'roster' in q and args['start'][:7]==args['end'][:7]
            and count_phrase(q,'using date birth medicare members older over age roster count out')):
        return ('medicare_roster_by_birth_date',"""WITH roster AS (
            SELECT DISTINCT patient_id FROM member_month WHERE month=substr(:start,1,7)
              AND lower(line_of_business)='medicare')
            SELECT count(CASE WHEN date(p.birth_date,'+'||:age||' years')<=:end THEN 1 END),
                   count(*),count(CASE WHEN p.birth_date IS NULL OR date(p.birth_date) IS NULL THEN 1 END)
            FROM roster LEFT JOIN patient p USING(patient_id)""",
            dict(args,age=int(age[1])),(),['At least the requested age','Distinct Medicare members','Missing valid birth date'])
    if ('primary care visits' in q and 'completed' in q and re.search(r'\bcancell?ed\b',q)
            and count_phrase(q,'completed primary care visits visit cancelled canceled unique')):
        return ('primary_care_completion_and_cancellation',"""SELECT
            count(CASE WHEN status='completed' THEN 1 END),
            count(CASE WHEN status IN ('cancelled','canceled') THEN 1 END),
            count(DISTINCT CASE WHEN status='completed' THEN patient_id END)
            FROM visit WHERE type_concept='primary_care_visit' AND event_date BETWEEN :start AND :end
              AND available_date<=:cutoff""",args,(),['Completed primary care visits','Cancelled primary care visits',
                                                     'Distinct patients with a completed visit'])
    if (re.search(r'\bcompleted (?:ed|emergency department) visit\b',q) and 'also' in q
            and 'completed' in q and 'inpatient admission' in q and count_phrase(q,
            'distinct completed ed emergency department visit inpatient admission same overlap enough')):
        return ('completed_ed_and_admission_overlap',"""WITH scoped AS (
            SELECT DISTINCT patient_id,type_concept FROM visit WHERE status='completed'
            AND event_date BETWEEN :start AND :end AND available_date<=:cutoff
            AND type_concept IN ('emergency_visit','inpatient_admission'))
            SELECT count(*),count(CASE WHEN EXISTS(
                SELECT 1 FROM scoped ip WHERE ip.patient_id=ed.patient_id AND ip.type_concept='inpatient_admission')
                THEN 1 END) FROM scoped ed WHERE ed.type_concept='emergency_visit'""",
            args,(),['Distinct patients with a completed ED visit','Of those, with a completed inpatient admission'])
    if ('roster' in q and 'proportion' in q and 'medicare' in q and 'commercial' in q and
            args['start'][:7]==args['end'][:7] and count_phrase(q,
            'roster proportion distinct members enrolled medicare versus commercial both numerators common denominator')):
        return ('roster_line_of_business_proportions',"""SELECT
            count(DISTINCT CASE WHEN lower(line_of_business)='medicare' THEN patient_id END),
            count(DISTINCT CASE WHEN lower(line_of_business)='commercial' THEN patient_id END),count(DISTINCT patient_id)
            FROM member_month WHERE month=substr(:start,1,7)""",
            args,(),['Medicare members','Commercial members','All distinct members'])
    if ('medicare' in q and age and args['end']==args['cutoff'] and args['start'][:7]==args['end'][:7]
            and count_phrase(q,'listed medicare older over age snapshot')):
        return ('snapshot_medicare_enrollees_by_age',"""SELECT count(DISTINCT p.patient_id)
            FROM patient p JOIN member_month m USING (patient_id)
            WHERE m.month=substr(:start,1,7) AND lower(m.line_of_business)='medicare'
            AND p.age_latest>=:age""",dict(args,age=int(age[1])),(),['Medicare patients'])
    return roster(q,db,args)


def response(question, name, columns, rows, args):
    method = 'Matched the requested grain and calendar scope to the received source tables.'
    dates = f"Reporting period {args['start']} through {args['end']}. Source cutoff {args['cutoff']}."
    people = [args['patient']] if 'patient' in args else None
    citations = []
    if name == 'named_received_claim_header':
        record, claim, status, code, _ = rows[0]
        lead = f'{claim} has final status {status}. The diagnosis code as received is {code}.'
        citations = [record]
    elif name == 'claim_payment_at_close_and_after_adjustment':
        earlier = [row for row in rows if row[4]<=args['close']]
        later = [row for row in rows if row[4]>args['close']]
        if (not earlier or not later or any(row[5] is None for row in rows)
                or not any(row[3] and args['start']<=row[3]<=args['end'] for row in later)
                or (args['require_two'] and (len(earlier)!=1 or len(later)!=1))):
            return None
        before = sum(row[5] for row in earlier)
        adjustment = sum(row[5] for row in later)
        lead = (f'{args["claim"]} had USD {before/100:,.2f} in payer-paid amounts visible at the '
                f'{args["close"]} close. The subsequent adjustment was USD {adjustment/100:+,.2f}, '
                f'leaving net payer-paid USD {(before+adjustment)/100:,.2f}.')
        citations = [row[0] for row in rows]
        method = 'Summed distinct original adjudication payments using the availability clock at close and the posting window for the adjustment.'
    elif name == 'named_paid_claim_version_and_a1c':
        record,claim,code,status,sequence,version,observation,value,unit,day = rows[0]
        if not (sequence and version and unit):
            return None
        lead = (f'{claim} recorded {code} exactly as received. The claim is {status}, version status {version}, '
                f'last adjudication sequence {sequence}. The member’s A1c was {value:g} {unit} on {day}.')
        citations = [record,observation]
    elif name == 'cross_month_negative_remittances':
        month=date.fromisoformat(args['service_start']).strftime('%B %Y')
        lead = ('Negative payments against '+month+' service: '+', '.join(
            f'{claim} took back USD {abs(cents)/100:,.2f} on {posted}' for claim,_,posted,_,cents in rows)+'.') if rows else (
            f'No negative payments were posted in the requested period against {month} service.')
        citations = [row[1] for row in rows]
    elif name == 'received_diagnosis_claim_status':
        if any(variants!=1 or missing or not all(json.loads(records))
               for _,_,_,records,variants,missing,*_ in rows):
            return None
        count,paid,reversed_count = rows[0][-3:] if rows else (0,0,0)
        lead = (f'{count} distinct claims for the service period carried {args["code"]} exactly as received. '
                f'As of {args["cutoff"]}, {paid} ended paid and {reversed_count} ended reversed.')
        rows = [(payer,claim,status,', '.join(json.loads(records))) for payer,claim,status,records,*_ in rows]
        citations = [rid for row in rows for rid in row[-1].split(', ')]
    elif name in ('reported_pantry_outcomes','post_discharge_call_completion_and_attempts'):
        observed=note_outcomes(name,rows,args)
        if observed is None:
            return None
        lead,rows=observed
        columns=['Patient','Documented outcome','Original note','Source text']
        citations=[row[2] for row in rows]
        method = 'Counted distinct patients from original notes within the requested scope, preserving reported events and uncompleted plans.'
    elif name == 'named_claim_header_payment':
        record,claim,status,code,cents,_=rows[0]
        lead = f'{claim} closed as {status}, with USD {cents/100:,.2f} payer-paid. The received diagnosis code was {code}.'
        citations = [record]
    elif name == 'named_claim_code_and_laboratory_result':
        record,claim,code,observation,value,unit,day=rows[0]
        lead = f'{claim} recorded the diagnosis code {code} as received. The member’s A1c was {value:g}{unit} on {day}.'
        citations = [record,observation]
    elif name == 'named_claim_and_laboratory_result':
        record, claim, status, observation, value, unit, day = rows[0]
        lead = f'{claim} has final status {status}. The same member’s recorded A1c was {value:g} {unit} on {day}.'
        citations = [record,observation]
    elif name == 'net_signed_medical_payments':
        if not rows[0][1] or any(row[-1] for row in rows):
            return None
        totals = [f'{basis}: net ${net/100:,.2f} from {count} entries, {neg} reducing payments.'
                  for basis,count,net,neg,_ in rows if count]
        lead = ' '.join(totals)
        method = 'The received signed payer amounts and the normalized warehouse deltas are labeled with their separate bases.'
    elif name == 'posted_negative_claim_events':
        lead = ('Posted reversals on '+args['day']+': '+', '.join(f'{claim}: -${abs(cents)/100:,.2f}'
                for claim,cents,_ in rows)+'.') if rows else 'No negative claim payment events were recorded for '+args['day']+'.'
        citations = [row[-1] for row in rows]
    elif name == 'received_practice_roster':
        lead = '. '.join(f'{label}: {count} patients' for label,count in rows)+'.'
    elif name == 'readmission_window_maturity':
        total,mature = rows[0]
        lead = f'{total} index discharges. {mature} had 30 days of follow-up at the {args["cutoff"]} freeze.'
        if mature<total:
            lead += f' No final 30-day rate yet. {total-mature} still need follow-up time.'
        elif total:
            return None  # The caller requested the rate, which requires another verified calculation.
        else:
            lead += ' A rate is undefined with zero discharges.'
    elif name == 'observed_readmission_window':
        total,mature,returned=rows[0]
        if mature<total:
            lead = (f'{mature} of {total} index discharges have a full 30-day window. '
                    f'{returned} of {total} have an observed readmission so far. The final share is unresolved.')
        elif total:
            lead = f'All {total} index discharges had full 30-day follow-up. {returned}/{total} ({100*returned/total:.1f}%) had a readmission.'
        else:
            lead = 'No eligible index discharges. The readmission share is undefined.'
    elif name == 'completed_inpatient_admissions_by_month':
        lead = ' '.join(f'{date.fromisoformat(month+"-01").strftime("%B %Y")}: {visits} completed admissions '
                        f'and {people} distinct admitted patients.' for month,visits,people in rows)
    elif name == 'attribution_roster_transitions':
        lead = ' '.join(f'{origin} to {destination}: {count} distinct members.'
                        for origin,destination,count in rows)
    elif name == 'persistent_low_filtration':
        lead = f'{len({row[0] for row in rows})} distinct patients had eGFR below {args["threshold"]:g} in both months.'
        citations = [row[1] for row in rows]
    elif name == 'net_posted_payer_payments':
        count,cents,negative,missing=rows[0]
        if missing:
            return None
        lead = f'Net payer payments posted were USD {(cents or 0)/100:,.2f}. {negative} of {count} posted rows were negative.'
    elif name == 'medicare_roster_by_birth_date':
        qualified,total,unknown=rows[0]
        lead = f'{qualified} of {total} distinct Medicare members were {args["age"]} or older as of {args["end"]}.'
        if unknown:
            lead += f' Age was unknown for {unknown} members without a valid date of birth.'
    elif name == 'roster_line_of_business_proportions':
        medicare,commercial,total=rows[0]
        lead = (f'Medicare: {medicare}/{total} ({100*medicare/total:.1f}%). '
                f'Commercial: {commercial}/{total} ({100*commercial/total:.1f}%).' if total else
                'There were zero distinct roster members. Both proportions are undefined.')
    elif name in ('a1c_strict_threshold','diagnosed_diabetes_a1c_strict_threshold'):
        count = len({row[0] for row in rows})
        people_label = 'patient' if count==1 else 'patients'
        population = ' with documented type 2 diabetes' if name.startswith('diagnosed_') else ''
        lead = f'{count} {people_label}{population} had a recorded A1c above {args["threshold"]:g}%.'
        if count:
            lead += ' Qualifying results: '+', '.join(f'{row[2]:g}{row[3]} on {row[4]}' for row in rows)+'.'
        citations = [row[1] for row in rows]
    elif name == 'documented_post_discharge_calls':
        total = len({row[0] for row in rows})
        completed = [row for row in rows if row[2] and re.fullmatch(
            r'(?:(?:The )?(?:nurse|care manager|clinician|team) )?completed (?:a )?'
            r'(?:telephone|phone) follow[- ]up(?: after discharge)?[.!]?',row[2],re.I)]
        # Ambiguous narratives do not support a closed denominator.
        if any(row[2] and row not in completed for row in rows):
            return None
        found = len({row[0] for row in completed})
        lead = (f'{found} of {total} discharged patients ({100*found/total:g}%) had a documented completed phone follow-up '
                f'within {args["days"]} days.') if total else 'No eligible discharged patients. The share is undefined.'
        rows = completed
        citations = [row[1] for row in completed]
    elif name == 'snapshot_medicare_enrollees_by_age':
        lead = f'{rows[0][0]} Medicare patients were age {args["age"]} or older at the snapshot.'
    else:
        lead = '. '.join(f'{label}: {value}' for label,value in zip(columns,rows[0]))+'.'
    output = primary_findings.deliver(question,people,name,{},None,f'{lead}\n\n{dates}',
        [primary_findings.table('Source results',columns,rows)],method)
    output['answer']['sources'] = list(dict.fromkeys(citations))
    return output


def ordinary_plan(question, db, as_of):
    q = question.lower().replace('’',"'")
    freeze = FREEZE.search(q)
    scoped = FREEZE.sub('',q)
    days, _ = bound_evidence.dates_in(question)
    day = next(iter(days)) if len(days)==1 and not freeze else None
    window = structured_workflows.period(scoped)
    readmission_cutoff = re.search(r'\bby the ([a-z]+ \d{1,2}(?:,? 20\d{2})?) cutoff\b',scoped)
    if readmission_cutoff and 'full 30-day follow-up' in scoped:
        service=readmission_cutoff.re.sub('',scoped)
        window=structured_workflows.period(service)
        if not day or not window or day<window[1]:
            return None
    named = CLAIM_ID.search(question)
    if not window and named and not days and not structured_workflows.MONTH.search(scoped):
        window = '0001-01-01', None
    months = two_months(scoped) if not day else None
    if months:
        window = months[0][0],months[1][1]
    roster_age = day and 'date of birth' in scoped and 'roster' in scoped and 'medicare' in scoped
    if roster_age:
        d = date.fromisoformat(day)
        if d.day!=monthrange(d.year,d.month)[1]:
            return None
        if set(structured_workflows.MONTH.findall(scoped)) != {d.strftime('%B').lower()}:
            return None
        window = d.replace(day=1).isoformat(), day
    if day and not (roster_age or readmission_cutoff):
        if window and not (window[0]<=day<=window[1]):
            return None
        window=(day,day)
    if not window or (not freeze and len(days)>2):
        return None
    if window[1] is None:
        window = window[0],as_of
    cutoff = day if readmission_cutoff else as_of
    if freeze:
        found,years = bound_evidence.dates_in(freeze[1])
        if not years:
            found,_ = bound_evidence.dates_in(freeze[1]+' '+window[1][:4])
        if len(found)!=1:
            return None
        cutoff = next(iter(found))
    if window[1]>cutoff or cutoff>as_of:
        return None
    args = dict(start=window[0],end=window[1],cutoff=cutoff)
    if months:
        return month_comparison(q,db,args,months)
    if named:
        return single_claim(question.replace('’',"'"),db,args)
    return claims(q,args,day) or discharge(q,args) or pantry_outcomes(q,args) or population(q,db,args)


def answer(question):
    """Claim only a first-turn request whose full source grain and calendar scope bind."""
    try:
        with closing(store.connect()) as db:
            as_of = store.as_of(db)
            plan = received_claim_operations(question,db,as_of) or ordinary_plan(question,db,as_of)
            if plan is None:
                return None
            name,sql,params,grain,columns = plan
            patient = params.get('patient')
            bounds = {key:params[key] for key in ('start','end','cutoff','close','service_start','service_end',
                                                 'claim','code','days') if key in params}
            if ask_context.bind_execution_scope(name,patient=patient,**bounds):
                return None
            slots = {key:params[key] for key in dict.fromkeys(re.findall(r':([a-z_][a-z0-9_]*)',sql))}
            workflow = structured_workflows.Workflow(name+'/1',sql,slots,grain)
            enabled = os.environ.get('AGERE_BOTTLED','on')=='on'
            template = 'native '+name.replace('_',' ')+' '+' '.join(f'{key} {{{key}}}' for key in slots)
            canonical = template.format_map(slots)
            matched = None
            if enabled:
                book = bottles.Bottles()
                with closing(book.db):
                    matched = book.match(canonical,statuses=('validated_native',),native_workflow=workflow)
            if matched and (matched[0]['sql']!=sql or matched[1]!=slots):
                matched = None
            recipe,bound = matched if matched else ({'sql':sql},slots)
            rows = primary_findings.read(db,recipe['sql'],bound,[patient] if patient else None)
        if name.startswith('named_') and len(rows)!=1:
            return None
        if name=='named_received_claim_header' and (not rows[0][2] or not rows[0][3]):
            return None
        if name=='received_practice_roster' and len(rows)!=sum(k.startswith('practice') for k in params):
            return None
        result = response(question,name,columns,rows,params)
        if result is None:
            return None
        receipt = result['planner_receipt']
        receipt['final_tier'] = 'bottles' if matched else 'scoped_structured_sql'
        receipt['steps'] = [dict(component='bottling',outcome='matched' if matched else 'no_matching_source_recipe')
                            if enabled else dict(component='bottling',outcome='disabled'),
                            dict(component='native_sql',operation=name,outcome='validated',usd=0)]
        receipt['recipe'] = dict(sql=recipe['sql'],params=bound)
        if matched:
            receipt['recipe']['bottle_id'] = recipe['id']
        if enabled and not evaluation.active() and not ledger.hosted():
            book = bottles.Bottles()
            with closing(book.db):
                if matched:
                    book.used(recipe['id'],question,bound)
                else:
                    specs = {key:{'type':'number' if isinstance(value,(int,float)) else 'text','value':value}
                             for key,value in slots.items()}
                    bottle_id,_ = book.add(canonical,{'sql':sql,'params':specs,'rebind':tuple(slots),'grain':list(grain),
                                                         'question_template':template},
                        {'ok':True,'checks':[{'name':'bound_native_source_and_complete_request','ok':True}]},
                        {'question':canonical,'model':'native_sql','native_workflow':workflow.name,
                         'native_workflow_source':str(store.path().resolve())},status='validated_native')
                    if bottle_id is not None:
                        receipt['saved_bottle'] = bottle_id
        return result
    except (sqlite3.OperationalError, OverflowError, ValueError):
        return None
