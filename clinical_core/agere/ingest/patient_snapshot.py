"""Import a received single-patient R4 vital-signs and medication-order snapshot."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from .fhir import flatten

# Native concepts used by both the Epic exhibit and the Agere semantic store.
CONCEPT = {'8480-6':'systolic_bp','8462-4':'diastolic_bp','29463-7':'weight','3141-9':'weight',
           '8867-4':'heart_rate','8310-5':'temperature','8302-2':'height','9279-1':'respiratory_rate'}
TABLES = ('patient','record','meta','measurement','medication','prescription')


def display(concept):
    return concept.get('text') or next((c['display'] for c in concept.get('coding',[]) if c.get('display')),None)


def insert(db, table, fields):
    columns=', '.join(fields)
    bindings=', '.join('?' for _ in fields)
    db.execute(f'INSERT INTO {table} ({columns}) VALUES ({bindings})',tuple(fields.values()))


def import_chart(received, schema, output):
    received,output=Path(received),Path(output)
    if output.exists():
        raise FileExistsError(output)
    source=json.loads(received.read_text())
    person=source['patient']
    as_of=source['retrieved'][:10]
    with TemporaryDirectory(dir=output.parent) as folder:
        candidate=Path(folder)/'chart.sqlite3'
        with closing(sqlite3.connect(candidate)) as db, closing(sqlite3.connect(Path(schema).resolve().as_uri()+'?mode=ro',uri=True)) as definitions:
            for table in TABLES:
                db.execute(definitions.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone()[0])
            coverage='Patient, vital-sign observations and medication orders received. Pharmacy dispensing, medication administration and actual use are outside this snapshot.'
            db.executemany('INSERT INTO meta(key,value) VALUES (?,?)',[
                ('as_of',as_of),('version','r4-patient-snapshot/1'),('source',source['source']),('coverage',coverage),
                ('snapshot_sha256',hashlib.sha256(received.read_bytes()).hexdigest())])
            seen=set()
            for resource in source['resources']:
                kind=resource['resourceType']
                _,flat=flatten(resource)
                if flat['patient_id']!=person or kind not in ('Patient','Observation','MedicationRequest'):
                    raise ValueError('Outside the single-patient snapshot contract')
                rid=kind+'/'+resource['id']
                if rid in seen:
                    raise ValueError('Duplicate resource')
                seen.add(rid)
                when=resource.get('effectiveDateTime') or (resource.get('effectivePeriod') or {}).get('start') or resource.get('authoredOn')
                day=when[:10] if when else None
                stream={'Patient':'patients','Observation':'vitals','MedicationRequest':'prescriptions'}[kind]
                insert(db,'record',dict(record_id=rid,patient_id=person,stream=stream,event_date=day,
                    recorded_date=(resource.get('issued') or when or '')[:10] or None,available_date=as_of,payload=json.dumps(resource,separators=(',',':'))))
                if kind=='Patient':
                    insert(db,'patient',dict(patient_id=person,birth_date=resource.get('birthDate'),sex_reported=resource.get('gender')))
                elif kind=='MedicationRequest':
                    ref=resource.get('medicationReference') or {}
                    contained=next((v for v in resource.get('contained',[]) if '#'+v['id']==ref.get('reference') and v['resourceType']=='Medication'),{})
                    drug=display(resource.get('medicationCodeableConcept') or {}) or ref.get('display') or display(contained.get('code') or {})
                    status=resource.get('status')
                    evidence='reported medication order' if resource.get('reportedBoolean') or resource.get('reportedReference') else 'prescription order'
                    insert(db,'medication',dict(record_id=rid,patient_id=person,source_stream=stream,evidence=evidence,
                        drug_name=drug,status=status,event_date=day,available_date=as_of,rxnorm=flat.get('rxnorm_code')))
                    if not resource.get('doNotPerform') and status!='entered-in-error':
                        insert(db,'prescription',dict(record_id=rid,patient_id=person,drug_name=drug,ordered_date=day,
                            order_class=resource.get('intent'),available_date=as_of,rxcui=flat.get('rxnorm_code'),encounter_id=flat.get('encounter_id')))
                else:
                    for part in [resource,*resource.get('component',[])]:
                        if 'valueQuantity' not in part:continue
                        code=part.get('code') or {}
                        loinc=next((c['code'] for c in code.get('coding',[]) if c.get('system')=='http://loinc.org'),None)
                        q=part['valueQuantity'];unit=q.get('unit') or q.get('code');status=resource.get('status')
                        insert(db,'measurement',dict(record_id=rid,patient_id=person,source_table=stream,concept=CONCEPT.get(loinc),
                            name=display(code),value=q.get('value'),unit=unit,value_censor=q.get('comparator'),
                            event_date=day,event_time=when,available_date=as_of,loinc=loinc,result_status=status,
                            component=display(code) if part is not resource else None,result_current=int(status in ('final','amended','corrected'))))
            if len(seen)!=len(source['resources']) or db.execute('SELECT count(*) FROM patient').fetchone()!=(1,):
                raise ValueError('Snapshot incomplete')
            db.commit()
        candidate.rename(output)
