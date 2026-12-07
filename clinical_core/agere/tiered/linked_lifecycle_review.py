"""Independent raw-record audit for the three exact lifecycle recipe families."""

from contextlib import closing
from hashlib import sha256
import json
import sqlite3

from . import store


METHOD = 'independent_linked_record_audit/1'
KINDS = frozenset(('linked_referral_lifecycle','linked_laboratory_lifecycle','linked_renewal_lifecycle'))


def expected(db, name, key, cutoff):
    """Follow raw source identifiers in Python with no compiled recipe or field projection."""
    if name not in KINDS:
        raise ValueError('Unknown lifecycle audit')
    as_of = db.execute("SELECT value FROM meta WHERE key='as_of'").fetchone()[0]
    anchor = db.execute("""SELECT record_id,patient_id,stream,event_date,available_date,payload
                           FROM record WHERE record_id=?""", (key,)).fetchone()
    source = {'linked_referral_lifecycle':'referrals',
              'linked_laboratory_lifecycle':'laboratory_orders',
              'linked_renewal_lifecycle':'received_prescription_requests'}[name]
    if (anchor is None or not anchor[1] or anchor[2] != source or cutoff > as_of
            or not eligible(anchor,cutoff)):
        return []
    output = []

    def add(row, kind, status, detail, *, arrays=()):
        values = json.loads(row[5])
        state = next((values[var] for var in status if values.get(var) is not None), 'not recorded')
        facets = {label:int(value) if type(value) is bool else value
                  for label in detail for value in (values.get(label),)}
        for label in arrays:
            if isinstance(facets[label],str):
                try:
                    facets[label] = json.loads(facets[label])
                except ValueError:
                    pass
        output.append([kind,row[3] or 'not recorded',row[4],row[0],state,
                       json.dumps({'stream':row[2], **facets},separators=(',',':'),ensure_ascii=False)])
        return values

    if source == 'referrals':
        original = add(anchor,'referral',('status',),('referral_id','referral_type','specialty','destination_status'))
        updates = {row[0]:row for row in linked(db,anchor,cutoff,'referral_status_updates','referral_record_id')}
        if bid := original.get('referral_id'):
            pool = received(db,anchor[1],cutoff,'referrals')
            if sum(json.loads(row[5]).get('referral_id')==bid for row in pool) == 1:
                for row in linked(db,anchor,cutoff,'referral_status_updates','referral_id',identity=bid):
                    update = json.loads(row[5])
                    if update.get('referral_record_id') is None and row[3] and anchor[3] and row[3]>=anchor[3]:
                        updates[row[0]] = row
        reports = set()
        for row in updates.values():
            values = add(row,'referral_status_update',('status',),('status_source','service_performed_confirmed',
                         'completed_encounter_date','consult_report_received','received_report_record_id'))
            if values.get('received_report_record_id'):
                reports.add(values['received_report_record_id'])
        for report in reports:
            row = by_id(db,report,anchor[1],cutoff)
            if row and row[2] in {'received_breast_diagnostic_reports','received_diagnostic_reports',
                                  'received_specialty_records','received_procedure_reports','outside_followup_confirmations'}:
                add(row,'linked_service_report',('status',),())
    elif source == 'laboratory_orders':
        add(anchor,'laboratory_order',('status',),('requested_tests_local','collection_status'),
            arrays=('requested_tests_local',))
        for row in linked(db,anchor,cutoff,'laboratory_collection_attempts','laboratory_order_record_id'):
            add(row,'collection_attempt',('collection_status',),('reason_reported',))
        for row in linked(db,anchor,cutoff,'laboratory_specimens','laboratory_order_record_id'):
            add(row,'specimen',('status',),('specimen_type','collected_time','received_by_lab_time'))
        for row in linked(db,anchor,cutoff,'labs','laboratory_order_record_id'):
            add(row,'original_result_version',('result_status',),('name','value','unit','resulted_time','replaces_result_record_id'))
    else:
        add(anchor,'renewal_request',('status',),('medication_name','original_request_record_id','request_reason'))
        for row in linked(db,anchor,cutoff,'prescription_restart_interviews','request_record_id'):
            add(row,'patient_use_report',('outside_use_reported',),('medication_name','days_used_reported',
                 'interruption_reason_reported','outside_dispensing_independently_verified'))
        orders = set()
        for row in linked(db,anchor,cutoff,'prescription_followthrough_reviews','request_record_id'):
            value = add(row,'prescriber_review',('status',),('new_prescription_issued','new_order_record_id'))
            if value.get('new_prescription_issued') is True and value.get('new_order_record_id'):
                orders.add(value['new_order_record_id'])
        pharmacy = set()
        for oid in orders:
            row = by_id(db, oid, anchor[1], cutoff)
            if not row or row[2] != 'medication_orders':
                continue
            add(row,'new_medication_order',('status',),('medication_name','quantity_ordered'))
            for fid, day in db.execute('SELECT fill_record_id,fill_date FROM prescription_fill WHERE order_record_id=?',(oid,)):
                if row[3] and day and row[3] <= day <= cutoff:
                    pharmacy.add(fid)
        for fid in pharmacy:
            if row := by_id(db, fid, anchor[1], cutoff):
                add(row,'linked_pharmacy_record',('transaction_status','claim_status','status'),
                    ('medication_name','drug_name','days_supply_reported','days_supply','payer_paid_delta_cents'))
    return sorted(output,key=lambda row:(row[2],row[1],row[0],row[3]))


def eligible(row, cutoff):
    return row[4] and row[4] <= cutoff and (not row[3] or row[3] <= cutoff)


def linked(db, anchor, cutoff, stream, field, *, identity=None):
    return [row for row in received(db,anchor[1],cutoff,stream) if json.loads(row[5]).get(field) == (identity or anchor[0])]


def received(db, patient, cutoff, stream):
    rows = db.execute("""SELECT record_id,patient_id,stream,event_date,available_date,payload FROM record
                         WHERE patient_id=? AND stream=?""", (patient,stream))
    return [row for row in rows if eligible(row,cutoff)]


def by_id(db, record, patient, cutoff):
    row = db.execute("""SELECT record_id,patient_id,stream,event_date,available_date,payload FROM record
                        WHERE record_id=? AND patient_id=?""",(record,patient)).fetchone()
    return row if row and eligible(row,cutoff) else None


def canonical(rows):
    return [[*row[:5], json.loads(row[5])] for row in rows]


def check(workflow, params, first):
    with closing(sqlite3.connect(store.path().resolve().as_uri()+'?mode=ro',uri=True)) as source:
        original = canonical(expected(source,workflow,params['anchor'],params['through']))
    if not original or original != canonical(first[1]):
        return None
    return {'method': METHOD, 'verdict': 'confirmed', 'result_sha256':sha256(
        json.dumps(original,sort_keys=True,separators=(',',':')).encode()).hexdigest(), 'records':len(original)}
