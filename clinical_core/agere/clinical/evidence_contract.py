"""Request scope shared by routing, evidence reads, and release."""

from contextlib import closing
from datetime import date
from pathlib import Path
import re
import sqlite3

from ...contracts import digest
from . import patient_ids, requirement_ledger

VERSION = 'ask-evidence-contract/2'
DAY = r'\d{4}-\d{2}-\d{2}'
AVAILABILITY = re.compile(
    rf'\b(?:available|received|posted|documented)\s+(?:by|through|as of)\s+({DAY})\b', re.I)
WINDOW = re.compile(
    rf'\b((?:service|visit|admission|discharge|dispensing|event|measurement) dates?)?'
    rf'\s*(?:from|between)\s+({DAY})\s+(?:to|through|and)\s+({DAY})\b', re.I)
EDITION = re.compile(r'\b(?:performance|measurement|contract|reporting) year\s+(20\d{2})\b', re.I)
CITATION = re.compile(r'\bcite\b|\b(?:exact|original)\s+(?:source\s+)?(?:records?|notes?|citations?|ids?)\b', re.I)
QUOTATION = re.compile(r'\b(?:quote|verbatim|exact wording)\b', re.I)
OTHER_POPULATION = re.compile(
    r'\b(?:peers|other patients|all patients|rest of|entire (?:cohort|warehouse)|'
    r'overall (?:rate|population)|cohort average|population average)\b', re.I)
RECORD_ID = re.compile(r'(?:AGR|WH[CLMNRX]|SRC|REC)-[A-Za-z0-9_-]+',re.I)
EXACT_RECORD_REQUEST = re.compile(
    r'\bcite\s+(?:(?:the|each|both|all)\s+)?(?:(?:exact|original|source|received)\s+)*'
    r'(?P<kind>observations?|(?:claim\s+)?headers?|(?:original\s+)?notes?|(?:FHIR\s+)?resources?)\b',re.I)
NAMED_SOURCE = re.compile(
    r'(?<![\w/.-])(?:(?:DocumentReference|Observation|MedicationAdministration|MedicationRequest|'
    r'DiagnosticReport|ServiceRequest|ImagingStudy|Specimen)/[a-z0-9](?:[a-z0-9.-]{0,62}[a-z0-9])?'
    r'|(?:WHN|WHL|WHX)-CLM-[a-z0-9]+)(?![\w/-]|\.[\w.-])',re.I)
NOTE_PART_START = r'(?:who|what|which|where|when|how|was|were|is|are|had|did|does|has|have|can|could|would|whether)\b'
NOTE_PART_SEPARATOR = re.compile(
    rf'(?:[,?;]\s*(?:and\s+)?|\s+and\s+)(?={NOTE_PART_START})',re.I)
NOTE_INTRO = re.compile(
    r'^\s*(?:according to|in|from|using)\b[^\n?]{0,110}?\b'
    r'(?:(?:DocumentReference/|fhir:fhir:)[a-z0-9.-]+\s*[, :]'
    r'|note(?:\s+(?:from|on|dated)\s+(?:[a-z]{3,9}\.?\s+\d{1,2},?\s+\d{4}'
    r'|\d{4}-\d{2}-\d{2}))?\s*[:,])\s*',re.I)
AVAILABILITY_FIELDS = frozenset({'available_date','availability_date','received_date','first_available_date',
                                 'last_available_date','source_available_date','received_at','available_at'})


def valid_day(day):
    try:
        return date.fromisoformat(day).isoformat() == day
    except (ValueError, TypeError):
        return False


def note_parts(question):
    """Retain each explicit interrogative in a single named-note request."""
    intro=NOTE_INTRO.match(question)
    if intro is None:
        return []
    wording=re.split(r'[.!?;]\s*(?:please\s+)?cite\b',question[intro.end():],maxsplit=1,flags=re.I)[0]
    parts=[part.strip(' ,?.;') for part in NOTE_PART_SEPARATOR.split(wording)]
    if not 1<=len(parts)<=6 or not all(re.match(NOTE_PART_START,p,re.I) and 0<len(p)<=240 for p in parts):
        return []
    return [{'id':f'note:{i}','request':part} for i,part in enumerate(parts,1)]


def build(question, source):
    question = question or ''
    people = sorted({match[0].upper().replace('_', '-') for match in patient_ids.NAMED_FORMAT.finditer(question)})
    cutoff = sorted({day for day in AVAILABILITY.findall(question) if valid_day(day)})
    windows = [{'clock':clock.lower() if clock else 'unspecified', 'start':start, 'end':end}
               for clock,start,end in WINDOW.findall(question) if valid_day(start) and valid_day(end) and start<=end]
    # Comparison requests can name a patient and legitimately require other rows.
    if OTHER_POPULATION.search(question) or re.search(r'\b(?:compare|versus|vs\.?)\b.{0,75}\b(?:cohort|population|peers)\b',question,re.I):
        people=[]
    clauses = re.split(r'(?<=[.!?])\s+|\s*;\s*', question)
    outputs = [{'text':span, 'exact_citation':bool(CITATION.search(span)), 'exact_quote':bool(QUOTATION.search(span))}
               for span in clauses if span.strip()]
    from .request_guard import parts
    spec = {'parts':parts(question),'version': VERSION, 'question_digest': digest(question),
            'source_binding':digest(source) if source is not None else None,
            'named_patients':people, 'availability_cutoffs':cutoff, 'windows':windows,
            'measure_years':sorted(set(EDITION.findall(question))),
            'requirements':requirement_ledger.build(question), 'requested_outputs':outputs}
    from . import question_tasks
    spec['analysis']=question_tasks.plan(question,spec['parts'])
    return {**spec, 'id':digest(spec)}


def check_scope(contract, *, patient=None, start=None, end=None, cutoff=None):
    """Reject an explicit change in a typed executable binding."""
    if not contract:
        return []
    named=contract.get('named_patients') or []
    cutoffs=contract.get('availability_cutoffs') or []
    windows=contract.get('windows') or []
    issues=[]
    if len(named)==1 and patient and patient_ids.normalize(patient) != patient_ids.normalize(named[0]):
        issues.append('The selected patient differs from the request.')
    if len(cutoffs)==1 and cutoff and cutoff!=cutoffs[0]:
        issues.append('The source availability cutoff differs from the request.')
    if len(windows)==1 and start and end and (start,end)!=(windows[0]['start'],windows[0]['end']):
        issues.append('The selected date range differs from the request.')
    return issues


def fallback_cohort(contract, warehouse, question, cohort):
    """Bind a single, unambiguous named patient before a fallback opens SQL."""
    claimed = (contract or {}).get('named_patients') or []
    if cohort is not None or len(claimed)!=1 or not Path(warehouse).is_file():
        return cohort
    people=patient_ids.find(warehouse,question)
    if len(people)==1 and people[0]['status']=='found':
        return [people[0]['patient_id']]
    return cohort


def _shown_rows(result):
    answer=result.get('answer') or {}
    blocks=(answer,result) if isinstance(answer,dict) else (result,)
    for block in blocks:
        for table in block.get('evidence_tables') or []:
            if isinstance(table,dict):
                yield from _rows(table.get('columns') or [],table.get('rows') or [])
        table=block.get('table') or block.get('rows') or []
        if isinstance(table,list):
            yield from _rows([],table)
        elif isinstance(table,dict):
            yield from _rows(table.get('columns') or [],table.get('rows') or [])


def _rows(columns, rows):
    for row in rows:
        if isinstance(row,dict):
            yield row
        elif isinstance(row,(list,tuple)):
            yield dict(zip(columns,row))


def _availability_cutoff(contract):
    cutoffs=(contract or {}).get('availability_cutoffs') or []
    return cutoffs[0] if len(cutoffs)==1 else None


def _late(value, cutoff):
    return isinstance(value,str) and valid_day(value[:10]) and value[:10]>cutoff


def _availability_values(row):
    for key,value in row.items():
        if re.sub(r'[^a-z0-9]+','_',str(key).casefold()).strip('_') in AVAILABILITY_FIELDS:
            yield value


def fallback_table_exceeds_cutoff(contract, columns, rows, *, database=None):
    """Reject the whole query table when any displayed source would exceed the cutoff."""
    cutoff=_availability_cutoff(contract)
    if not cutoff:
        return False
    projected=list(_rows(columns,rows))
    if any(_late(value,cutoff) for row in projected for value in _availability_values(row)):
        return True
    ids=sorted({value for row in projected for value in row.values()
                if isinstance(value,str) and RECORD_ID.fullmatch(value)})
    return any(_late(available,cutoff) for _,_,available in _records(database,ids))


def _record_ids(result, rows):
    answer=result.get('answer') or {}
    cited = list(answer.get('sources') or []) if isinstance(answer,dict) else []
    for item in ((result.get('record_citations') or {}).get('sources') or []):
        if isinstance(item,dict):
            cited.append(item.get('record_id'))
        else:
            cited.append(item)
    cited.extend(value for row in rows for value in row.values())
    return sorted({item for item in cited if isinstance(item,str) and RECORD_ID.fullmatch(item)})


def citation_count(question):
    match=EXACT_RECORD_REQUEST.search(question)
    if not match:
        return 0
    return 2 if re.search(r'\bboth\b', match[0], re.I) else 1


def _named_citations_verified(database, ids, question):
    requested={name.casefold() for name in NAMED_SOURCE.findall(question)}
    if not requested or not ids:
        return not requested
    verified=set()
    try:
        with closing(sqlite3.connect(Path(database).resolve().as_uri()+'?mode=ro',uri=True)) as db:
            for record_id in ids:
                row=db.execute("""SELECT json_extract(payload,'$.source_document_id'),
                             json_extract(payload,'$.source_fhir_reference'),
                             json_extract(payload,'$.source_observation_id'),
                             json_extract(payload,'$.source_medication_request_id'),
                             CASE WHEN json_extract(payload,'$.prescription_id') LIKE 'fhir:fhir:%'
                              THEN 'MedicationRequest/'||substr(json_extract(payload,'$.prescription_id'),11) END,
                             json_extract(payload,'$.payer_claim_id'),
                             json_extract(payload,'$.resourceType')||'/'||json_extract(payload,'$.id')
                             FROM record WHERE record_id=?""",(record_id,)).fetchone()
                verified.update(value.casefold() for value in (row or ()) if isinstance(value,str))
                for value in (row or ()):
                    if isinstance(value,str) and value.lower().startswith('fhir:fhir:'):
                        verified.add(value.lower().replace('fhir:fhir:','documentreference/',1))
    except (sqlite3.Error,TypeError):
        return False
    return requested<=verified


def _records(path, ids):
    if not ids or not path or not Path(path).is_file():
        return []
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True)) as db:
            sources={row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE name IN ('record','retired_source_record')")}
            rows=[]
            for start in range(0,len(ids),256):
                batch=ids[start:start+256]
                inputs=','.join('?' for _ in batch)
                for name in sorted(sources):
                    rows.extend(db.execute(
                        f'SELECT record_id,patient_id,available_date FROM {name} WHERE record_id IN ({inputs})',batch))
            return rows
    except sqlite3.Error:
        return []


def assess(context, result, *, database=None):
    contract=(context or {}).get('evidence_contract')
    if not contract:
        return None
    obs=context.get('observations') or []
    selected={row['evidence'].get('patient_id') for row in obs if row.get('kind')=='selected_patient_chart'}
    subjects=sorted(p for p in selected if isinstance(p,str)) or contract['named_patients']
    scoped_calls=[row['evidence'] for row in obs if row.get('kind')=='bound_execution_scope']
    conflicts=[]
    shown=list(_shown_rows(result))
    ids=_record_ids(result,shown)
    known=_records(database,ids)
    checklists=[item['evidence'] for item in obs if item.get('kind')=='evidence_checklist']
    required_checklists=[item for item in checklists if item.get('required')]
    typed_cutoffs={item['scope'].get('cutoff') for item in required_checklists} - {None}
    cutoff=_availability_cutoff(contract) or (next(iter(typed_cutoffs)) if len(typed_cutoffs)==1 else None)
    if len(subjects)==1 and any(owner and patient_ids.normalize(owner)!=patient_ids.normalize(subjects[0]) for _,owner,_ in known):
        conflicts.append('A cited record belongs to a different patient.')
    if cutoff and (any(_late(available,cutoff) for _,_,available in known)
                   or any(_late(value,cutoff) for row in shown for value in _availability_values(row))):
        conflicts.append('A cited record was received after the requested availability cutoff.')
    findings={}
    for checklist in checklists:
        findings[checklist['operation']] = {
            'scope':checklist['scope'], 'items':checklist['items'], 'source_digest':checklist.get('source_digest')}
        if checklist.get('required'):
            findings[checklist['operation']]['required']=checklist['required']
    exact_requested=any(item['exact_citation'] for item in contract['requested_outputs'])
    citation_state=('resolved' if ids and len({row[0] for row in known})==len(ids)
                    else 'needs_review' if exact_requested else 'unassessed')
    request={key:contract[key] for key in
             ('named_patients','availability_cutoffs','windows','measure_years','requested_outputs')}
    plans=[row['evidence'] for row in obs if row.get('kind')=='source_requirements']
    request['parts']=contract.get('parts',[])
    from . import question_tasks
    request['analysis']=contract.get('analysis') or question_tasks.plan((context or {}).get('original_question',''),request['parts'])
    if plans:
        request['source_requirements']=plans
    if required_checklists and not request['availability_cutoffs'] and cutoff:
        request['availability_cutoffs']=[cutoff]
    return {'version':VERSION, 'id':contract['id'], 'source_binding':contract['source_binding'],
            'request':request,
            'bound_execution_scopes':scoped_calls, 'source_findings':findings,
            'record_citations_resolved':len({row[0] for row in known}), 'record_citations_checked':len(ids),
            'scope_status':'conflict' if conflicts else 'checked' if known or scoped_calls else 'requested',
            'citation_status':'needs_review' if conflicts else citation_state,'conflicts':conflicts}


def _unmet_source_requirements(receipt, result, database):
    """Compare the pre-read plan with the actual answer, even if a reader dropped its checklist."""
    plans=receipt['request'].get('source_requirements',[])
    if not plans:
        return []
    packet=result.get('record_citations') or {}
    cited={s['number']:s for s in packet.get('sources',[]) if isinstance(s,dict) and s.get('number')}
    used={n for finding in packet.get('findings',[]) for n in finding.get('citations',[])}
    verified={row[0] for row in _records(database,_record_ids(result,[]))}
    missing=[]
    for plan in plans:
        check=receipt['source_findings'].get(plan['operation'],{})
        actual={i['id']:i for i in check.get('items',[])}
        for need in plan['items']:
            got=actual.get(need['id'],{})
            numbers=got.get('citation_numbers',[])
            sources=[cited[n] for n in numbers if n in cited and n in used]
            ids={s.get('record_id') for s in sources}
            refs={s.get('source_id') for s in sources}
            if plan['operation']=='fhir_request_plan':
                # Validate the actual rendered findings as well as their source
                # IDs. A surviving citation table cannot cover dropped prose.
                findings=[f for f in packet.get('findings',[]) if set(f.get('citations',[])) & set(numbers)]
                headline=(result.get('answer') or {}).get('headline','')
                if (not findings or got.get('finding_digest')!=digest(findings)
                        or any(f.get('finding','')+''.join(f' [{n}]' for n in f['citations'])
                               not in headline for f in findings)):
                    missing.append(f"Missing rendered evidence for {need['concept'] or need['id']}.")
            if (plan['scope']!=check.get('scope') or any(got.get(k)!=v for k,v in need.items())
                    or got.get('status')!='resolved' or got.get('missing')
                    or len(sources)!=len(numbers) or len(refs)<need['minimum_sources']
                    or ids!=set(got.get('evidence_ids',[])) or not ids<=verified
                    or refs!=set(got.get('source_ids',[]))
                    or any(not (ref or '').startswith(need['resource_type']+'/') for ref in refs)
                    or any(not s.get('field') or not s.get('excerpt') for s in sources)
                    or got.get('citation_digest')!=digest(sources)):
                missing.append(f"Unverified {need['resource_type']} evidence for {need['concept'] or need['id']}.")
    return missing


def protect(result, context, *, database=None):
    receipt=assess(context,result,database=database)
    if receipt is None:
        return result
    result={**result,'evidence_contract':receipt}
    answer=result.get('answer')
    from ..tiered import reconciliation
    if not reconciliation.verify(context or {},result):
        receipt={**receipt,'conflicts':[*receipt['conflicts'],'The reconciled records or source totals changed before release.']}
    if receipt['conflicts'] and isinstance(answer,dict) and answer.get('status') in ('answered','partial'):
        # A receipt or work artifact could expose the same out-of-scope rows as
        # the answer. Preserve only accounting and the withheld decision.
        result={key:result[key] for key in ('new_paid_api_calls','planning_economics','cost_telemetry','cost_receipt')
                if key in result}
        receipt={**receipt,'source_findings':{}}
        result.update(answer={'status':'partial','answer_type':'unsupported',
                              'headline':'The answer could not be released under the requested evidence scope.',
                              'missing':receipt['conflicts'],'sources':[],'table':[],'evidence_tables':[]},
                      evidence_contract=receipt,
                      release_decision={'mode':'enforced','decision':'evidence_scope_conflict','open_findings':receipt['conflicts']},
                      planner_receipt={'route':'evidence_scope_conflict'},
                      program_results=[],workflow=[],clinical_execution_authorized=False)
        return result
    if not isinstance(answer,dict) or answer.get('status') not in ('answered','partial'):
        return result
    question=(context or {}).get('original_question') or ''
    minimum=citation_count(question)
    open_items=_unmet_source_requirements(receipt,result,database)
    if minimum:
        cited=_record_ids(result,[])
        known=_records(database,cited)
        resolved={row[0] for row in known}
        if (len(resolved)<minimum or len(resolved)!=len(cited)
                or not _named_citations_verified(database,cited,question)):
            open_items.append('The requested exact source citations are unresolved.')
    checklists = [checklist for operation, checklist in receipt['source_findings'].items()
                  if checklist.get('required') or operation in ('named_note_parts','dated_lab_observations')]
    for checklist in checklists:
        items={item['id']:item for item in checklist['items']}
        required=checklist.get('required',[])
        open_items.extend(f'Required source finding missing: {key}.' for key in required if key not in items)
        open_items.extend(item['request'] for item in items.values() if item.get('status') != 'resolved')
        if required:
            cited=_record_ids(result,[])
            verified={row[0] for row in _records(database,cited)}
            for key in required:
                item=items.get(key)
                if item and set(item.get('evidence_ids') or [])-verified:
                    open_items.append(f'The exact records supporting {key} are unresolved.')
    from .request_guard import missing_parts
    gaps=missing_parts(receipt,result)
    expected=[o['evidence'] for o in (context or {}).get('observations',[]) if o.get('kind')=='requested_parts']
    fhir_plan=receipt['source_findings'].get('fhir_request_plan',{})
    if (any('part' in item for item in fhir_plan.get('items',[]))
            or any(p.get('operation')=='fhir_request_plan' and any('part' in i for i in p['items'])
                   for p in receipt['request'].get('source_requirements',[]))):
        original=[e for e in expected if e.get('operation')=='fhir_request_plan']
        if len(original)!=1:gaps.append('Missing or ambiguous pre-selection evidence requirements.')
    for expectation in expected:
        declared=receipt['request'].get('source_requirements',[])
        if expectation['operation']=='fhir_request_plan':
            from ..tiered import note_proof
            issues=note_proof.release(question,expectation,receipt,result,database)
            gaps.extend(issues)
            receipt['note_evidence_review']={'passed':not issues,'issues':issues}
        bound={item.get('part'):item.get('request') for p in declared
               if p.get('operation')==expectation['operation'] and p.get('scope')==expectation['scope']
               for item in p['items']}
        gaps.extend('Missing original request: '+part for idx,part in enumerate(expectation['parts'])
                    if bound.get(idx)!=part)
    from . import question_tasks
    gaps.extend(question_tasks.check(question,receipt,result,database))
    open_items.extend(gaps)
    if gaps or minimum or checklists or receipt['request'].get('source_requirements'):
        receipt['completion_status']='partial' if open_items or answer['status']=='partial' else 'verified'
        receipt['open_requirements']=open_items
        if not open_items and answer['status']=='answered':
            result['release_decision']={**result.get('release_decision',{}),'mode':'enforced',
                'decision':'verified_findings','open_findings':[]}
    if open_items:
        missing=list(dict.fromkeys([*answer.get('missing',[]),*open_items]))
        result['answer']={**answer,'status':'partial','missing':missing}
        result['release_decision']={**result.get('release_decision',{}),'mode':'enforced',
            'decision':'partial_findings','open_findings':missing}
    return result
