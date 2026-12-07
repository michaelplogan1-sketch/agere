"""Register explicitly reviewed evidence in a prepared Agere warehouse."""
import argparse
from contextlib import closing
from datetime import date
import json
import math
from pathlib import Path
import sqlite3

from .reviewed_clinical import EVENT_STATES, FIXED_TARGET, INDEX_STATES, SCHEMA, TASKS
from . import care_review_intake, clinical_intake, operational_intake, quality_intake

# Column names and validation are owned here. The manifest supplies only data.
TABLES = {
    'received_contract_clause': (
        'record_id TEXT PRIMARY KEY,program TEXT NOT NULL,version TEXT NOT NULL,section TEXT NOT NULL,'
        'original_url TEXT NOT NULL,received_clause TEXT NOT NULL,issued_on TEXT,effective_from TEXT NOT NULL,'
        'effective_through TEXT NOT NULL,supersedes TEXT', ('record_id',)),
    'received_workflow_version': (
        'operation TEXT,entity TEXT,period_year INTEGER,period_start TEXT,period_end TEXT,rule_kind TEXT,'
        'rate_bps INTEGER,attachment_cents INTEGER,source_ids TEXT,PRIMARY KEY(operation,entity,period_year)',
        ('operation','entity','period_year')),
    'reviewed_quality_panel': (
        'measure_id TEXT,period_year INTEGER,panel_id TEXT,expected_roster_count INTEGER,complete INTEGER,'
        'completeness_record_id TEXT,PRIMARY KEY(measure_id,period_year,panel_id)', ('measure_id','period_year','panel_id')),
    'reviewed_quality_roster': (
        'measure_id TEXT,period_year INTEGER,panel_id TEXT,patient_id TEXT,status TEXT,review_id TEXT,'
        'PRIMARY KEY(measure_id,period_year,panel_id,patient_id)', ('measure_id','period_year','panel_id','patient_id')),
    'reviewed_quality_observation': (
        'measure_id TEXT,period_year INTEGER,panel_id TEXT,patient_id TEXT,observed_on TEXT,kind TEXT,value REAL,'
        'unit TEXT,qualifies INTEGER,observation_id TEXT,'
        'PRIMARY KEY(measure_id,period_year,panel_id,observation_id,kind)',
        ('measure_id','period_year','panel_id','observation_id','kind')),
    **SCHEMA,
    **operational_intake.TABLES,
    **care_review_intake.TABLES,
}
PANEL_KEY = ('measure_id','period_year','panel_id')
INTAKES = {clinical_intake.SCHEMA:clinical_intake.compile_intake,
           operational_intake.SCHEMA:operational_intake.compile_intake,
           care_review_intake.SCHEMA:care_review_intake.compile_intake,
           quality_intake.SCHEMA:quality_intake.compile_intake}


def _upsert_reviewed(db, name, row, key):
    columns = [c[1] for c in db.execute(f'PRAGMA table_info({name})')]
    if not isinstance(row,dict) or set(row)!=set(columns) or any(row[k] is None for k in key):
        raise ValueError(f'{name} requires the registered columns and complete key')
    values = [row[k] for k in columns]
    predicate=' AND '.join(k+'=?' for k in key)
    current = db.execute(f'SELECT * FROM {name} WHERE {predicate}', [row[k] for k in key]).fetchone()
    if current is not None:
        if tuple(current)!=tuple(values):
            raise ValueError(f'Conflict with an existing reviewed record in {name}')
        return
    placeholders = ','.join('?' for _ in columns)
    db.execute(f'INSERT INTO {name} ({",".join(columns)}) VALUES ({placeholders})',values)


def _check_record(db, record_id, *, patient=None, event_day=None):
    rows = db.execute('SELECT patient_id,event_date FROM record WHERE record_id=?',(record_id,)).fetchall()
    if (len(rows)!=1 or (patient is not None and rows[0][0]!=patient) or
            (event_day is not None and rows[0][1]!=event_day)):
        raise ValueError(f'Missing or wrong original source record {record_id}')


def _check_inputs(db,tables):
    for clause in tables.get('received_contract_clause',()):
        _check_record(db,clause['record_id'])
        if (not clause['original_url'].startswith('https://') or not clause['section'] or
                not clause['version'] or not clause['received_clause'] or
                date.fromisoformat(clause['effective_from'])>date.fromisoformat(clause['effective_through'])):
            raise ValueError('A reviewed authority needs the original link, clause and valid effective dates')
    for rule in tables.get('received_workflow_version',()):
        sources=json.loads(rule['source_ids'])
        if (not isinstance(sources,list) or not sources or any(not isinstance(rid,str) or not rid for rid in sources)
                or len(sources)!=len(set(sources))):
            raise ValueError('A workflow version needs distinct original clause IDs')
        start,end=(date.fromisoformat(rule[k]) for k in ('period_start','period_end'))
        if start>end or start.year!=rule['period_year'] or end.year!=rule['period_year']:
            raise ValueError('A workflow version needs an explicit period within its performance year')
        for record_id in sources:
            authority=db.execute('SELECT effective_from,effective_through FROM received_contract_clause WHERE record_id=?',
                                 (record_id,)).fetchone()
            if authority is None or not date.fromisoformat(authority[0])<=start<=end<=date.fromisoformat(authority[1]):
                raise ValueError(f'Authority {record_id} does not cover this period')
    for panel in tables.get('reviewed_quality_panel',()):
        _check_record(db,panel['completeness_record_id'])
        key=tuple(panel[k] for k in PANEL_KEY)
        version=db.execute("SELECT 1 FROM received_workflow_version WHERE operation='reviewed_quality' "
                           "AND entity=? AND period_year=?",key[:2]).fetchone()
        if not version or panel['complete'] not in (0,1) or panel['expected_roster_count']<0:
            raise ValueError('A reviewed panel needs a registered version and roster scope')
        if panel['complete']:
            count = db.execute('SELECT count(*) FROM reviewed_quality_roster WHERE measure_id=? AND period_year=? AND panel_id=?',
                               key).fetchone()[0]
            if count!=panel['expected_roster_count']:
                raise ValueError('A complete panel needs the full reviewed roster')
    for review in tables.get('reviewed_quality_roster',()):
        _check_record(db,review['review_id'],patient=review['patient_id'])
        if (review['status'] not in ('included','excluded','not_eligible') or
                not db.execute('SELECT 1 FROM reviewed_quality_panel WHERE measure_id=? AND period_year=? AND panel_id=?',
                               tuple(review[k] for k in PANEL_KEY)).fetchone()):
            raise ValueError('Every roster review needs a panel and reviewed status')
    for finding in tables.get('reviewed_quality_observation',()):
        date.fromisoformat(finding['observed_on'])
        _check_record(db,finding['observation_id'],patient=finding['patient_id'],event_day=finding['observed_on'])
        keys=(*PANEL_KEY,'patient_id')
        if not db.execute('SELECT 1 FROM reviewed_quality_roster WHERE measure_id=? AND period_year=? AND panel_id=? AND patient_id=?',
                          tuple(finding[k] for k in keys)).fetchone():
            raise ValueError('Every reviewed observation needs a patient in the same panel')


def _check_clinical_inputs(db,tables):
    for scope in tables.get('reviewed_clinical_scope',()):
        _check_record(db,scope['policy_record_id'])
        _check_record(db,scope['coverage_record_id'],patient=scope['panel_id'])
        start,end=(date.fromisoformat(scope[k]) for k in ('window_start','as_of'))
        key=(scope['workflow'],scope['topic'],scope['panel_id'])
        expected=TASKS.get(scope['topic'],(None,))[0]
        count=db.execute('SELECT count(*) FROM reviewed_clinical_index WHERE workflow=? AND topic=? AND panel_id=? AND anchor_day<=?',
                         (*key,scope['as_of'])).fetchone()[0]
        if start>end or not scope['policy_version'] or expected!=scope['workflow'] or count!=scope['index_count']:
            raise ValueError('A reviewed clinical scope needs a defined workflow, version, interval and complete index')
    for index in tables.get('reviewed_clinical_index',()):
        _check_record(db,index['record_id'],patient=index['patient_id'],event_day=index['anchor_day'])
        key=(index['workflow'],index['topic'],index['panel_id'])
        target=FIXED_TARGET.get(index['topic'])
        if not db.execute('SELECT 1 FROM reviewed_clinical_scope WHERE workflow=? AND topic=? AND panel_id=?',key).fetchone():
            raise ValueError('A clinical index must be within a reviewed scope')
        if (index['index_status'] not in INDEX_STATES.get(index['workflow'],()) or index['coverage_complete'] not in (0,1)
                or not index['target'] or (target is not None and index['target']!=target)):
            raise ValueError('Clinical index state or target is outside the protocol')
        anchor=date.fromisoformat(index['anchor_day'])
        if index['workflow']=='followup' and (index['due_day'] is None or date.fromisoformat(index['due_day'])<anchor):
            raise ValueError('Follow-up due date must be attached to the original recommendation')
    for event in tables.get('reviewed_clinical_event',()):
        day=date.fromisoformat(event['event_day'])
        _check_record(db,event['record_id'],patient=event['patient_id'],event_day=event['event_day'])
        key=tuple(event[k] for k in ('workflow','topic','panel_id','index_id','patient_id','target'))
        index=db.execute('SELECT anchor_day FROM reviewed_clinical_index WHERE workflow=? AND topic=? AND panel_id=? '
                         'AND index_id=? AND patient_id=? AND target=?',key).fetchone()
        if index is None or event['state'] not in EVENT_STATES.get(event['workflow'],()):
            raise ValueError('Event must refer to the same reviewed index, patient and target')
        if event['workflow'] not in ('medication_review','nephrology_review','medication_history') and day<date.fromisoformat(index[0]):
            raise ValueError('Event predates the episode or recommendation it supports')
    for score in tables.get('reviewed_clinical_score',()):
        key=tuple(score[k] for k in ('workflow','topic','panel_id','index_id','record_id'))
        exists=db.execute('SELECT 1 FROM reviewed_clinical_event WHERE workflow=? AND topic=? AND panel_id=? AND index_id=? '
                          'AND record_id=? AND state=\'measured\'',key).fetchone()
        if (score['workflow']!='score_history' or not exists or not score['unit'] or
                type(score['value']) not in (int,float) or not math.isfinite(score['value'])):
            raise ValueError('A score must be an original measured event in the same reviewed cohort')
    for detail in tables.get('reviewed_medication_event_detail',()):
        key=tuple(detail[k] for k in ('workflow','topic','panel_id','index_id','record_id'))
        event=db.execute('SELECT e.state,e.patient_id,r.stream,r.payload FROM reviewed_clinical_event e '
                         'JOIN record r ON r.record_id=e.record_id WHERE e.workflow=? AND e.topic=? '
                         'AND e.panel_id=? AND e.index_id=? AND e.record_id=?',key).fetchone()
        if detail['workflow']!='medication_history' or not event:
            raise ValueError('Medication details require the original event in the same reviewed timeline')
        state,patient,stream,payload=event
        original=json.loads(payload)
        transaction=detail['transaction_date']
        if transaction and (date.fromisoformat(transaction).isoformat()!=transaction or
                            transaction!=original.get('transaction_date')):
            raise ValueError('A financial transaction date must match the original pharmacy claim')
        related=detail['related_record_id']
        if bool(related)!=(state in ('claim_reversed','claim_recouped')) or (
                related and related!=clinical_intake.medication_payment_link(stream,original)):
            raise ValueError('A verified reversal or recoupment must cite its original payment link')
        if related:
            _check_record(db,related,patient=patient)
        change=state in ('documented_switch','documented_addition','planned_switch','planned_addition')
        if bool(detail['other_medication'])!=change:
            raise ValueError('A documented change must name the original other medication')


def _allow_original_observation_components(db):
    info=db.execute('PRAGMA table_info(reviewed_quality_observation)').fetchall()
    if [c[1] for c in info if c[5]]!=['observation_id']:
        return
    columns='measure_id,period_year,panel_id,patient_id,observed_on,kind,value,unit,qualifies,observation_id'
    ddl,_=TABLES['reviewed_quality_observation']
    db.execute('ALTER TABLE reviewed_quality_observation RENAME TO old_reviewed_quality_observation')
    db.execute(f'CREATE TABLE reviewed_quality_observation({ddl})')
    db.execute(f'INSERT INTO reviewed_quality_observation ({columns}) SELECT {columns} FROM old_reviewed_quality_observation')
    db.execute('DROP TABLE old_reviewed_quality_observation')


def _register(db, database, manifest):
    schema=manifest.get('schema')
    if schema not in ('reviewed-evidence/1',*INTAKES) or not str(manifest.get('review_receipt') or '').strip():
        raise ValueError('An explicit reviewed evidence manifest and review receipt are required')
    if compiler:=INTAKES.get(schema):
        if 'tables' in manifest:
            raise ValueError('Original-source intake must derive rows from its named source receipts')
        tables=compiler(db,manifest)
    else:
        tables=manifest.get('tables')
    if not isinstance(tables,dict) or not tables or set(tables)-set(TABLES):
        raise ValueError('The reviewed evidence manifest has an unsupported table')
    if schema=='reviewed-evidence/1' and any(
            row.get('workflow')=='medication_history'
            for name in SCHEMA for row in tables.get(name,()) if isinstance(row,dict)):
        raise ValueError('Longitudinal medication history must be compiled from original source receipts')
    if schema!=operational_intake.SCHEMA and set(tables)&set(operational_intake.TABLES):
        raise ValueError('Operational facts must be projected from original source receipts')
    if schema!=care_review_intake.SCHEMA and set(tables)&set(care_review_intake.TABLES):
        raise ValueError('Care review facts must be projected from original source receipts')
    if 'reviewed_quality_observation' in tables:
        _allow_original_observation_components(db)
    for name,(ddl,key) in TABLES.items():
        if name in care_review_intake.TABLES and name not in tables:
            continue
        db.execute(f'CREATE TABLE IF NOT EXISTS {name}({ddl})')
        for row in tables.get(name,()):
            _upsert_reviewed(db,name,row,key)
    _check_inputs(db,tables)
    _check_clinical_inputs(db,tables)
    return {'database':str(database),'review_receipt':manifest['review_receipt'],
            'registered':{name:len(rows) for name,rows in tables.items()}}



def install_all(database, manifests):
    """Install a named receipt bundle atomically into an existing candidate database."""
    if not isinstance(manifests,(list,tuple)) or not manifests or any(not isinstance(item,dict) for item in manifests):
        raise ValueError('At least one reviewed evidence manifest is required')
    database=Path(database).resolve(strict=True)
    with closing(sqlite3.connect(database.as_uri()+'?mode=rw',uri=True)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        return [_register(db,database,manifest) for manifest in manifests]


def install(database, manifest):
    """Install as one transaction into an existing, explicitly selected database."""
    return install_all(database,[manifest])[0]


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db',type=Path,required=True)
    parser.add_argument('--manifest',type=Path,required=True)
    args=parser.parse_args()
    print(json.dumps(install(args.db,json.loads(args.manifest.read_text())),indent=2))


if __name__=='__main__':
    main()
