"""Patient-scoped source tables for questions reconciling notes with clinical events.

Only complete, bounded relations are supplied. An empty relation is a useful
observed finding; a missing schema or a result beyond the display budget is not.
"""
from dataclasses import dataclass
import json
import re

from . import bound_evidence, store


@dataclass(frozen=True)
class Domain:
    table: str
    terms: str
    clock: str
    fields: str
    meaning: str


DOMAINS = (
    Domain('condition', r'diagnos|problem list|condition list', 'event_date',
           'record_id concept icd10 label source_table diagnosis_basis diagnosis_date event_date recorded_date available_date is_diagnosis',
           'Recorded condition entries; billing diagnoses are a separate source'),
    Domain('prescription', r'prescri|\borders?\b', 'ordered_date',
           'record_id drug_name ordered_date indication organization_id fill_status available_date',
           'Prescriber orders and their source-reported fill status; an order is not a pharmacy dispensing'),
    Domain('fill', r'dispens|\bfills?\b|pharmacy|pick.?up', 'fill_date',
           'fill_id drug_name fill_date days_supply supply_end sources record_ids',
           'Received dispensing history; supply does not establish adherence, current taking, or outside supply'),
    Domain('measurement',r'\blabs?\b|result|a1c|blood (?:work|pressure)|ldl|egfr|creatinine|potassium|heart rate', 'event_date',
           'record_id concept name event_date available_date value value_text unit result_status result_current value_censor excluded_reason',
           'Observed results, including nonnumeric, nonfinal and excluded rows; use the requested clock and status'),
    Domain('allergy_entry',r'allerg|reaction', 'first_recorded',
           'record_id substance_received substance reaction free_text status first_recorded last_confirmed',
           'Recorded allergy entries with the reported substance and reaction'),
    Domain('medication',r'medication list|medications? (?:on file|are|listed)|taking|medicines? list', 'event_date',
           'record_id drug_name source_stream evidence status event_date available_date',
           'Medication evidence by source; a list or order alone cannot establish use'),
)


def complete_rows(db, spec, patient, known, max_rows=28):
    fields = [name for name in spec.fields.split() if name in known]
    if not {'patient_id',spec.clock} <= known or len(fields)<3:
        return None
    sql = f"SELECT {','.join(fields)} FROM {spec.table} WHERE patient_id=:patient ORDER BY {spec.clock},1"
    params = {'patient':patient}
    cols, rows = store.run(sql+' LIMIT '+str(max_rows+1),params,db=db)
    if len(rows)>max_rows or len(json.dumps(rows,ensure_ascii=False))>4000:
        # Preserve categorical coverage on larger charts. A row count alone
        # cannot tell the analyst which actual codes, medicines or dates exist.
        keys=[k for k in ('concept','icd10','label','diagnosis_date','drug_class','drug_name','substance','status') if k in fields]
        if keys and spec.table!='measurement':
            by=','.join(keys)
            grouped=(f'SELECT {by},min({spec.clock}) AS first_event,max({spec.clock}) AS last_event,'
                     f'count(*) AS source_rows FROM {spec.table} WHERE patient_id=:patient GROUP BY {by} ORDER BY {by}')
            cols,groups=store.run(grouped+' LIMIT 65',params,db=db)
            if len(groups)<=64 and len(json.dumps(groups,ensure_ascii=False))<=6000:
                return dict(source=spec.meaning+'. Complete grouped register for this person; first and last event are separate from onset.',
                            sql=grouped,params=params,columns=cols,rows=groups,bound=True,input_only=True)
        # Supply a true observation for navigation; no sampled row may stand in for complete events.
        sql = f'SELECT count(*) AS source_rows,min({spec.clock}) AS first_event,max({spec.clock}) AS latest_event FROM {spec.table} WHERE patient_id=:patient'
        return bound_evidence.packet(db,spec.meaning+'; inventory only. Query this source for any item-level result.',sql,params)
    return dict(source=spec.meaning+'; complete rows for this person across the snapshot. Apply the requested dates separately.',
                sql=sql,params=params,columns=cols,rows=rows,bound=True)


def collect(question, db, patient, *, available_sources=()):
    """Supply missing modalities on compound patient questions before the analyst plans."""
    domains = [s for s in DOMAINS if re.search(s.terms,question,re.I)]
    notes = bool(re.search(r'\b(?:notes?|documented|wrote|written)\b',question,re.I))
    stay_clock = bool(re.search(r'\b(?:stay|admission|hospitalization)\b',question,re.I)
                      and re.search(r'length|how long|agree|care began|when .*?(?:arriv|began|left|discharg)',question,re.I))
    if not patient or (not domains and not notes and not stay_clock):
        return []
    if not db.execute("SELECT 1 FROM patient WHERE patient_id=? LIMIT 1",(patient,)).fetchone():
        return []
    result=[]
    days,_=bound_evidence.dates_in(question)
    if stay_clock and 0<len(days)<=4:
        periods = (('stay','admit_date','discharge_date','admit_time_utc discharge_time_utc los_days los_days_elapsed stay_source',
                    'Individual stay, in its original calendar dates and UTC timestamps.'),
                   ('visit_group','start_date','end_date','visit_group_id has_inpatient inpatient_admit discharge_time los_days los_hours n_members sources',
                    'Grouped encounter, which can span multiple source encounters. A shared end date alone does not prove identical start or duration.'))
        params={'patient':patient,'days':json.dumps(sorted(days))}
        for source,admit,discharge,extra,meaning in periods:
            fields={r[1] for r in db.execute('PRAGMA table_info('+source+')')}
            if not {'patient_id',admit,discharge}<=fields:
                continue
            names=[admit,discharge,*[k for k in extra.split() if k in fields]]
            sql=(f"SELECT {','.join(names)} FROM {source} WHERE patient_id=:patient AND "
                 f"({admit} IN (SELECT value FROM json_each(:days)) OR {discharge} IN (SELECT value FROM json_each(:days))) "
                 f"ORDER BY {admit},{discharge}")
            cols,rows=store.run(sql+' LIMIT 21',params,db)
            if len(rows)<=20:
                result.append(dict(source=meaning+' Reconcile differences explicitly with original notes before reporting agreement.',
                                   sql=sql,params=params,columns=cols,rows=rows,bound=True,input_only=True))
    for domain in domains:
        if domain.table in available_sources and domain.table!='condition':continue
        known={c[1] for c in db.execute('PRAGMA table_info('+domain.table+')')}
        entry=complete_rows(db,domain,patient,known)
        if entry:
            result.append(entry)
    if notes and 0<len(days)<=4:
        fields={c[1] for c in db.execute('PRAGMA table_info(clinical_note)')}
        required={'record_id','patient_id','event_date','available_date','signed_date','note_type'}
        if required <= fields:
            params={'patient':patient,'days':json.dumps(sorted(days))}
            sql="""SELECT record_id,note_type,event_date AS note_date,signed_date,available_date
                   FROM clinical_note WHERE patient_id=:patient AND event_date IN (SELECT value FROM json_each(:days))
                   ORDER BY event_date,record_id"""
            cols,rows=store.run(sql+' LIMIT 4',params,db=db)
            if 0<len(rows)<=3:
                result.append(dict(source='Original notes with a note date explicitly mentioned in the question. '
                                          'Use the note words, dates and source IDs; report the separate availability date when relevant.',
                                   sql=sql,params=params,columns=cols,rows=rows,bound=True,review_notes=True))
    return result
