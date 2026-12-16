"""Resolve a governed monthly summary to the received records, including earlier slot versions."""
from collections import defaultdict
import json

from ...contracts import digest
from . import reconciliation
from .structured_workflows import Workflow


def plan(db,domain,month,cutoff):
    schedule = domain=='schedule_outcomes'
    name = 'appointment' if schedule else 'immunization'
    if not db.execute("SELECT 1 FROM meta WHERE key='version' AND value LIKE 'semantic-layer/%'").fetchone():
        return None
    if not db.execute('SELECT 1 FROM sqlite_master WHERE name=?',(name,)).fetchone():
        return None
    if schedule:
        # A scheduling ledger can contain a final update carrying no slot.
        # Keep the receipt ID of the status separate from that of the slot.
        sql = """WITH candidates AS (
            SELECT a.patient_id, json_extract(r.payload,'$.source_system') AS source,
                   a.appointment_id, a.scheduled_date, json_extract(r.payload,'$.status') AS outcome,
                   r.available_date,r.record_id, row_number() OVER (
                       PARTITION BY a.appointment_id ORDER BY r.available_date DESC,
                       json_extract(r.payload,'$.available_time') DESC,
                       json_extract(r.payload,'$.version_seq') DESC,r.record_id DESC) AS position
            FROM record r JOIN appointment a ON a.appointment_id=json_extract(r.payload,'$.appointment_id')
                AND a.patient_id=r.patient_id
            WHERE r.stream='appointments' AND r.available_date<=:cutoff
                AND substr(a.scheduled_date,1,7)=:month AND a.scheduled_date<=:cutoff
        ) SELECT patient_id,source,appointment_id,scheduled_date,outcome,available_date,record_id
          FROM candidates WHERE position=1 ORDER BY appointment_id"""
    else:
        # This relation is one current record per dose. There is no mandatory
        # FHIR identifier on a warehouse-native administration.
        sql = """SELECT i.patient_id,json_extract(r.payload,'$.source_system'),i.record_id,
                 i.event_date,i.status,i.available_date,i.record_id
            FROM immunization i JOIN record r ON i.record_id=r.record_id AND i.patient_id=r.patient_id
            WHERE r.stream='immunizations' AND substr(i.event_date,1,7)=:month
              AND i.event_date<=:cutoff AND i.available_date<=:cutoff ORDER BY i.record_id"""
    return Workflow('registry_'+domain+'/1',sql,dict(month=month,cutoff=cutoff),('record_id',))


def verify(db,domain,params,rows,known,kept,given):
    if not rows or any(not all(row) or row[4] not in known or
                       not all(reconciliation.valid_day(row[i]) for i in (3,5)) for row in rows):
        return None
    schedule = domain=='schedule_outcomes'
    args = (params['month']+'-%',params['cutoff'])
    if schedule:
        events = db.execute("""SELECT appointment_id, patient_id, scheduled_date, final_status
            FROM appointment WHERE scheduled_date LIKE ? AND scheduled_date<=?""",args)
        missing = db.execute('SELECT count(*) FROM appointment WHERE scheduled_date IS NULL').fetchone()[0]
    else:
        events = db.execute("""SELECT record_id, patient_id, event_date, status FROM immunization
            WHERE event_date LIKE ? AND event_date<=? AND available_date<=?""",args+(params['cutoff'],))
        missing = db.execute('SELECT count(*) FROM immunization WHERE event_date IS NULL AND available_date<=?',
                             (params['cutoff'],)).fetchone()[0]
    reference = {key:(person,day,outcome) for key,person,day,outcome in events}
    if (len(reference)!=len(rows) or reference!={r[2]:(r[0],r[3],r[4]) for r in rows}
            or len({r[-1] for r in rows})!=len(rows)):
        return None
    stream = 'appointments' if schedule else 'immunizations'
    versions = defaultdict(list)
    # Fetch all versions of the scoped events without trusting the winning SQL row.
    key_sql = "json_extract(payload,'$.appointment_id')" if schedule else 'record_id'
    for pid,day,available,rid,raw in db.execute(
            f"""SELECT patient_id,event_date,available_date,record_id,payload FROM record
                WHERE stream=? AND {key_sql} IN (SELECT value FROM json_each(?))""",
            (stream,json.dumps(list(reference)))):
        if not reconciliation.valid_day(available):
            return None
        if available>params['cutoff']:
            continue
        body = json.loads(raw)
        if not isinstance(body,dict):
            return None
        key = body.get('appointment_id') if schedule else rid
        if key not in reference or pid!=reference[key][0]:
            return None
        if schedule:
            day = (body.get('scheduled_date') or body.get('slot_start') or '')[:10]
        outcome = body.get('status' if schedule else 'administration_status')
        order = (available,body.get('available_time') or '',body.get('version_seq',-1))
        versions[key].append((order,rid,day,outcome,body.get('source_system')))
    slots = []
    for person,source,key,day,outcome,available,rid in rows:
        history = sorted(versions[key],reverse=True)
        if not history or (len(history)>1 and history[0][0]==history[1][0]):
            return None
        rank,record,slot,status,system = history[0]
        if (record,status,rank[0],system)!=(rid,outcome,available,source):
            return None
        if slot!=day:
            if slot or not schedule:
                return None
            witness = next((item for item in history if item[2]),None)
            if not witness or witness[2]!=day:
                return None
            slots.append((key,day,witness[1]))
    if schedule:
        counts = {'kept':sum(v[2] in kept for v in reference.values()),
                  'no-shows':sum(v[2]=='no_show' for v in reference.values())}
    else:
        recipients = [v[0] for v in reference.values() if v[2] in given]
        counts = {'doses administered':len(recipients),'distinct patients':len(set(recipients))}
    return dict(records=len(reference),membership=digest(sorted(reference.items())),stream=stream,
                tallies=counts,slot_witnesses=slots,undated=missing)
