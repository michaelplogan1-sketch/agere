"""Read reviewed measure rosters and original lab/vital result components."""
from datetime import date
import json
import math

from .clinical_intake import DOCUMENTS, _identifier_set, _original, _records


SCHEMA = 'observed-quality-intake/1'
MEASURES = {'cms122v14': ('glycemic', {'hba1c','gmi'}, '%'),
            'cms165v14': ('blood_pressure', {'systolic','diastolic'}, 'mmHg')}
RESULTS = {'labs','vitals','observations'}


def _definitions(db, reference):
    if set(reference)!={'coverage_record_id','mapping_record_id'}:
        raise ValueError('Quality intake requires an original coverage and observation mapping record')
    coverage=_original(db,reference['coverage_record_id'])
    reviewed=coverage.body.get('reviewed_quality_panel') or {}
    mapping=_original(db,reference['mapping_record_id'],reviewed.get('as_of'))
    spec=mapping.body.get('reviewed_quality_mapping') or {}
    measure=str(reviewed.get('measure_id') or '').lower()
    year=reviewed.get('period_year')
    panel=reviewed.get('panel_id')
    cycle=reviewed.get('as_of')
    snapshot=db.execute("SELECT value FROM meta WHERE key='as_of'").fetchone()
    if (measure not in MEASURES or type(year) is not int or not snapshot or snapshot[0]!=cycle
            or coverage.event>cycle or coverage.available>cycle or not panel or coverage.patient!=panel
            or reviewed.get('coverage_complete') is not True):
        raise ValueError('Quality intake requires its complete reviewed panel at the prepared snapshot cutoff')
    people=_identifier_set(reviewed.get('patients'))
    if type(reviewed.get('expected_roster_count')) is not int or reviewed['expected_roster_count']!=len(people):
        raise ValueError('The original quality coverage receipt has an incomplete patient roster')
    rows=db.execute("""SELECT period_start,period_end,rule_kind,source_ids FROM received_workflow_version
                       WHERE operation='reviewed_quality' AND entity=? AND period_year=?""",(measure,year)).fetchall()
    if len(rows)!=1:
        raise ValueError('Register the exact official quality measure version before intake')
    start,end,kind,source_ids=rows[0]
    expected,classes,unit=MEASURES[measure]
    if (kind!=expected or spec.get('measure_id','').lower()!=measure or spec.get('period_year')!=year
            or spec.get('authority_record_id') not in json.loads(source_ids) or cycle<end):
        raise ValueError('The local observation mapping is not bound to the requested official measure and period')
    _original(db,spec['authority_record_id'],cycle)
    codes=spec.get('observation_codes')
    allowed=_identifier_set(spec.get('ehr_sources'))
    if (not allowed or not isinstance(codes,dict) or set(codes.values())!=classes
            or any(not isinstance(k,str) or not k.strip() for k in codes)):
        raise ValueError('The reviewed observation mapping needs exact codes for each measured input')
    definitions={'measure_id':measure,'period_year':year,'panel_id':panel}
    return definitions,people,coverage,mapping,allowed,codes,unit,(start,end),cycle


def _review(person,rows,measure,year):
    found=[]
    for record in rows:
        if record.stream not in DOCUMENTS:
            continue
        payload=record.body.get('quality_eligibility_review')
        if (isinstance(payload,dict) and str(payload.get('measure_id','')).lower()==measure
                and payload.get('period_year')==year):
            found.append((record,payload.get('status')))
    if not found:
        raise ValueError(f'Original reviewed eligibility missing for {person}')
    latest=max(r.event for r,_ in found)
    selected=[r for r in found if r[0].event==latest]
    if len({status for _,status in selected})!=1:
        raise ValueError(f'Conflicting quality eligibility decisions for {person}')
    record,status=max(selected,key=lambda item:item[0].order)
    if status not in ('included','excluded','not_eligible'):
        raise ValueError('Quality eligibility must retain the approved states')
    return record,status


def _quantity(value,unit,expected):
    if expected=='mmHg' and unit=='mm[Hg]':
        unit='mmHg'
    if value is None:
        return None,expected
    if type(value) not in (int,float) or not math.isfinite(value) or unit!=expected:
        raise ValueError('Selected quality observation has an unverified value or unit')
    return value,unit


def _observations(record,codes,unit,period):
    if record.stream not in RESULTS or not period[0]<=record.event<=period[1]:
        return []
    body=record.body
    state=body.get('result_status') or body.get('status')
    if state not in ('final','amended','corrected'):
        return []
    if body.get('quality_input_qualifies') is not True:
        return []
    inputs=body.get('components') or [body]
    if not isinstance(inputs,list):
        raise ValueError('Quality observation components must be an original structured list')
    observed={}
    for entry in inputs:
        if not isinstance(entry,dict):
            raise ValueError('Unrecognized original observation component')
        code=entry.get('loinc') or entry.get('code')
        if code not in codes:
            continue
        kind=codes[code]
        if kind in observed:
            raise ValueError('Duplicate original component for a single measure input')
        value,units=_quantity(entry.get('value'),entry.get('unit'),unit)
        observed[kind]={'observed_on':record.event,'kind':kind,'value':value,'unit':units,
                        'qualifies':1,'observation_id':record.id}
    return list(observed.values())


def compile_intake(db,manifest):
    scopes=manifest.get('scopes')
    if not isinstance(scopes,list) or not scopes:
        raise ValueError('Quality intake needs explicit source scopes')
    tables={'reviewed_quality_panel':[],'reviewed_quality_roster':[],'reviewed_quality_observation':[]}
    seen=set()
    for reference in scopes:
        prefix,people,coverage,mapping,allowed,codes,unit,period,cycle=_definitions(db,reference)
        key=tuple(prefix.values())
        if key in seen:
            raise ValueError('Duplicate reviewed quality panel scope')
        seen.add(key)
        received=_records(db,people,cycle,allowed)
        tables['reviewed_quality_panel'].append({**prefix,'expected_roster_count':len(people),'complete':1,
                                                  'completeness_record_id':coverage.id})
        for patient in sorted(people):
            source,status=_review(patient,received[patient],prefix['measure_id'],prefix['period_year'])
            tables['reviewed_quality_roster'].append({**prefix,'patient_id':patient,'status':status,'review_id':source.id})
            if status!='included':
                continue
            for raw in received[patient]:
                for observation in _observations(raw,codes,unit,period):
                    tables['reviewed_quality_observation'].append({**prefix,'patient_id':patient,**observation})
    return tables
