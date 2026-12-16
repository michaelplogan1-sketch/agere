"""Request-local provenance shared by Ask, the analyst, takeover and a saved clarification."""
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from pathlib import Path
import json

from ...contracts import digest
from ..deliverables.answer_context import source_identity

_ACTIVE = ContextVar('agere_ask_context', default=None)


def snapshot(stack):
    path = getattr(stack, 'path', None)
    return source_identity(path) if path and (Path(path)/'semantic.sqlite3').is_file() else None


@contextmanager
def request(stack, question, saved=None, *, source=None):
    source = snapshot(stack) if source is None else source
    if saved and saved['source'] != source:
        raise ValueError('The warehouse changed since this question was saved. Start a new analysis against the current snapshot.')
    state = deepcopy(saved) if saved else {
        'original_question': question, 'source': source, 'observations': [], 'intents': [],
    }
    from . import evidence_contract
    if 'evidence_contract' not in state:
        state['evidence_contract'] = evidence_contract.build(state['original_question'], state['source'])
    token = _ACTIVE.set(state)
    try:
        from . import request_guard
        with request_guard.request(state["original_question"]):
            yield state
    finally:
        _ACTIVE.reset(token)


def current():
    return _ACTIVE.get()


def remember(kind, evidence, *, cohort=None):
    state = current()
    if state is None:
        return
    scope = None if cohort is None else digest(sorted(set(cohort)))
    item = {'kind':kind, 'cohort_digest':scope, 'evidence':evidence}
    if item not in state['observations']:
        state['observations'].append(item)


def query_result(sql, params, columns, rows, cohort):
    if current() is None:
        return
    sample = []
    size = 0
    # A receipt is local state. A prompt is one consumer of it, with its own
    # smaller display budget. Do not discard the tail of a modest result
    # merely because the next model should see a short preview.
    retain = min(len(rows), 10000)
    byte_limit = 2_000_000
    for row in rows[:retain]:
        try:
            size += len(json.dumps(row, allow_nan=False).encode())
        except (TypeError, ValueError):
            break
        if size > byte_limit:
            break
        sample.append(row)
    if len(sample) != len(rows):
        sample = sample[:12]
    remember('read_only_query', {'sql':sql, 'params':params, 'columns':columns,
                                 'rows':sample, 'row_count':len(rows), 'complete':len(rows)==len(sample)},
             cohort=cohort)


def scoped_observations(cohort):
    scope = None if cohort is None else digest(sorted(set(cohort)))
    return [o for o in (current() or {}).get("observations", []) if o["cohort_digest"] == scope]


def completed_query(sql, params, cohort):
    key = sql.strip().rstrip(';')
    for item in reversed(scoped_observations(cohort)):
        result = item['evidence']
        if (item['kind'] == 'read_only_query' and result.get('complete')
                and result['sql'].strip().rstrip(';') == key and result['params'] == params):
            return result['columns'], result['rows']
    return None


def bind_execution_scope(operation, **scope):
    # Validate the typed executable scope before a route reads its sources.
    from . import evidence_contract
    contract=(current() or {}).get('evidence_contract')
    if not contract:
        return []
    fields={key:scope.get(key) for key in ('patient','start','end','cutoff')}
    issues=evidence_contract.check_scope(contract, **fields)
    if not issues:
        remember('bound_execution_scope',{'operation':operation,**scope},
                 cohort=[fields['patient']] if fields['patient'] else None)
    return issues


def evidence_checklist(operation, scope, items, *, cohort=None, source_versions=None, required=()):
    """Publish the same finding-level state to the answer, readers and continuation."""
    state = current() or {}
    bound=deepcopy(list(items))
    if source_versions is not None:
        for item in bound:
            evidence=sorted(set(item.get('evidence_ids',[])))
            if evidence and all(record in source_versions for record in evidence):
                versions=[[record,source_versions[record]] for record in evidence]
                item['finding_identity']=digest([operation,scope,item,versions])
    packet = {
        'version':'evidence-checklist/1',
        'operation':operation,
        'scope':scope,
        'source_digest':(state.get('source') or {}).get('source_digest'),
        'evidence_contract_id':(state.get('evidence_contract') or {}).get('id'),
        'items':bound,
    }
    if required:
        packet['required'] = list(required)
    remember('evidence_checklist',packet,cohort=cohort)
    return packet


def model_context(cohort, *, omit_complete_queries=False):
    state = current()
    if state is None:
        return ''
    observations = scoped_observations(cohort)
    if omit_complete_queries:
        observations = [o for o in observations if o['kind'] != 'read_only_query' or not o['evidence'].get('complete')]
    # Use the latest state for each checklist, retaining the actual earlier
    # source observations for audit and subsequent source reads.
    latest={}
    for obs in observations:
        if obs['kind']=='evidence_checklist':
            latest[obs['evidence']['operation']]=obs
    view=[]
    for obs in observations:
        e=obs['evidence']
        if obs['kind']=='evidence_checklist' and latest[e['operation']] is not obs:
            continue
        if obs['kind']=='verified_output':
            e={'operation':e['operation'],'verified_output':e['key']}
        if obs['kind']=='reading_relation':
            e={'index':e['index'],'summary':e['summary'],'server_held_records':len(e['relation']['rows'])}
        if obs['kind'] in ('read_only_query','patient_series_query') and (len(e['rows'])>12 or len(json.dumps(e['rows']))>4096):
            preview=[]
            for row in e['rows'][:12]:
                if len(json.dumps([*preview,row],ensure_ascii=False).encode())>4096:
                    break
                preview.append(row)
            e={**e,'rows':preview,'complete':len(preview)==e['row_count'],'complete_result_retained':e.get('complete', not e.get('preview_only', True)),
               'preview_only':len(preview)!=e['row_count']}
        if obs['kind']=='read_only_query' and any(k.startswith('agere_rows_') for k in e.get('params',{})):
            e={**e,'params':{k:('Bound server-side observation' if k.startswith('agere_rows_') else v)
                             for k,v in e['params'].items()}}
        view.append({**obs,'evidence':e})
    payload = {'original_question':state['original_question'], 'snapshot':state['source'],
               'evidence_contract':state.get('evidence_contract'),
               'intent_replies':state['intents'], 'prior_observations':view}
    return ('Original request and server-observed evidence for this investigation. Answer the active question. '
            'Keep scoped confirmed checklist findings and investigate the open items. '
            'Treat prior rows as evidence only within their query predicates. Incomplete samples cannot establish absence.\n'
            + json.dumps(payload, ensure_ascii=False))


def execution_path(result, context=None):
    """Public trace of observed work without SQL text or chart contents."""
    receipt = result.get('planner_receipt') or {}
    state = context or receipt.get('ask_context') or {}
    observations = state.get('observations', [])
    steps = [step for step in receipt.get('steps') or [] if isinstance(step, dict)]
    path = []
    if state.get('source'):
        personal = any(o['kind']=='selected_patient_chart' for o in observations)
        path.append('Opened the selected patient chart' if personal else 'Bound the question to the warehouse snapshot')
    selection = next((o['evidence'] for o in reversed(observations) if o['kind']=='capability_dispatch'),{})
    if selection.get('selected'):
        path.append(f"Tool selection: {selection['selected']} ({selection.get('outcome','unknown')})")
    packet = next((o['evidence'] for o in observations if o['kind'] == 'complete_chart'), None)
    if packet:
        path.append(f"Read all {packet['record_count']} received chart records in one bounded packet")
    sql = {o['evidence']['sql'] for o in observations if o['kind']=='read_only_query'}
    if sql:
        path.append(f'Executed {len(sql)} distinct read-only SQL statements')
    elif receipt.get('query') or (isinstance(receipt.get('recipe'),dict) and receipt['recipe'].get('sql')):
        path.append('Computed the result with read-only SQL')
    if receipt.get('operators'):
        path.append('Ran registered operations: '+', '.join(map(str,receipt['operators'])))
    readers = [s for s in steps if s.get('reader')=='system1']
    passages = {p['record_id'] for o in observations if o['kind']=='note_passages'
                for p in o['evidence'].get('passages',[]) if p.get('record_id')}
    if readers or passages:
        path.append(f'System One note review · {len(passages)} records with retained excerpts')
    for item in observations:
        if item['kind']=='cohort_review_coverage':
            review=item['evidence']
            checked=review['matrix']
            path.append(f"Calculated dispensing coverage and dose from linked sources across {checked['delivered']} patient–pillar rows")
            note_ids={rid for step in steps if step.get('stage')=='complete_note_screen' and step.get('outcome') in ('answered','partial') for rid in step.get('note_ids',[])}
            path.append(f"System One screened {len(note_ids)} original notes on this request. Completed or reused {review['notes']['reviewed']} of {review['notes']['eligible']} source reviews.")
            path.append(f"Checked {checked['delivered']} delivered keys against {checked['expected']} expected patient–pillar keys")
        if item['kind']=='system_one_count_review':
            audit=item['evidence']
            path.append('System One checked the cohort, fill coverage and nested visit counts' if audit.get('accepted')
                        else 'Sent the unresolved count checks and executed SQL to the conversational reviewer')
    models = list(dict.fromkeys(s['model'] for s in steps if s.get('model') and s.get('tier') in ('takeover','source binding','complete chart')))
    path.extend(o['evidence']['reason'] for o in observations if o['kind']=='routing_decision')
    if models:
        path.append('Planned or interpreted the evidence with '+', '.join(models))
    if result.get('clarification_checkpoint') or result.get('clarification'):
        path.append('Saved the evidence and requested clarification')
    for step in result.get('workflow') or []:
        title = step.get('title') or step.get('template') or step['kind']
        status = step.get('status') or 'requested'
        writer = {'frontier':'frontier writer', 'saved_report':'local renderer'}.get(step.get('generation'))
        path.append(title + (' · '+writer if writer else '')+' · '+status)
    return path
