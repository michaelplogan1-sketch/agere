"""Read explicit, date-scoped links for a registered referral, lab, or renewal record."""

from datetime import date
import re

from . import primary_findings
from .structured_workflows import Workflow


IDENTITY = re.compile(r"\b(wh[a-z0-9]+-r-)([a-f0-9]{20,24})\b")
CUTOFF = re.compile(r"\b(?:as of|through|by) (20\d\d-\d\d-\d\d)\b")
DATE_VALUE = re.compile(r'\b20\d\d-\d\d-\d\d\b')
EXACT = re.compile(r"\b(?:exact (?:original )?|original )(?:source )?record (?:ids?|identifiers?)\b")
FAMILIES = {
    'linked_referral_lifecycle': (r'\breferral\b', ('status update', 'service confirmation'), 'referrals'),
    'linked_laboratory_lifecycle': (r'\b(?:lab|laboratory) order\b', ('specimen', 'result'), 'laboratory_orders'),
    'linked_renewal_lifecycle': (r'\b(?:medication|prescription) renewal\b', ('use report', 'new order', 'fill'),
                                 'received_prescription_requests'),
}
COMMON_WORDS = (
    'trace linked show list include available received known evidence lifecycle timeline statuses status updates update '
    'order orders lab laboratory result results version versions specimen specimens collection attempt attempts referral service confirmation '
    'medication prescription renewal use report reports review reviews new fill fills original exact source record records id '
    'ids identifiers as through by of patient report dispensing under for'
)
COLUMNS = ('event_type', 'event_date', 'available_date', 'record_id', 'status', 'documented_detail')
HEADLINES = {
    'linked_referral_lifecycle': 'The table gives the referral and its linked status updates. Service confirmation is the explicit recorded flag.',
    'linked_laboratory_lifecycle': 'The table gives the lab order, linked collection evidence, and original result versions received by the cutoff.',
    'linked_renewal_lifecycle': 'The table gives the renewal request, reported use, review decisions, and any linked new order and pharmacy records.',
}


def visible(alias):
    return f"{alias}.available_date <= :through AND ({alias}.event_date IS NULL OR {alias}.event_date <= :through)"


def get(alias, key):
    reader = 'source_link_value' if key.endswith('_record_id') or key == 'referral_id' else 'clinical_field'
    return f"{reader}({alias}.record_id,{alias}.patient_id,'{key}')"


def metadata(alias):
    return ','.join(f'{alias}.{column}' for column in ('record_id','patient_id','event_date','available_date','stream'))


def event(alias, kind, status, fields, source):
    states = ','.join(get(alias, key) for key in status)
    detail = ','.join([f"'stream',{alias}.stream",*(f"'{key}',{field_value(alias, key)}" for key in fields)])
    return (f"SELECT '{kind}' AS event_type,coalesce({alias}.event_date,'not recorded') AS event_date,"
            f"{alias}.available_date,{alias}.record_id,coalesce({states},'not recorded') AS status,"
            f"json_object({detail}) AS documented_detail FROM {source}")


def field_value(alias, key):
    value = get(alias,key)
    if key == 'requested_tests_local':
        return f"CASE WHEN json_valid({value}) THEN json({value}) ELSE {value} END"
    return value


def root(kind, status, fields):
    return event('a', kind, (status,), fields, 'anchor a')


def linked(stream, key, kind, status, fields):
    return event('r', kind, status, fields, f"""anchor a JOIN record r
        ON r.patient_id=a.patient_id AND r.stream='{stream}' AND {get('r',key)}=a.record_id
        WHERE {visible('r')}""")


def assemble(name, *queries, additional_ctes=''):
    stream = FAMILIES[name][2]
    anchor = f"""WITH anchor AS (
        SELECT {metadata('a')} FROM record a WHERE a.record_id=:anchor AND a.stream='{stream}'
         AND a.patient_id IS NOT NULL AND {visible('a')}
         AND :through<=(SELECT value FROM meta WHERE key='as_of')
    ){additional_ctes}"""
    return anchor+' '+ '\n UNION ALL\n'.join(queries)+'\n ORDER BY available_date,event_date,event_type,record_id'


REFERRAL = assemble(
    'linked_referral_lifecycle',
    root('referral', 'status', ('referral_id','referral_type','specialty','destination_status')),
    event('r','referral_status_update',('status',),
          ('status_source','service_performed_confirmed','completed_encounter_date',
           'consult_report_received','received_report_record_id'),'updates r'),
    event('r','linked_service_report',('status',),(),
          f"""(SELECT DISTINCT {metadata('b')} FROM updates u
             JOIN record b ON b.record_id={get('u','received_report_record_id')} AND b.patient_id=u.patient_id
             WHERE b.stream IN ('received_breast_diagnostic_reports','received_diagnostic_reports',
                                'received_specialty_records','received_procedure_reports','outside_followup_confirmations')
              AND {visible('b')}) r"""),
    additional_ctes=f""", updates AS (
        SELECT {metadata('r')} FROM anchor a JOIN record r ON r.patient_id=a.patient_id
         AND r.stream='referral_status_updates'
         AND ({get('r','referral_record_id')}=a.record_id OR
             ({get('r','referral_record_id')} IS NULL AND r.event_date>=a.event_date
              AND {get('r','referral_id')}={get('a','referral_id')}
              AND NOT EXISTS (
                SELECT 1 FROM record other WHERE other.patient_id=a.patient_id AND other.stream='referrals'
                AND other.record_id<>a.record_id AND {get('other','referral_id')}={get('a','referral_id')}
                AND {visible('other')}
              )))
         WHERE {visible('r')}
    )""",
)
LABORATORY = assemble(
    'linked_laboratory_lifecycle',
    root('laboratory_order', 'status', ('requested_tests_local','collection_status')),
    linked('laboratory_collection_attempts', 'laboratory_order_record_id', 'collection_attempt', ('collection_status',),
           ('reason_reported',)),
    linked('laboratory_specimens', 'laboratory_order_record_id', 'specimen', ('status',),
           ('specimen_type','collected_time','received_by_lab_time')),
    linked('labs', 'laboratory_order_record_id', 'original_result_version', ('result_status',),
           ('name','value','unit','resulted_time','replaces_result_record_id')),
)
RENEWAL = assemble(
    'linked_renewal_lifecycle',
    root('renewal_request', 'status', ('medication_name','original_request_record_id','request_reason')),
    linked('prescription_restart_interviews', 'request_record_id', 'patient_use_report', ('outside_use_reported',),
           ('medication_name','days_used_reported','interruption_reason_reported','outside_dispensing_independently_verified')),
    event('r', 'prescriber_review', ('status',), ('new_prescription_issued','new_order_record_id'), 'reviews r'),
    event('r', 'new_medication_order', ('status',), ('medication_name','quantity_ordered'), 'orders r'),
    event('r', 'linked_pharmacy_record', ('transaction_status','claim_status','status'),
          ('medication_name','drug_name','days_supply_reported','days_supply','payer_paid_delta_cents'),
          f"""(SELECT DISTINCT {metadata('r')} FROM orders o
            CROSS JOIN prescription_fill f CROSS JOIN record r
            WHERE f.order_record_id=o.record_id AND r.record_id=f.fill_record_id AND r.patient_id=o.patient_id
            AND {visible('r')} AND f.fill_date BETWEEN o.event_date AND :through) r"""),
    additional_ctes=f""", reviews AS (
        SELECT {metadata('r')} FROM anchor a JOIN record r ON r.patient_id=a.patient_id
         AND r.stream='prescription_followthrough_reviews' AND {get('r','request_record_id')}=a.record_id
         WHERE {visible('r')}
    ), orders AS (
        SELECT DISTINCT {metadata('o')} FROM reviews r JOIN record o ON o.patient_id=r.patient_id
         AND o.record_id={get('r','new_order_record_id')} AND o.stream='medication_orders'
         WHERE {get('r','new_prescription_issued')}=1 AND {visible('o')}
    )""",
)
QUERIES = dict(zip(FAMILIES, (REFERRAL, LABORATORY, RENEWAL)))


def compile_lifecycle(text):
    ids, dates = list(IDENTITY.finditer(text)), list(CUTOFF.finditer(text))
    if len(ids) != 1 or len(dates) != 1 or len(DATE_VALUE.findall(text)) != 1 or not EXACT.search(text):
        return None
    match, through = ids[0], dates[0][1]
    try:
        if date.fromisoformat(through).isoformat() != through:
            return None
    except ValueError:
        return None
    words = IDENTITY.sub('', CUTOFF.sub('', text))
    if not primary_findings.covers(words, COMMON_WORDS):
        return None
    for name, (signal, obligations, _) in FAMILIES.items():
        if re.search(signal, text) and all(term in text for term in obligations):
            key = match[1].upper()+match[2]
            return Workflow(name, QUERIES[name], {'anchor':key,'through':through}, ('record_id',))
    return None


def cite(answer, name, columns, rows):
    if name not in HEADLINES or tuple(columns) != COLUMNS:
        return
    index = columns.index('record_id')
    answer['sources'] = list(dict.fromkeys(row[index] for row in rows))
    kinds = {row[0] for row in rows}
    message = HEADLINES[name]
    if name == 'linked_referral_lifecycle' and 'referral_status_update' not in kinds:
        message += ' The source had no linked status update available by the cutoff.'
    elif name == 'linked_laboratory_lifecycle' and 'original_result_version' not in kinds:
        message += ' The source had no linked original result available by the cutoff.'
    elif name == 'linked_renewal_lifecycle' and 'new_medication_order' not in kinds:
        message += ' The source had no linked new order available by the cutoff.'
    elif name == 'linked_renewal_lifecycle' and 'linked_pharmacy_record' not in kinds:
        message += ' The source had no linked pharmacy record for the new order by the cutoff.'
    answer['headline'] = message
