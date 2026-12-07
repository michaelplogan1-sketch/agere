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
RECORD_ID = re.compile(r'(?:AGR|WHN|WHL|SRC|REC)-[A-Za-z0-9_-]+',re.I)
AVAILABILITY_FIELDS = frozenset({'available_date','availability_date','received_date','first_available_date',
                                 'last_available_date','source_available_date','received_at','available_at'})


def valid_day(day):
    try:
        return date.fromisoformat(day).isoformat() == day
    except (ValueError, TypeError):
        return False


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
    spec = {'version': VERSION, 'question_digest': digest(question),
            'source_binding':digest(source) if source is not None else None,
            'named_patients':people, 'availability_cutoffs':cutoff, 'windows':windows,
            'measure_years':sorted(set(EDITION.findall(question))),
            'requirements':requirement_ledger.build(question), 'requested_outputs':outputs}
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
    cutoff=_availability_cutoff(contract)
    if len(subjects)==1 and any(owner and patient_ids.normalize(owner)!=patient_ids.normalize(subjects[0]) for _,owner,_ in known):
        conflicts.append('A cited record belongs to a different patient.')
    if cutoff and (any(_late(available,cutoff) for _,_,available in known)
                   or any(_late(value,cutoff) for row in shown for value in _availability_values(row))):
        conflicts.append('A cited record was received after the requested availability cutoff.')
    checklists=[item['evidence'] for item in obs if item.get('kind')=='evidence_checklist']
    findings={}
    for checklist in checklists:
        findings[checklist['operation']] = {
            'scope':checklist['scope'], 'items':checklist['items'], 'source_digest':checklist.get('source_digest')}
    exact_requested=any(item['exact_citation'] for item in contract['requested_outputs'])
    citation_state=('resolved' if ids and len({row[0] for row in known})==len(ids)
                    else 'needs_review' if exact_requested else 'unassessed')
    return {'version':VERSION, 'id':contract['id'], 'source_binding':contract['source_binding'],
            'request':{key:contract[key] for key in ('named_patients','availability_cutoffs','windows','measure_years','requested_outputs')},
            'bound_execution_scopes':scoped_calls, 'source_findings':findings,
            'record_citations_resolved':len({row[0] for row in known}), 'record_citations_checked':len(ids),
            'scope_status':'conflict' if conflicts else 'checked' if known or scoped_calls else 'requested',
            'citation_status':'needs_review' if conflicts else citation_state,'conflicts':conflicts}


def protect(result, context, *, database=None):
    receipt=assess(context,result,database=database)
    if receipt is None:
        return result
    result={**result,'evidence_contract':receipt}
    answer=result.get('answer')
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
