"""Project exact structured operational fields for guarded SQL workflows."""
import json


SCHEMA='observed-operational-intake/1'
SETTLEMENT_SCOPE=(
    'record_id TEXT PRIMARY KEY,entity_id TEXT,period_year INTEGER,version TEXT,basis TEXT,result_id TEXT,'
    'results_feed TEXT,cash_feed TEXT,cash_complete INTEGER,cash_covered_through TEXT',('record_id',))
SETTLEMENT_FACT=(
    'record_id TEXT PRIMARY KEY,entity_id TEXT,period_year INTEGER,source_system TEXT,role TEXT,version TEXT,'
    'amount_cents INTEGER,amount_type TEXT,gross_cents INTEGER,gross_type TEXT,adjusted_cents INTEGER,adjusted_type TEXT,'
    'original_url TEXT,source_locator TEXT,transaction_id TEXT,reverses_record_id TEXT,result_record_id TEXT',
    ('record_id',))
BED_INVENTORY=(
    'record_id TEXT PRIMARY KEY,facility_id TEXT,unit_id TEXT,as_of TEXT,available_at TEXT,'
    'bed_ids TEXT,complete INTEGER,feed TEXT,version TEXT',('record_id',))
BED_MOVEMENT=(
    'record_id TEXT PRIMARY KEY,facility_id TEXT,unit_id TEXT,source_system TEXT,inventory_version TEXT,'
    'bed_id TEXT,kind TEXT,effective_at TEXT,available_at TEXT,status TEXT,staffed INTEGER,staffed_type TEXT',('record_id',))
TABLES={'received_settlement_scope':SETTLEMENT_SCOPE,'received_settlement_fact':SETTLEMENT_FACT,
        'received_bed_inventory':BED_INVENTORY,'received_bed_movement':BED_MOVEMENT}


def _settlement_scope(record_id, entity, original):
    value=original.get('settlement_review')
    if not isinstance(value,dict) or value.get('entity_id')!=entity:
        return None
    if type(value.get('period_year')) is not int or type(value.get('cash_complete')) is not bool:
        raise ValueError(f'Original settlement review has an invalid year or coverage flag: {record_id}')
    fields=('entity_id','period_year','version','basis','result_id','results_feed','cash_feed','cash_complete','cash_covered_through')
    return {'record_id':record_id,**{field:value.get(field) for field in fields}}


def _settlement_fact(record_id, account, original):
    value=original.get('settlement_fact')
    if not isinstance(value,dict) or value.get('entity_id')!=account:
        return None
    if type(value.get('period_year')) is not int:
        raise ValueError(f'Original settlement record has an invalid performance year: {record_id}')
    fields=('entity_id','period_year','role','version','original_url','source_locator','transaction_id','reverses_record_id','result_record_id')
    projected={'record_id':record_id,'source_system':original.get('source_system'),**{field:value.get(field) for field in fields}}
    for name in ('amount','gross','adjusted'):
        cents=value.get(name+'_cents')
        projected[name+'_cents']=cents if type(cents) is int else None
        projected[name+'_type']='integer' if type(cents) is int else 'null' if cents is None else 'invalid'
    return projected


def _bed_inventory(record_id, entity, original):
    value=original.get('bed_inventory')
    if not isinstance(value,dict) or value.get('facility_id')!=entity:
        return None
    if type(value.get('complete')) is not bool or not isinstance(value.get('bed_ids'),list):
        raise ValueError(f'Bed inventory requires its explicit roster and completeness flag: {record_id}')
    fields=('facility_id','unit_id','as_of','available_at','complete','feed','version')
    return {'record_id':record_id,'bed_ids':json.dumps(value['bed_ids']),**{field:value.get(field) for field in fields}}


def _bed_movement(record_id, entity, original):
    value=original.get('bed_movement')
    if not isinstance(value,dict) or value.get('facility_id')!=entity:
        return None
    fields=('facility_id','unit_id','inventory_version','bed_id','kind','effective_at','available_at','status')
    staff=value.get('staffed')
    return {'record_id':record_id,'source_system':original.get('source_system'),
            'staffed':staff if type(staff) is bool else None,'staffed_type':'boolean' if type(staff) is bool else None,
            **{field:value.get(field) for field in fields}}


def compile_intake(db,manifest):
    ids=manifest.get('scope_record_ids')
    if (not isinstance(ids,list) or not ids or not all(isinstance(value,str) and value for value in ids)
            or len(set(ids))!=len(ids)):
        raise ValueError('Operational intake needs exact original receipt IDs')
    tables={table:[] for table in TABLES}
    accounts=set()
    hospitals=set()
    for record_id in ids:
        row=db.execute("SELECT patient_id,payload FROM record WHERE record_id=? AND stream IN "
                       "('notes','documents','hie_documents')",(record_id,)).fetchone()
        if not row:
            raise ValueError(f'Operational intake receipt missing: {record_id}')
        account,body=row
        original=json.loads(body)
        if scope:=_settlement_scope(record_id,account,original):
            tables['received_settlement_scope'].append(scope)
            accounts.add(account)
        elif inventory:=_bed_inventory(record_id,account,original):
            tables['received_bed_inventory'].append(inventory)
            hospitals.add(account)
        else:
            raise ValueError(f'Operational intake receipt lacks a supported review for its account: {record_id}')
    for account in sorted(accounts):
        rows=db.execute("SELECT record_id,payload FROM record WHERE patient_id=? AND stream IN "
                        "('notes','documents','hie_documents','financial') "
                        "AND json_type(payload,'$.settlement_fact')='object'",(account,))
        for record_id,body in rows:
            if fact:=_settlement_fact(record_id,account,json.loads(body)):
                tables['received_settlement_fact'].append(fact)
    for facility in sorted(hospitals):
        rows=db.execute("SELECT record_id,payload FROM record WHERE patient_id=? AND stream IN "
                        "('adt','documents','notes') AND json_type(payload,'$.bed_movement')='object'",(facility,))
        for record_id,body in rows:
            if event:=_bed_movement(record_id,facility,json.loads(body)):
                tables['received_bed_movement'].append(event)
    return tables
