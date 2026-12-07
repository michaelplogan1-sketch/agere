"""Request scope shared by routing, evidence reads, and release."""

from contextlib import closing
from datetime import date
from pathlib import Path
import re
import sqlite3

from ...contracts import digest
from . import patient_ids, requirement_ledger

VERSION = 'ask-evidence-contract/1'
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


def _record_ids(result):
    answer=result.get('answer') or {}
    cited = list(answer.get('sources') or []) if isinstance(answer,dict) else []
    for item in ((result.get('record_citations') or {}).get('sources') or []):
        if isinstance(item,dict):
            cited.append(item.get('record_id'))
        else:
            cited.append(item)
    return sorted({item for item in cited if isinstance(item,str)
                   and re.fullmatch(r'(?:AGR|WHN|WHL|SRC|REC)-[A-Za-z0-9_-]+',item,re.I)})[:250]


def _records(path, ids):
    if not ids or not path or not Path(path).is_file():
        return []
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True)) as db:
            sources={row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE name IN ('record','retired_source_record')")}
            inputs=','.join('?' for _ in ids)
            return [row for name in sorted(sources)
                    for row in db.execute(f'SELECT record_id,patient_id,available_date FROM {name} WHERE record_id IN ({inputs})',ids)]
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
    ids=_record_ids(result)
    known=_records(database,ids)
    cutoff=contract['availability_cutoffs']
    if len(subjects)==1 and any(owner and patient_ids.normalize(owner)!=patient_ids.normalize(subjects[0]) for _,owner,_ in known):
        conflicts.append('A cited record belongs to a different patient.')
    if len(cutoff)==1 and any(available and valid_day(available[:10]) and available[:10]>cutoff[0] for _,_,available in known):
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
