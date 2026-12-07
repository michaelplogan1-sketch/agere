"""Governed counts over received transaction, screening and follow-up records."""
from datetime import date
import json
import re

from . import primary_findings
from .structured_workflows import PAYER, Workflow, period, values


def _covers(text, words):
    return primary_findings.covers(PAYER.sub('',text),words)


MONTHLY_PHARMACY = 'monthly_net_pharmacy_payments_and_transactions'
SAVED_GROUP = re.compile(r'\bfor (?:these patients|(?:this|the|that) (?:saved )?(?:group|cohort))\b,?', re.I)


def monthly_pharmacy(text):
    monthly = re.compile(r'\b(?:by|per|each) (?:calendar )?month\b')
    if (not monthly.search(text)
            or re.search(r'\b(?:breakdown|split|group(?:ed)?|by|per|each)\b', monthly.sub('', text))
            or not re.search(r'\bnet\b', text)
            or not re.search(r'\b(?:spend(?:ing)?|paid|payments?)\b', text)
            or not re.search(r'\b(?:number of (?:all )?pharmacy claim transactions|(?:pharmacy claim )?transaction counts?|count (?:all )?pharmacy claim transactions)\b', text)
            or not all(term in text for term in ('pharmacy claim transactions', 'event date', 'reversals'))
            or not _covers(text, 'calendar month monthly net pharmacy payer spend spending payments paid dollars claim '
                'transactions transaction counts count using use include including reversals reversal recoupments '
                'event dates date give report return combined received across both sources')):
        return None
    window = period(text)
    payers = values(PAYER, text)
    if window is None or len(payers)>1:
        return None
    start, end = map(date.fromisoformat, window)
    months = [f'{offset//12:04}-{offset%12+1:02}'
              for offset in range(start.year*12+start.month-1, end.year*12+end.month)]
    params = dict(start=window[0], end=window[1], months=json.dumps(months))
    payer_filter = ''
    if payers:
        params['payer'] = payers[0]
        payer_filter = 'AND payer=:payer'
    sql = f"""WITH monthly AS (
        SELECT substr(event_date,1,7) AS month, count(*) AS transactions,
               CASE WHEN count(payer_paid_delta_cents)=count(*)
                    THEN sum(payer_paid_delta_cents)/100.0 END AS net_paid_dollars
          FROM pharmacy_claim_event
         WHERE event_date BETWEEN :start AND :end {payer_filter}
         GROUP BY 1
    )
    SELECT requested.value AS month,
           CASE WHEN monthly.month IS NULL THEN 0.0 ELSE monthly.net_paid_dollars END AS net_paid_dollars,
           coalesce(monthly.transactions,0) AS transactions
      FROM json_each(:months) requested LEFT JOIN monthly ON monthly.month=requested.value
     ORDER BY requested.value"""
    return Workflow(MONTHLY_PHARMACY, sql, params, ('month',), ('net_paid_dollars',))


def medical(text, times):
    payers=values(PAYER,text)
    if len(payers)!=1 or 'medical claim adjudication' not in text or 'event date' not in text:
        return None
    params={**times,'payer':payers[0]}
    where=" FROM claim_adjudication WHERE payer=:payer AND event_date BETWEEN :start AND :end"
    if 'net payer paid' in text and 'negative paid delta' in text and _covers(text,
            'report net payer paid dollars across medical claim claims adjudication transactions transaction dated negative delta event date use include including reversals recorded source sources feeds feed return just two columns'):
        select="""SELECT round(coalesce(sum(payer_paid_delta_cents),0)/100.0,2) AS net_paid_dollars,
                         count(CASE WHEN payer_paid_delta_cents<0 THEN 1 END) AS negative_transactions"""
        return Workflow('medical_adjudication_cash_and_negative_transactions',select+where,params)
    frequency=re.findall(r'\bfrequency code ([78])\b',text)
    if set(frequency)=={'7','8'} and _covers(text,
            'payer received medical claim claims adjudication transaction transactions event date dates count rows frequency code return both counts regardless payment status'):
        select="""SELECT count(CASE WHEN frequency_code='7' THEN 1 END) AS frequency_7,
                         count(CASE WHEN frequency_code='8' THEN 1 END) AS frequency_8"""
        return Workflow('medical_adjudication_adjustments_by_frequency',select+where,params)
    if re.search(r'\bdenied status\b',text) and 'denied_upheld status' in text and _covers(text,
            'payer received medical claim claims adjudication event date dates count transactions denied upheld status present both statuses'):
        select="""SELECT count(CASE WHEN status='denied' THEN 1 END) AS denied,
                         count(CASE WHEN status='denied_upheld' THEN 1 END) AS denied_upheld"""
        return Workflow('medical_adjudication_recorded_denial_statuses',select+where,params)
    return None


def pharmacy(text, times):
    if 'event date' not in text and 'return dates' not in text:
        return None
    if ('pharmacy claim transactions' in text and 'refill too soon' in text and 'prior authorization required' in text
            and _covers(text,'pharmacy claim transactions rejected count refill too soon prior authorization required use transaction event date keep both groups even zero')):
        sql="""WITH wanted(reason) AS (VALUES ('REFILL_TOO_SOON'),('PRIOR_AUTHORIZATION_REQUIRED'))
               SELECT w.reason,count(e.status) AS rejected_transactions FROM wanted w
                 LEFT JOIN pharmacy_claim_event e ON e.reject_reason=w.reason AND e.status='rejected'
                 AND e.event_date BETWEEN :start AND :end GROUP BY w.reason ORDER BY w.reason"""
        return Workflow('pharmacy_rejections_by_received_reason',sql,times,('reason',))
    payers=values(PAYER,text)
    if (len(payers)==1 and 'net payer-paid dollars' in text and 'reversed pharmacy claim transactions' in text and _covers(text,
            'payer net paid dollars reversed pharmacy claim transactions transaction event date use using including delta deltas')):
        sql="""SELECT round(coalesce(sum(payer_paid_delta_cents),0)/100.0,2) AS net_paid_dollars,
                      count(CASE WHEN status='reversed' THEN 1 END) AS reversed_transactions
               FROM pharmacy_claim_event WHERE payer=:payer AND event_date BETWEEN :start AND :end"""
        return Workflow('pharmacy_adjudication_deltas_and_reversals',sql,{**times,'payer':payers[0]})
    if ('returned-to-stock' in text and 'provider pharmacy dispenses' in text and 'payer pharmacy claims' in text
            and 'distinct fill keys' in text and 'return event date' in text and _covers(text,
            'unique returned to stock fills came from provider pharmacy dispenses payer claims respectively use return event date count distinct fill keys within source keep zero groups')):
        sql="""WITH wanted(source) AS (VALUES ('pharmacy_dispenses'),('payer_pharmacy_claims'))
               SELECT w.source,count(DISTINCT r.fill_key) AS returned_fills FROM wanted w
                 LEFT JOIN returned_fill r ON r.source=w.source AND r.event_date BETWEEN :start AND :end
                 GROUP BY w.source ORDER BY w.source"""
        return Workflow('return_to_stock_fills_by_received_source',sql,times,('source',))
    if ('returned-to-stock fill' in text and 'return dates' in text and 'from each recorded source' in text and _covers(text,
            'return dates different returned to stock fill recorded source count once within show actual values')):
        sql="""SELECT source,count(DISTINCT patient_id) AS patients FROM returned_fill
               WHERE event_date BETWEEN :start AND :end GROUP BY source ORDER BY source"""
        return Workflow('people_with_returns_by_received_source',sql,times,('source',))
    return None


def procedure(text, times):
    code=re.search(r'\bexact (?:service |hcpcs |cpt )?code ([a-z]\d{4}|\d{5})\b',text)
    if (not code or 'procedure lines' not in text or 'service date' not in text
            or 'counts-in-metrics flag' not in text or not _covers(text[:code.start(1)]+text[code.end(1):],
            'received procedure lines line dated exact service code hcpcs cpt use date report count counts metrics rows excluded included flag flagged sources source represented return zero null flags out both')):
        return None
    grouped='by received source' in text
    group_columns='source,' if grouped else ''
    condition="GROUP BY source ORDER BY source" if grouped else ''
    sql=f"""SELECT {group_columns}count(CASE WHEN counts_in_metrics=1 THEN 1 END) AS included_rows,
                     count(CASE WHEN counts_in_metrics=0 THEN 1 END) AS excluded_rows
              FROM procedure_line WHERE code=:code AND service_date BETWEEN :start AND :end {condition}""".strip()
    return Workflow('procedure_line_metric_inclusion_by_source' if grouped else 'procedure_line_metric_inclusion',
                    sql,{**times,'code':code[1].upper()},('source',) if grouped else ())


def screening(text, times):
    if ('bilateral screening mammography' in text and 'claim-billed evidence' in text and 'final result' in text
            and 'screening event date' in text and _covers(text,
            'bilateral screening mammography distinct final result claim billed evidence counted independently use event date both statuses status even zero')):
        sql="""WITH wanted(status) AS (VALUES ('final'),('claim_billed'))
               SELECT w.status,count(DISTINCT c.patient_id) AS patients FROM wanted w
                 LEFT JOIN cancer_screening c ON c.result_status=w.status AND c.test='bilateral_screening_mammography'
                  AND c.event_date BETWEEN :start AND :end GROUP BY w.status ORDER BY w.status"""
        return Workflow('mammography_final_and_claim_evidence',sql,times,('status',))
    return None


def followup(text, times):
    offset=re.search(r'\b1 to (\d{1,2}) calendar days after discharge\b',text)
    if (not offset or not 1<=int(offset[1])<=60 or 'known inpatient stays' not in text
            or 'recorded primary care encounter' not in text or not _covers(text,
            'among known inpatient stays discharged count recorded primary care encounter calendar days discharge use stay date event row index discharge_known flag')):
        return None
    sql="""SELECT count(*) AS eligible_stays,count(CASE WHEN EXISTS (
             SELECT 1 FROM encounter e WHERE e.patient_id=s.patient_id AND e.type_concept='primary_care_visit'
               AND e.event_date BETWEEN date(s.discharge_date,'+1 day') AND date(s.discharge_date,'+'||:days||' days')
           ) THEN 1 END) AS followup_stays
           FROM stay s WHERE s.type='inpatient' AND s.discharge_known=1 AND s.discharge_date BETWEEN :start AND :end"""
    return Workflow('inpatient_stay_primary_care_followup',sql,{**times,'days':int(offset[1])})


def compile_received(text):
    window=period(text)
    if window is None:
        return None
    times={'start':window[0],'end':window[1]}
    return (monthly_pharmacy(text) or medical(text,times) or pharmacy(text,times) or procedure(text,times)
            or screening(text,times) or followup(text,times))
