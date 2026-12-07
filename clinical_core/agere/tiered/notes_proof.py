"""The note-reading test: Agere against a language model doing everything, on questions that can only be answered by reading
documents (eval/tiered/notes_v1.json, written by an independent evaluator that did not see the product).

Each question names a set of documents (its scope_sql over the raw tables), a statement that is true of a document exactly
when the question wants it counted, and what to report (count of documents, count of patients, or which patients).

The answer key (key): every document in scope is read against the statement twice, independently, by careful readers with
different instructions (the top-tier model, one document at a time, a quote required). Where they disagree a third careful
read adjudicates. Agreement before adjudication is reported, and 30 labels are set aside for a clinician's spot-check. The
key is frozen in git before any arm runs.

Arms, cheapest first, each run `runs` times so run-to-run consistency is measured:
  app        THE AGERE ARM for comparisons: the whole stack as the app runs it (app.try_answer), frontier takeover included.
  readers    Agere's readers on the scope's documents (System One, then the small model, the frontier reader where they are
             unsure; code counts). Isolates reading.
  stack      Agere's whole stack from the question alone: the router (SQL selects the documents, the readers read, code counts).
  llm_alone  the top-tier model handed the text of every document in scope (a reading diagnostic: it never has to find them).
  emr_assistant  THE COMPARISON (the sales question): a general LLM connected straight to the same records, given only the
             question, with a read-only SQL tool and a document reader, as a hospital would connect one. It pays for every
             token it reads. Agere's 'stack' arm also starts from the question alone.
Every answer is written to a journal as it is produced; a run stopped at a provider limit resumes where it stopped.

Mixed-scale sets (scale_v1 on): each question has a group. small, medium: every document in scope is keyed as above.
population: thousands of documents, so the key reads a stratified sample (by source and document type, seeded) twice with
adjudication, and the reference is the stratified estimate with its 95% interval; an answer is right inside the interval.
structured: no documents; the evaluator's reference SQL under the customer's certified definitions (SET_customer_definitions
.json, given to both arms: Agere loads it as its onboarding file, the connected LLM gets its text) gives one number.

    python -m clinical_core.agere.tiered.notes_proof key [workers]
    python -m clinical_core.agere.tiered.notes_proof estimate
    python -m clinical_core.agere.tiered.notes_proof run ARM[,ARM] [runs] [workers]
    python -m clinical_core.agere.tiered.notes_proof report
"""
import hashlib
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import models, store

SET = Path(os.environ.get('AGERE_NOTES_SET', 'eval/tiered/notes_v1.json'))
KEY = SET.with_name(SET.stem + '_key.json')
SPOT = SET.with_name(SET.stem + '_spotcheck.json')
OUT = Path('artifacts/agere-tiered-core/notes')
KEY_MODEL = os.environ.get('AGERE_NOTES_KEY_MODEL', 'claude-opus-5-5')
ALONE_MODEL = os.environ.get('AGERE_NOTES_ALONE_MODEL', 'claude-opus-5-5')
PENALTY = 10
SPOT_N = 30
KEY_BATCH = 40          # documents one key read judges in one call
KEY_SAMPLE = int(os.environ.get('AGERE_NOTES_KEY_SAMPLE', '200'))   # population-scale questions: documents in the key's stratified sample
DEFINITIONS = SET.with_name(SET.stem + '_customer_definitions.json')

READER_A = '''You are a careful clinical documentation reviewer building an answer key. For EACH document below, decide on
its own whether that document states one thing. Read each whole document before deciding it, and never let one document
decide another. A finding that is negated, ruled out, only planned or considered, only historical when the statement is
about the present, carried forward from an earlier document only as quoted context, or about someone other than the
patient does not count unless the statement says it does. Judge meaning, not spelling: scanned text can contain
character-recognition errors. Return exactly one JSON object and nothing else, with one entry for every document:
{"documents": [{"record_id": "<id>", "answer": "yes" or "no", "quote": "<the exact words that decide it, or empty>",
 "reason": "<one sentence>"}]}'''

READER_B = '''You are the second, independent reviewer for an answer key. For EACH document below, separately, decide whether it
makes a statement true. For each one, first find every passage that bears on the statement, for or against (negations,
plans, history, quoted earlier documents, family members, values either side of a threshold); then decide strictly by
what that document says about this patient now. Do not assume anything a document does not say, and judge every
document on its own. Return exactly one JSON object and nothing else, with one entry for every document:
{"documents": [{"record_id": "<id>", "passages": ["<exact words>"], "answer": "yes" or "no", "reason": "<one sentence>"}]}'''

ADJUDICATOR = '''Two careful reviewers disagreed on whether a document states something. Read the document yourself, weigh both
reviews, and decide. A negated, ruled-out, merely planned, historical-only, quoted-from-an-earlier-document or
family-member mention does not count unless the statement says it does. Return exactly one JSON object and nothing else:
{"answer": "yes" or "no", "reason": "<one or two sentences>"}'''

ALONE_SYSTEM = '''You answer a hospital analytics question by reading the documents you are given; they are every document
the question is about. Read each one and decide it against the question yourself. A negated, ruled-out, merely planned,
historical-only or family-member mention does not count unless the question says it does.
Return exactly one JSON object and nothing else:
{"record_ids": ["<every document that the question wants counted>"], "patient_ids": ["<the patients of those documents>"],
 "count": <the number the question asks for>, "answer": "<one sentence>"}'''


# ---- the set and its documents --------------------------------------------------------------------------------------

def load():
    return json.loads(SET.read_text())


_DOCS = {}


def documents(q, db=None):
    """-> [{'record_id','patient_id','source','document_type','event_date','organization_id','text'}] for one question's scope."""
    if q['id'] in _DOCS: return _DOCS[q['id']]
    own = db is None
    db = db or store.connect()
    try:
        rows = db.execute(q['scope_sql']).fetchall()
        ids = list(dict.fromkeys(str(r[0]) for r in rows))
        patient = {str(r[0]): str(r[1]) for r in rows}
        texts = store.texts(ids, db)
        marks = ','.join('?' * len(ids))
        meta = {r[0]: r[1:] for r in db.execute(f'SELECT record_id, source, document_type, event_date, organization_id FROM document WHERE record_id IN ({marks})', ids)}
    finally:
        if own: db.close()
    out = []
    for i in ids:
        if i not in texts or not texts[i]['text'].strip(): continue
        src, kind, day, org = meta.get(i, (texts[i]['source'], None, texts[i]['event_date'], None))
        out.append({'record_id': i, 'patient_id': patient[i], 'source': src, 'document_type': kind, 'event_date': day, 'organization_id': org, 'text': texts[i]['text']})
    _DOCS[q['id']] = out
    return out


def keyed_scope(q, db=None):
    """The documents the key reads: every one in scope, or for a population-scale question a stratified random sample of
    KEY_SAMPLE (by source and document type, proportional allocation, seeded by the question id)."""
    docs = documents(q, db)
    if q.get('group') != 'population' or len(docs) <= KEY_SAMPLE: return docs
    strata = defaultdict(list)
    for d in docs: strata[(d['source'], d['document_type'])].append(d)
    want = {k: KEY_SAMPLE * len(v) / len(docs) for k, v in strata.items()}
    take = {k: max(1, int(w)) for k, w in want.items()}
    for k in sorted(want, key=lambda k: want[k] - int(want[k]), reverse=True):
        if sum(take.values()) >= KEY_SAMPLE: break
        take[k] += 1
    rng = random.Random(f"{q['id']}-20261117")
    return [d for k in sorted(strata) for d in rng.sample(strata[k], min(take[k], len(strata[k])))]


def estimate_population(q, labels, docs):
    """Stratified estimate of the number of documents stating it, with a 95% interval (normal, finite-population corrected;
    each stratum's variance from (yes+1)/(n+2) so an all-no stratum still carries uncertainty). -> (estimate, [low, high])."""
    sizes = Counter((d['source'], d['document_type']) for d in docs)
    by = defaultdict(list)
    for d in keyed_scope(q):
        if d['record_id'] in labels: by[(d['source'], d['document_type'])].append(labels[d['record_id']][1] == 'yes')
    total, var = 0.0, 0.0
    for k, n_h in sizes.items():
        got = by.get(k) or []
        if not got: continue
        p = sum(got) / len(got); pt = (sum(got) + 1) / (len(got) + 2)
        total += n_h * p
        var += n_h ** 2 * pt * (1 - pt) / len(got) * max(0.0, 1 - len(got) / n_h)
    half = 1.96 * var ** 0.5
    return round(total), [max(0, int(total - half)), int(total + half + 0.9999)]


def reference(aggregate, labels):
    """labels: {record_id: (patient_id, 'yes'|'no')} -> the figure the question asks for."""
    yes = [(rid, p) for rid, (p, label) in labels.items() if label == 'yes']
    if aggregate == 'count_documents': return len(yes)
    if aggregate == 'count_patients': return len({p for _, p in yes})
    return sorted({p for _, p in yes})


# ---- journals ---------------------------------------------------------------------------------------------------------

_lock = threading.Lock()


def _journal(name):
    path = OUT / name
    OUT.mkdir(parents=True, exist_ok=True)
    done = [json.loads(l) for l in path.read_text().splitlines() if l.strip()] if path.exists() else []
    return path, done


def _append(path, row):
    with _lock:
        with open(path, 'a') as f: f.write(json.dumps(row, default=str) + '\n')


def _call(model, system, user):
    text, step = models._claude(model, system, user, timeout=300)
    return models._json(text), step


def _doc_block(d, limit=None):
    text = d['text'] if limit is None else d['text'][:limit]
    return (f"Document {d['record_id']} | patient {d['patient_id']} | {d['source']} | {d['document_type']} | {d['event_date']} | "
            f"facility {d['organization_id']}\n{text}")


# ---- the answer key ---------------------------------------------------------------------------------------------------

def key(workers=6):
    """Two independent careful reads of every document in scope, adjudication of disagreements, the key and the spot-check."""
    data = load()
    path, done = _journal('key-reads.jsonl' if data['version'] in ('notes_v1', 'notes_v2') else f"key-reads-{data['version']}.jsonl")
    have = {(r['qid'], r['record_id'], r['reader']): r for r in done}
    db = store.connect()
    pairs = [(q, d) for q in data['questions'] if q.get('scope_sql') for d in keyed_scope(q, db)]
    db.close()
    stopped = []

    def read(job):
        """Reader A or B reads one question's documents in one call (each judged on its own); B sees them in reverse order.
        The adjudicator reads one document. A document a batch leaves out is read again on its own."""
        q, docs, reader = job
        if stopped: return
        system = {'A': READER_A, 'B': READER_B, 'adj': ADJUDICATOR}[reader]
        if reader == 'adj':
            d = docs[0]
            a, b = have[(q['id'], d['record_id'], 'A')], have[(q['id'], d['record_id'], 'B')]
            user = (f"Statement: {q['statement']}\n\n{_doc_block(d)}\n\nReviewer 1 said {a['answer']}: {a.get('reason')} Quote: \"{a.get('quote') or ''}\"\n"
                    f"Reviewer 2 said {b['answer']}: {b.get('reason')} Passages: {json.dumps(b.get('passages') or [])[:1500]}")
        else:
            order = docs if reader == 'A' else list(reversed(docs))
            user = f"Statement: {q['statement']}\n\n{len(order)} documents:\n\n" + '\n\n---\n\n'.join(_doc_block(d) for d in order)
        for attempt in range(2):
            try:
                got, step = _call(KEY_MODEL, system, user)
                entries = [got] if reader == 'adj' else got.get('documents')
                if not isinstance(entries, list): raise ValueError('no documents list')
                break
            except models.ProviderLimit as exc:
                stopped.append(str(exc)); return
            except Exception as exc:
                if attempt: print(f'key read failed {q["id"]} {reader}: {exc}', file=sys.stderr, flush=True); return
        ids = {d['record_id'] for d in docs}
        good = []
        for e in entries:
            rid = docs[0]['record_id'] if reader == 'adj' else str(e.get('record_id'))
            answer = str(e.get('answer') or '').strip().lower()
            if rid in ids and answer in ('yes', 'no') and (q['id'], rid, reader) not in have: good.append((rid, answer, e))
        for rid, answer, e in good:
            row = {'qid': q['id'], 'record_id': rid, 'reader': reader, 'answer': answer, 'quote': e.get('quote'), 'passages': e.get('passages'),
                   'reason': e.get('reason'), 'model': KEY_MODEL, 'usd': step['usd'] / len(good), 'tokens': step['tokens'] // len(good), 'batch': len(docs)}
            have[(q['id'], rid, reader)] = row
            _append(path, row)

    for readers in (('A', 'B'), ('A', 'B'), ('adj',)):   # the second pass reads one by one whatever a batch left out
        jobs = []
        for q in data['questions']:
            docs = [d for qq, d in pairs if qq['id'] == q['id']]
            for reader in readers:
                left = [d for d in docs if (q['id'], d['record_id'], reader) not in have]
                if reader == 'adj':
                    for d in docs:
                        a, b = have.get((q['id'], d['record_id'], 'A')), have.get((q['id'], d['record_id'], 'B'))
                        if a and b and a['answer'] != b['answer'] and (q['id'], d['record_id'], 'adj') not in have: jobs.append((q, [d], 'adj'))
                elif left and len(left) == len(docs):
                    jobs += [(q, left[i:i + KEY_BATCH], reader) for i in range(0, len(left), KEY_BATCH)]
                else:
                    jobs += [(q, [d], reader) for d in left]
        print(f'key: {len(jobs)} reads to make ({"+".join(readers)})', flush=True)
        with ThreadPoolExecutor(int(workers)) as pool: list(pool.map(read, jobs))
        if stopped: return f'STOPPED AT A PROVIDER LIMIT: {stopped[0]}. The reads made so far are saved in {path}; run key again to finish.'
    return _write_key(data, pairs, have)


def _kappa(a, b):
    n = len(a)
    if not n: return None
    po = sum(x == y for x, y in zip(a, b)) / n
    pa, pb = sum(x == 'yes' for x in a) / n, sum(x == 'yes' for x in b) / n
    pe = pa * pb + (1 - pa) * (1 - pb)
    return round((po - pe) / (1 - pe), 3) if pe < 1 else 1.0


def _write_key(data, pairs, have):
    questions, missing = {}, []
    a_all, b_all, by_source = [], [], defaultdict(lambda: [0, 0])
    usd = sum(r['usd'] for r in have.values())
    for q, d in pairs:
        a, b, adj = (have.get((q['id'], d['record_id'], r)) for r in ('A', 'B', 'adj'))
        if not a or not b or (a['answer'] != b['answer'] and not adj):
            missing.append((q['id'], d['record_id'])); continue
        a_all.append(a['answer']); b_all.append(b['answer'])
        by_source[d['source']][0] += 1; by_source[d['source']][1] += a['answer'] == b['answer']
        label = a['answer'] if a['answer'] == b['answer'] else adj['answer']
        entry = questions.setdefault(q['id'], {'aggregate': q['aggregate'], 'documents': {}})
        entry['documents'][d['record_id']] = {'patient_id': d['patient_id'], 'source': d['source'], 'document_type': d['document_type'], 'label': label,
                                              'reader_a': a['answer'], 'reader_b': b['answer'], 'adjudicated': a['answer'] != b['answer'],
                                              'reason': (adj or a)['reason']}
    if missing: return f'{len(missing)} documents still lack two reads or an adjudication; run key again. First: {missing[:5]}'
    for qid, entry in questions.items():
        q = next(x for x in data['questions'] if x['id'] == qid)
        labels = {rid: (x['patient_id'], x['label']) for rid, x in entry['documents'].items()}
        if q.get('group') == 'population' and len(documents(q)) > len(labels):
            entry['reference'], entry['interval'] = estimate_population(q, labels, documents(q))
            entry.update({'sampled': len(labels), 'in_scope': len(documents(q)), 'method': 'stratified sample estimate; right inside the 95% interval'})
        else:
            entry['reference'] = reference(entry['aggregate'], labels)
    db = store.connect()
    try:   # structured questions: the evaluator's reference SQL under the customer's definitions, run on the raw tables
        for q in data['questions']:
            if q.get('reference_sql'):
                row = db.execute(q['reference_sql']).fetchone()
                questions[q['id']] = {'aggregate': 'number', 'documents': {}, 'reference': row[0] if row else None, 'method': 'reference SQL'}
    finally:
        db.close()
    agree = sum(x == y for x, y in zip(a_all, b_all))
    key = {'version': data['version'] + '_key', 'made': time.strftime('%Y-%m-%d'),
           'method': (f'Every document in scope read twice, independently, by careful readers with different instructions ({KEY_MODEL}; each reader '
                      "reads one question's documents in one call and judges each on its own with a quote, the second in reverse order); "
                      'disagreements adjudicated by a third careful read of that one document. The product was not used.'),
           'agreement': {'documents': len(a_all), 'agree_before_adjudication': agree, 'share': round(agree / len(a_all), 4), 'kappa': _kappa(a_all, b_all),
                         'adjudicated': len(a_all) - agree, 'yes_share': round(sum(1 for q in questions.values() for x in q['documents'].values() if x['label'] == 'yes') / len(a_all), 4),
                         'by_source': {s: {'documents': n, 'agree': k, 'share': round(k / n, 4)} for s, (n, k) in sorted(by_source.items())}},
           'cost_usd': round(usd, 2), 'questions': questions}
    KEY.write_text(json.dumps(key, indent=1) + '\n')
    _spot(data, pairs, questions)
    return json.dumps({k: v for k, v in key.items() if k != 'questions'}, indent=1)


def _spot(data, pairs, questions):
    """30 labels for a clinician, stratified: adjudicated ones, yes and no, across sources; seeded, so it is reproducible."""
    rng = random.Random(20261117)
    docs = {(q['id'], d['record_id']): (q, d) for q, d in pairs}
    pool = [(qid, rid, x) for qid, e in questions.items() for rid, x in e['documents'].items() if (qid, rid) in docs]
    rng.shuffle(pool)
    picked, seen = [], set()
    def take(cond, n):
        for item in pool:
            if len([p for p in picked if p[3] == cond.__name__]) >= n: return
            if (item[0], item[1]) in seen or not cond(item[2]): continue
            seen.add((item[0], item[1])); picked.append((*item, cond.__name__))
    def adjudicated(x): return x['adjudicated']
    def stated_yes(x): return x['label'] == 'yes' and not x['adjudicated']
    def stated_no(x): return x['label'] == 'no' and not x['adjudicated']
    take(adjudicated, 10); take(stated_yes, (SPOT_N - len(picked)) // 2); take(stated_no, SPOT_N - len(picked))
    items = []
    for i, (qid, rid, x, why) in enumerate(picked, 1):
        q, d = docs[(qid, rid)]
        items.append({'n': i, 'question_id': qid, 'record_id': rid, 'statement': q['statement'], 'document_type': d['document_type'], 'source': d['source'],
                      'event_date': d['event_date'], 'text': d['text'], 'key_label': x['label'], 'key_reason': x['reason'], 'stratum': why,
                      'clinician_verdict': None, 'clinician_note': None})
    SPOT.write_text(json.dumps({'version': data['version'] + '_spotcheck', 'for': 'Mike (clinician): mark each clinician_verdict "agree" or "disagree"',
                                'labels': items}, indent=1) + '\n')


# ---- the arms ---------------------------------------------------------------------------------------------------------

def _setup():
    from .. import model_policy
    os.environ.pop('ANTHROPIC_API_KEY', None)
    from clinical_core.agere.providers import load_keys
    load_keys(); os.environ.pop('ANTHROPIC_API_KEY', None)
    os.environ.update({k: v for k, v in model_policy.ECONOMICAL_RUNTIME.items() if isinstance(v, str)})
    os.environ['AGERE_TIERED_AUTO_LEARN'] = 'off'
    os.environ['AGERE_TIERED_SHADOW_RATE'] = '0'          # no background LLM-alone answers inside a test: the comparison is the test
    os.environ['AGERE_TIERED_ANALYST_PROMOTE'] = 'off'    # each held-out question is answered on its own, never from an earlier one's plan
    if DEFINITIONS.exists():   # the set's certified definitions are this customer's onboarding file
        folder = OUT / 'scratch' / f'customer-{SET.stem}'
        folder.mkdir(parents=True, exist_ok=True)
        shutil.copy(DEFINITIONS, folder / DEFINITIONS.name)
        compiled = DEFINITIONS.with_name(DEFINITIONS.stem + '.compiled.json')   # onboarding: the definitions compiled once into checked views
        if compiled.exists() and os.environ.get('AGERE_TIERED_CERTIFIED_VIEWS', 'on') == 'on': shutil.copy(compiled, folder / compiled.name)
        elif (folder / compiled.name).exists(): (folder / compiled.name).unlink()
        os.environ['AGERE_TIERED_CUSTOMER_DIR'] = str(folder)
    scratch = OUT / 'scratch'
    os.environ.setdefault('AGERE_TIERED_BOTTLES', str(scratch / 'bottles.sqlite3'))   # the copy: the set never teaches the stack
    os.environ.setdefault('AGERE_TIERED_LEDGER', str(scratch / 'ledger.sqlite3'))


def _readers_arm(q, scratch, run):
    from . import read
    db = store.connect()
    try:
        docs, clock = documents(q, db), store.as_of(db)
    finally:
        db.close()
    ledger = str(scratch / f's1-run{run}.sqlite3')
    with ThreadPoolExecutor(read.WORKERS) as pool:
        got = list(pool.map(lambda d: read.judge(q['statement'], d, s1_ledger=ledger, as_of=clock), docs))
    labels = {e['record_id']: (d['patient_id'], e['label']) for d, e in zip(docs, got)}
    tries = [a for e in got for a in e['attempts']]
    return {'value': reference(q['aggregate'], labels), 'status': 'answered', 'labels': {r: l for r, (_, l) in labels.items()},
            'undecided': sum(1 for e in got if e['label'] is None), 'by': dict(Counter(e['by'] for e in got)),
            'usd': sum(a.get('usd', 0.0) for a in tries), 'tokens': sum(a.get('tokens', 0) for a in tries)}


def _value_from_rows(aggregate, columns, rows):
    """The figure an answer table gives for this kind of question, or None. Column-aware, the same for every question."""
    columns = [str(c).lower() for c in columns or []]
    rows = rows or []
    if aggregate == 'number':   # one number: the only number in a one-row answer, else its last number (the measure follows its parts)
        nums = [v for v in (rows[0] if len(rows or []) == 1 else []) if isinstance(v, (int, float)) and not isinstance(v, bool)]
        return nums[-1] if nums else None
    if not rows: return [] if aggregate == 'list_patients' else 0   # an answer of no rows says "none": scored, not a decline
    def distinct(col): return sorted({str(r[columns.index(col)]) for r in rows if r[columns.index(col)] is not None})
    single = len(rows) == 1 and [v for v in rows[0] if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if aggregate == 'list_patients':
        if 'patient_id' in columns: return distinct('patient_id')
        return None
    if aggregate == 'count_documents':
        if 'documents_stating' in columns and len(rows) == 1: return rows[0][columns.index('documents_stating')]
        if 'record_id' in columns: return len(distinct('record_id'))
        return single[0] if single and len(single) == 1 else None
    if 'patients_stating' in columns and len(rows) == 1: return rows[0][columns.index('patients_stating')]
    if 'patient_id' in columns: return len(distinct('patient_id'))
    if 'documents_stating' in columns and len(rows) == 1: return rows[0][columns.index('documents_stating')]
    return single[0] if single and len(single) == 1 else None


def _stack_arm(q, scratch, run):
    from . import bottles as bottle_store, router
    o = router.answer(q['question'], tiers=router.ALL_TIERS, bottles=bottle_store.Bottles(scratch / 'bottles.sqlite3'), s1_ledger=str(scratch / f's1-run{run}.sqlite3'))
    value = _value_from_rows(q['aggregate'], o.get('columns'), o.get('rows')) if o.get('status') == 'answered' else None
    return {'value': value, 'status': o.get('status'), 'tier': o.get('final_tier'), 'usd': sum(s.get('usd', 0.0) for s in o['steps']),
            'tokens': sum(s.get('tokens', 0) for s in o['steps']), 'columns': o.get('columns'), 'rows': (o.get('rows') or [])[:40],
            'sql': ((o.get('recipe') or {}).get('sql') or '')[:2000], 'statement': ((o.get('recipe') or {}).get('read') or {}).get('statement')}


def _alone_user(q, docs):
    return f"Question: {q['question']}\n\n{len(docs)} documents:\n\n" + '\n\n---\n\n'.join(_doc_block(d) for d in docs)


def _alone_arm(q, scratch, run):
    docs = documents(q)
    got, step = _call(ALONE_MODEL, ALONE_SYSTEM, _alone_user(q, docs))
    ids = {d['record_id'] for d in docs}
    chosen = [str(r) for r in got.get('record_ids') or [] if str(r) in ids]
    patients = sorted({str(p) for p in got.get('patient_ids') or []})
    count = got.get('count')
    if q['aggregate'] == 'list_patients': value = patients
    elif isinstance(count, (int, float)) and not isinstance(count, bool): value = int(count)
    else: value = len(chosen) if q['aggregate'] == 'count_documents' else len(patients)
    return {'value': value, 'status': 'answered', 'labels': {r: ('yes' if r in chosen else 'no') for r in ids}, 'usd': step['usd'], 'tokens': step['tokens'],
            'answer': str(got.get('answer') or '')[:400]}


EMR_STEPS = int(os.environ.get('AGERE_NOTES_EMR_STEPS', '12'))
EMR_READ = 40   # documents one read may return
EMR_SYSTEM = '''You are an AI assistant connected directly to a health system's records (a read-only SQLite database with its
clinical notes, scanned documents and exchange documents). A colleague asks a question; you answer it yourself from the
records. Find the documents the question is about, read them, and decide each one yourself. A negated, ruled-out,
merely planned, historical-only or family-member mention does not count unless the question says it does.

Each reply is ONE JSON object and nothing else, one of:
  {"action": "query", "sql": "<one SELECT>", "why": "<what you are checking>"}
      run a read-only query; you see its columns and up to 30 rows. The table "document" lists every document
      (record_id, patient_id, source, document_type, event_date, organization_id, text_chars).
  {"action": "read", "record_ids": ["<id>", ...]}
      the full text of up to 40 documents.
  {"action": "answer", "record_ids": ["<every document the question wants counted>"], "patient_ids": ["<their patients>"],
   "count": <the one number the question asks for: for a rate or share the fraction itself, never its numerator>, "answer": "<one sentence>"}
  {"action": "cannot_answer", "reason": "<why>"}
You have at most %(steps)d replies in all, so leave yourself one for the answer. SQLite dialect only.'''


def _definitions_text():
    """The customer's certified definitions, as a hospital connecting an assistant would give it them."""
    if os.environ.get('AGERE_NOTES_SHARED_VIEW') == 'on':
        from .assistant import document
        return '\n\n' + document()
    if not DEFINITIONS.exists(): return ''
    data = json.loads(DEFINITIONS.read_text())
    return ("\n\nThis health system's certified definitions (use them; its finance and quality teams report on them):\n"
            + '\n'.join(f"- {d.get('name') or d['id']}: {d['text']}" for d in data.get('definitions') or []))


GRADED_ASK = ('\n(This question may call for several figures, a name, an explanation, or a statement that the records cannot answer it. '
              'Put the complete answer in "answer", in as many sentences as it needs, with every figure and what it rests on; "count" may be null.)')
GRADER = '''You grade one answer to a question about a healthcare data warehouse, as a careful reviewer would. You are given the
question, the expected answer written and verified by the people who built the test, the other readings they accept (often
only if the answer states something), the traps (what a wrong answer most likely looks like), key points where the question
asks for an explanation, and the key figures. You do not know who or what wrote the answer.

  pass     the answer is right: the expected answer or an accepted reading (with whatever that reading requires it to
           state), figures within 0.5% or sensibly rounded, and nothing it claims about the data is false.
  partial  the main answer is right or defensible but it rests on or adds a false claim about the data, falls partly into
           a trap, leaves out a part the question asked for, or gives an accepted reading without the required statement.
  fail     the main answer is wrong, a trap, or missing; or it answers a question the data cannot answer as if it could.
An answer that says the data cannot answer is right only where the expected answer says so. Extra correct detail is fine.
Judge only against what is given here. Reply with ONE JSON object: {"grade": "pass" | "partial" | "fail", "reason": "<one or two sentences>"}'''


def _answer_text(answer, columns, rows):
    """An app answer as a reader sees it: the headline, the table, and what it says is missing or limited."""
    parts = [str(answer.get('headline') or '')]
    if rows: parts.append('Table (' + ', '.join(map(str, columns)) + '):\n' + '\n'.join(', '.join(str(v) for v in r) for r in rows[:40]))
    if answer.get('missing'): parts.append('Missing: ' + '; '.join(map(str, answer['missing'])))
    if answer.get('limitations'): parts.append('Notes: ' + ' '.join(map(str, answer['limitations'])))
    return '\n'.join(p for p in parts if p.strip())[:8000]


def _emr_arm(q, scratch, run):
    """A general LLM connected straight to the records: question only, a SQL tool and a document reader, and nothing of Agere."""
    from . import assistant
    db = store.connect()
    steps, transcript, usd, tokens = [], [], 0.0, 0
    graded = q['aggregate'] == 'graded'
    try:
        context = store.data_view_text(db) + _definitions_text()   # the same view Agere's own LLM paths get
        for i in range(EMR_STEPS):
            user = (f'{context}\n\nQuestion: {q["question"]}{GRADED_ASK if graded else ""}\n\n' + '\n\n'.join(transcript) +
                    f'\n\nReply {i + 1} of {EMR_STEPS}' + (' (your last: answer or cannot_answer).' if i == EMR_STEPS - 1 else '.'))
            text, meta = models._claude(ALONE_MODEL, EMR_SYSTEM % {'steps': EMR_STEPS}, user, timeout=300)
            usd += meta['usd']; tokens += meta['tokens']; steps.append(meta)
            try:
                move = models._json(text)
            except Exception:
                transcript.append(f'Your reply {i + 1} was not one JSON object.'); continue
            act = move.get('action')
            if act == 'cannot_answer':
                return {'value': ('The records cannot answer this: ' + str(move.get('reason'))[:6000]) if graded else None,   # graded: "cannot answer" may be the right answer
                        'status': 'unanswered', 'usd': usd, 'tokens': tokens, 'steps': len(steps), 'reason': str(move.get('reason'))[:300]}
            if act == 'query':
                try:
                    out = assistant._shown(*assistant._run(db, move.get('sql')))
                except Exception as exc:
                    out = f'error: {exc}'
                transcript.append(f'Your reply {i + 1}: {json.dumps(move)[:3000]}\nResult: {out[:12000]}'); continue
            if act == 'read':
                ids = [str(r) for r in (move.get('record_ids') or [])][:EMR_READ]
                texts = store.texts(ids, db)
                shown = '\n\n---\n\n'.join(f'Document {r} ({texts[r]["source"]}, {texts[r]["event_date"]})\n{texts[r]["text"]}' for r in ids if r in texts)
                transcript.append(f'Your reply {i + 1}: read {len(ids)} documents\n{shown or "no such documents"}'); continue
            if act == 'answer':
                count, patients = move.get('count'), sorted({str(p) for p in move.get('patient_ids') or []})
                chosen = [str(r) for r in move.get('record_ids') or []]
                if graded: value = str(move.get('answer') or '')[:8000]
                elif q['aggregate'] == 'list_patients': value = patients
                elif q['aggregate'] == 'number': value = count if isinstance(count, (int, float)) and not isinstance(count, bool) else None
                elif isinstance(count, (int, float)) and not isinstance(count, bool): value = int(count)
                else: value = len(set(chosen)) if q['aggregate'] == 'count_documents' else len(patients)
                return {'value': value, 'status': 'answered', 'usd': usd, 'tokens': tokens, 'steps': len(steps),
                        'selected_documents': chosen, 'answer': str(move.get('answer') or '')[:400]}
            transcript.append(f'Your reply {i + 1} had no known action.')
        return {'value': None, 'status': 'partial', 'usd': usd, 'tokens': tokens, 'steps': len(steps)}
    finally:
        db.close()


_STACK = []


def _app_arm(q, scratch, run):
    """THE WHOLE STACK, as the app runs it (app.try_answer): methods, split, every router tier and the frontier takeover when
    no tier answers. No person is present, so it never stops to ask; it answers or the takeover answers."""
    from . import app
    from ..clinical import clarification
    with _lock:
        if not _STACK:
            from ..local_release import validate_config
            from ..clinical.stack_runtime import Stack
            config = os.environ.get('AGERE_TIERED_STACK_CONFIG') or 'artifacts/agere-full-stack-rerun-2026-10-30/focused/evidence-work-network/active-config.json'
            _STACK.append(Stack(Path(validate_config(config)['build']) / 'stack', allow_live=False))
    with clarification.interaction('autonomous'):
        result = app.try_answer(_STACK[0], q['question'])
    if result is None:
        return {'value': None, 'status': 'no_tiered_answer', 'usd': 0.0, 'tokens': 0, 'tier': None}
    answer, receipt = result.get('answer') or {}, result.get('planner_receipt') or {}
    table = answer.get('table') or []
    columns = list(table[0]) if table else []
    rows = [[r.get(c) for c in columns] for r in table]
    status = 'answered' if answer.get('status') in ('answered', 'partial') else str(answer.get('status'))
    value = _value_from_rows(q['aggregate'], columns, rows) if status == 'answered' else None
    if q['aggregate'] == 'graded': value = _answer_text(answer, columns, rows) or None   # the whole answer, or what it says it cannot answer
    steps = receipt.get('steps') or []
    by_tier = defaultdict(float)
    for st in steps:
        if isinstance(st, dict): by_tier[str(st.get('tier'))] += st.get('usd') or 0.0
    from . import shadow
    checks = [st for st in steps if isinstance(st, dict) and st.get('reader') == 'verification']
    return {'usd_by_tier': {k: round(v, 5) for k, v in by_tier.items()}, 'analyst': receipt.get('analyst'),
            'reader': shadow.reader(result), 'verification': {k: v for k, v in checks[-1].items() if k not in ('tier', 'reader', 'outcome', 'usd', 'tokens')} if checks else None,
            'value': value, 'status': status, 'tier': receipt.get('final_tier'), 'usd': (result.get('planning_economics') or {}).get('known_api_estimate_usd') or 0.0,
            'tokens': sum(st.get('tokens', 0) for st in steps if isinstance(st, dict)), 'columns': columns, 'rows': rows[:40], 'headline': str(answer.get('headline') or '')[:300]}


TAG = ('-' + os.environ['AGERE_NOTES_TAG']) if os.environ.get('AGERE_NOTES_TAG') else ''   # a later version of an arm (a re-score) keeps its own journal
ARMS = {'readers': _readers_arm, 'stack': _stack_arm, 'app': _app_arm, 'llm_alone': _alone_arm, 'emr_assistant': _emr_arm}


def estimate():
    """The expected cost of the llm_alone arm per run, from the documents' length (about 3.6 characters a token)."""
    from . import ledger
    data = load()
    db = store.connect()
    tin = sum((len(ALONE_SYSTEM) + len(_alone_user(q, documents(q, db)))) / 3.6 for q in data['questions'])
    db.close()
    tout = 250 * len(data['questions'])
    usd = ledger.claude_usd(ALONE_MODEL, {'input_tokens': tin, 'output_tokens': tout})
    return {'questions': len(data['questions']), 'input_tokens': int(tin), 'usd_per_run': round(usd, 2), 'usd_per_question': round(usd / len(data['questions']), 4)}


def _lock_shared_view(version, frozen_inputs):
    """Refuse to resume a paired trial if either arm sees a different warehouse or definitions."""
    from contextlib import closing

    with closing(store.connect()) as db:
        prompt_context = store.data_view_text(db) + _definitions_text()
    warehouse = store.path().resolve()
    stat = warehouse.stat()
    identity = {'warehouse': str(warehouse), 'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns,
                'frozen_inputs': frozen_inputs,
                'shared_view_sha256': hashlib.sha256(prompt_context.encode()).hexdigest(),
                'baseline_model': ALONE_MODEL, 'baseline_turns': EMR_STEPS}
    OUT.mkdir(parents=True, exist_ok=True)
    manifest = OUT / f'shared-view-{version}{TAG}.json'
    if not manifest.exists() and any((OUT / f'journal-{version}-{arm}{TAG}.jsonl').exists() for arm in ('app', 'emr_assistant')):
        raise SystemExit('This tag has answers from a different protocol. Use a new trial tag.')
    try:
        with manifest.open('x') as f:
            json.dump(identity, f, indent=2)
    except FileExistsError:
        if json.loads(manifest.read_text()) != identity:
            raise SystemExit('Warehouse, question set or shared data view changed. Use a new trial tag.')


def run(arms, runs=2, workers=4):
    shared = os.environ.get('AGERE_NOTES_SHARED_VIEW') == 'on'
    if shared and (not TAG or arms not in (['app'], ['emr_assistant'])):
        raise SystemExit('A shared-view trial requires a new tag and one arm per process: app, then emr_assistant.')
    if shared:
        paths = [str(SET), str(KEY)]
        tracked = subprocess.run(['git', 'ls-files', '--stage', '--error-unmatch', '--', *paths], capture_output=True, text=True)
        unchanged = subprocess.run(['git', 'diff', '--quiet', 'HEAD', '--', *paths])
        if tracked.returncode or unchanged.returncode or not KEY.is_file():
            raise SystemExit('Commit the independent question set and key before running the trial.')
    data = load()
    if not shared and (OUT / f'shared-view-{data["version"]}{TAG}.json').exists():
        raise SystemExit('This tag requires AGERE_NOTES_SHARED_VIEW=on.')
    if 'emr_assistant' in arms and not shared:
        # The LLM alone is connected to the same records, not to Agere's onboarding work: the customer's definitions reach it as
        # the certified words (_definitions_text), never as the views Agere compiled from them. One arm per process for that.
        if len(set(arms)) > 1: raise SystemExit('run the emr_assistant arm in its own process')
        os.environ['AGERE_TIERED_CERTIFIED_VIEWS'] = 'off'
        os.environ['AGERE_TIERED_LAYER_AUDIT_USE'] = 'off'   # nor Agere's audit of its built-in tables
    _setup()
    if shared:
        _lock_shared_view(data['version'], tracked.stdout.splitlines())
        workers = 1   # finish or interrupt one question before dispatching another
    else:
        keyed = json.loads(KEY.read_text())['questions']
    scratch = OUT / 'scratch'
    scratch.mkdir(parents=True, exist_ok=True)
    from . import bottles as bottle_store
    # A fresh copy of the saved recipes for every run, learning off: the set never teaches the stack. Until 2026-11-18 the copy
    # was made once and kept 39 provisional recipes saved during earlier held-out runs (none answered a held-out question).
    source = Path(os.environ.get('AGERE_TIERED_BOTTLES_SOURCE', bottle_store.DEFAULT))
    if source.resolve() != (scratch / 'bottles.sqlite3').resolve(): shutil.copy(source, scratch / 'bottles.sqlite3')
    out = []
    for arm in arms:
        path, done = _journal(f'journal-{data["version"]}-{arm}{TAG}.jsonl')
        have = {(r['qid'], int(r['run'])) for r in done}
        first = int(os.environ.get('AGERE_NOTES_FIRST', '0')) or len(data['questions'])   # a cost probe on the first N questions; the rest resume later
        only = os.environ.get('AGERE_NOTES_RUN_ONLY')   # one run per process (the app arm: each run starts from a fresh copy of the saved recipes)
        pick = set(filter(None, os.environ.get('AGERE_NOTES_QIDS', '').split(',')))   # re-run named questions only
        jobs = [(q, r) for r in ([int(only)] if only else range(int(runs))) for q in data['questions'][:first]
                if (shared or q['id'] in keyed) and (q['id'], r) not in have and (not pick or q['id'] in pick)]
        if shared and arm == 'emr_assistant':
            _, app_done = _journal(f'journal-{data["version"]}-app{TAG}.jsonl')
            app_have = {(r['qid'], int(r['run'])) for r in app_done}
            if any((q['id'], r) not in app_have for q, r in jobs):
                raise SystemExit('Finish the app arm for these questions before running the frontier baseline.')
        print(f'{arm}: {len(have)} answers saved, {len(jobs)} to run', flush=True)
        stopped = []

        def one(job):
            q, r = job
            if stopped: return
            started = time.monotonic()
            try:
                got = ARMS[arm](q, scratch, r)
            except models.ProviderLimit as exc:
                stopped.append(str(exc)); return
            except Exception as exc:
                if models.is_limit(exc): stopped.append(str(exc)); return
                got = {'value': None, 'status': 'error', 'error': f'{type(exc).__name__}: {str(exc)[:300]}', 'usd': 0.0, 'tokens': 0}
            _append(path, {'qid': q['id'], 'arm': arm, 'run': r, 'seconds': round(time.monotonic() - started, 2), **got})

        with ThreadPoolExecutor(int(workers)) as pool: list(pool.map(one, jobs))
        if stopped:
            out.append(f'STOPPED AT A PROVIDER LIMIT in {arm}: {stopped[0]}. Answers so far are saved in {path}; run again to finish.')
            break
    result = ('Answers journaled. Score separately after both arms finish.' if shared else report())
    return '\n'.join(out + [result])


# ---- the report -------------------------------------------------------------------------------------------------------

def _kind(value, ref, entry=None):
    """right / wrong / declined. A population estimate is right inside the key's 95% interval; a structured number is right when
    equal (a fraction may be given as a percent; non-integers to 0.1% or 0.0005); otherwise counts and lists must be exact."""
    if value is None: return 'declined'
    entry = entry or {}
    if entry.get('aggregate') == 'graded':   # _with_grades put the grade in place of the text; an answer not graded yet scores nothing
        return ('right' if value.get('grade') == 'pass' else 'wrong') if isinstance(value, dict) else 'declined'
    if isinstance(ref, list): return 'right' if isinstance(value, list) and sorted(map(str, value)) == ref else 'wrong'
    if not isinstance(value, (int, float)) or isinstance(value, bool) or ref is None: return 'wrong'
    if entry.get('interval'): return 'right' if entry['interval'][0] <= value <= entry['interval'][1] else 'wrong'
    if entry.get('aggregate') == 'number':
        close = lambda a, b: abs(a - b) <= max(5e-4, 1e-3 * abs(b))
        if entry.get('accepted'): return 'right' if any(close(value, r) or (0 < abs(r) <= 1 and close(value / 100, r)) for r in entry['accepted']) else 'wrong'
        return 'right' if close(value, ref) or (isinstance(ref, float) and 0 < abs(ref) <= 1 and close(value / 100, ref)) else 'wrong'
    return 'right' if int(value) == ref and float(value).is_integer() else 'wrong'


def _grades():
    path = OUT / f'grades-{load()["version"]}.jsonl'
    return path, {(g['arm'], g['qid'], int(g['run'])): g for g in (json.loads(l) for l in (path.read_text().splitlines() if path.exists() else []) if l.strip())}


def _with_grades(rows, arm, keyed):
    """Journal rows with each graded answer's text replaced by its grade ({'grade': ...}); ungraded answers keep their text."""
    have = _grades()[1]
    out = []
    for r in rows:
        if (keyed['questions'].get(r['qid']) or {}).get('aggregate') == 'graded' and isinstance(r.get('value'), str):
            g = have.get((arm, r['qid'], int(r['run'])))
            if g: r = {**r, 'value': {'grade': g['grade']}}
        out.append(r)
    return out


def grade(workers=4):
    """Grade every graded answer not yet graded, each on its own, without telling the grader which arm wrote it."""
    _setup()
    data, keyed = load(), json.loads(KEY.read_text())
    questions = {q['id']: q for q in data['questions']}
    path, have = _grades()
    jobs = []
    for journal in sorted(OUT.glob(f'journal-{data["version"]}-*.jsonl')):
        arm = journal.name[len(f'journal-{data["version"]}-'):-6]
        for r in (json.loads(l) for l in journal.read_text().splitlines() if l.strip()):
            entry = keyed['questions'].get(r['qid']) or {}
            if entry.get('aggregate') == 'graded' and isinstance(r.get('value'), str) and (arm, r['qid'], int(r['run'])) not in have:
                jobs.append((arm, r, entry['rubric']))

    def one(job):
        arm, r, rubric = job
        user = (f"Question: {questions[r['qid']]['question']}\n\nExpected answer: {rubric['expected']}\n\nAlso accepted: {rubric['accept'] or 'nothing else'}"
                f"\n\nTraps: {rubric['traps'] or 'none listed'}\n\nKey points: {json.dumps(rubric['key_points']) if rubric['key_points'] else 'none listed'}"
                f"\n\nKey figures: {json.dumps(rubric['figures']) if rubric['figures'] else 'none'}\n\nThe answer to grade:\n{r['value']}")
        try:
            got, step = _call(KEY_MODEL, GRADER, user)
            if got.get('grade') not in ('pass', 'partial', 'fail'): return
        except Exception as exc:
            print(f"{arm} {r['qid']} run {r['run']}: not graded ({type(exc).__name__}: {str(exc)[:120]})", flush=True); return
        _append(path, {'arm': arm, 'qid': r['qid'], 'run': r['run'], 'grade': got['grade'], 'reason': str(got.get('reason'))[:600], 'usd': step['usd']})

    with ThreadPoolExecutor(int(workers)) as pool: list(pool.map(one, jobs))
    return f'{len(jobs)} answers sent for grading\n' + report()


def _losses(questions, keyed):
    """Every question the LLM alone got right and Agere did not, with the route and reader that answered: a stack that
    contains the LLM loses only where a cheaper part replaced its judgment unchecked, so each loss names that part."""
    def first(arm):
        path = OUT / f'journal-{load()["version"]}-{arm}.jsonl'
        out = {}
        if path.exists():
            for line in path.read_text().splitlines():
                if line.strip():
                    r = json.loads(line); out.setdefault(r['qid'], r)
        return {r['qid']: r for r in _with_grades(list(out.values()), arm, keyed)}
    app, alone = first('app'), first('emr_assistant')
    lost = []
    for qid in questions:
        a, e, entry = app.get(qid), alone.get(qid), keyed['questions'][qid]
        if not a or not e: continue
        ka, ke = _kind(a['value'], entry['reference'], entry), _kind(e['value'], entry['reference'], entry)
        if ke == 'right' and ka != 'right':
            lost.append({'qid': qid, 'group': questions[qid].get('group') or '', 'kind': ka, 'agere': a['value'], 'alone': e['value'],
                         'reference': entry['reference'], 'tier': a.get('tier'), 'reader': a.get('reader') or '?'})
    return lost


def _paired(app_rows, baseline_rows, keyed, expected):
    """Compare only identical question IDs and repetitions. Missing runs stay visible."""
    app = {(r['qid'], int(r['run'])): r for r in app_rows}
    baseline = {(r['qid'], int(r['run'])): r for r in baseline_rows}
    common = sorted(app.keys() & baseline.keys())
    if not common:
        return {'matched': 0, 'app_attempted': len(app), 'baseline_attempted': len(baseline), 'questions': expected}

    def correct(row):
        entry = keyed['questions'][row['qid']]
        return _kind(row['value'], entry['reference'], entry) == 'right'

    ratings = [(correct(app[k]), correct(baseline[k])) for k in common]
    app_cost = sum(app[k].get('usd', 0.0) for k in common)
    baseline_cost = sum(baseline[k].get('usd', 0.0) for k in common)
    n = len(common)
    return {'matched': n, 'app_attempted': len(app), 'baseline_attempted': len(baseline), 'questions': expected,
            'app_right': sum(a for a, _ in ratings), 'baseline_right': sum(b for _, b in ratings),
            'app_only_right': sum(a and not b for a, b in ratings), 'baseline_only_right': sum(b and not a for a, b in ratings),
            'app_usd_per_question': round(app_cost / n, 4), 'baseline_usd_per_question': round(baseline_cost / n, 4),
            'app_cost_share': round(app_cost / baseline_cost, 4) if baseline_cost else None}


def report():
    data = load()
    keyed = json.loads(KEY.read_text())
    adjudication = SET.with_name(SET.stem + '_adjudication.json')
    adjudicated = os.environ.get('AGERE_NOTES_ADJUDICATED') == '1' and adjudication.exists()
    if adjudicated:   # references corrected after scoring, reported beside the frozen-key scores and never instead of them
        for qid, fix in json.loads(adjudication.read_text())['questions'].items():
            if qid in keyed['questions']:
                keyed['questions'][qid]['reference'] = fix['adjudicated_reference']
                if fix.get('accepted'): keyed['questions'][qid]['accepted'] = fix['accepted']   # a definition two readings of which are defensible
    pick = set(filter(None, os.environ.get('AGERE_NOTES_QIDS', '').split(',')))   # a fixed subset chosen before scoring
    questions = {q['id']: q for q in data['questions'] if q['id'] in keyed['questions'] and (not pick or q['id'] in pick)}
    lines = [f"{data['version']}: {len(questions)} questions, {sum(len(e['documents']) for e in keyed['questions'].values())} documents in scope. "
             f"Key agreement before adjudication {keyed['agreement']['share']:.1%} (kappa {keyed['agreement']['kappa']}), {keyed['agreement']['adjudicated']} adjudicated.",
             'Scoring: +1 right, 0 declined, -10 wrong. A count must be exact; a patient list must match exactly.'
             + (f' REFERENCES ADJUDICATED after scoring ({adjudication.name}); the frozen-key report is the record.' if adjudicated else ''), '']
    summary, arm_rows = {}, {}
    for arm in [a + t for a in ARMS for t in ('', *sorted({p.name.split(a, 1)[1][:-6] for p in OUT.glob(f'journal-{data["version"]}-{a}-*.jsonl')}))]:
        path = OUT / f'journal-{data["version"]}-{arm}.jsonl'
        if not path.exists(): continue
        rows = [json.loads(l) for l in path.read_text().splitlines() if l.strip()]
        rows = [r for r in rows if r['qid'] in questions]
        if not rows: continue
        rows = _with_grades(rows, arm, keyed)
        arm_rows[arm] = rows
        runs = sorted({r['run'] for r in rows})
        kinds = Counter()
        per_run = []
        doc_right = doc_n = 0
        for run in runs:
            these = [r for r in rows if r['run'] == run]
            k = Counter(_kind(r['value'], keyed['questions'][r['qid']]['reference'], keyed['questions'][r['qid']]) for r in these)
            per_run.append(k); kinds.update(k)
            for r in these:
                reference_docs = keyed['questions'][r['qid']]['documents']
                labels = r.get('labels') or {}
                if 'selected_documents' in r:
                    chosen = set(r['selected_documents'])
                    labels = {rid: 'yes' if rid in chosen else 'no' for rid in reference_docs}
                for rid, label in labels.items():
                    truth = reference_docs.get(rid, {}).get('label')
                    if truth: doc_n += 1; doc_right += (label or 'no') == truth
        by_q = defaultdict(dict)
        for r in rows: by_q[r['qid']][r['run']] = json.dumps(r['value'], sort_keys=True)
        full = [q for q, v in by_q.items() if len(v) == len(runs)]
        same = sum(1 for q in full if len(set(by_q[q].values())) == 1)
        n = len(rows)
        usd = sum(r.get('usd', 0.0) for r in rows)
        summary[arm] = {'runs': len(runs), 'answers': n, **{k: kinds[k] for k in ('right', 'wrong', 'declined')}, 'accuracy': round(kinds['right'] / n, 4),
                        'score': kinds['right'] - PENALTY * kinds['wrong'], 'usd_per_question': round(usd / n, 4), 'seconds_per_question': round(sum(r['seconds'] for r in rows) / n, 1),
                        'same_answer_every_run': f'{same} of {len(full)}' if len(runs) > 1 else None,
                        'document_reads_right': round(doc_right / doc_n, 4) if doc_n else None,
                        'right_per_run': [k['right'] for k in per_run], 'errors': sum(1 for r in rows if r.get('status') == 'error')}
        groups = defaultdict(lambda: Counter())
        for r in rows:
            g = questions[r['qid']].get('group') or 'all'
            groups[g][_kind(r['value'], keyed['questions'][r['qid']]['reference'], keyed['questions'][r['qid']])] += 1
            groups[g]['n'] += 1; groups[g]['usd'] += r.get('usd', 0.0)
        summary[arm]['by_group'] = {g: {'n': c['n'], 'right': c['right'], 'wrong': c['wrong'], 'declined': c['declined'], 'accuracy': round(c['right'] / c['n'], 4),
                                        'usd_per_question': round(c['usd'] / c['n'], 4)} for g, c in sorted(groups.items())}
        s = summary[arm]
        lines.append(f"{arm:10s} {s['runs']} run(s): right {s['right']}, wrong {s['wrong']}, declined {s['declined']} of {n} "
                     f"({s['accuracy']:.1%}); score {s['score']}; ${s['usd_per_question']:.4f} and {s['seconds_per_question']} s a question; "
                     f"right per run {s['right_per_run']}; same answer every run {s['same_answer_every_run']}"
                     + (f"; document reads matching the key {s['document_reads_right']:.1%}" if s['document_reads_right'] is not None else '')
                     + (f"; errors {s['errors']}" if s['errors'] else ''))
        marks = Counter((r['value'].get('grade') if isinstance(r['value'], dict) else 'not graded yet') for r in rows
                        if keyed['questions'][r['qid']].get('aggregate') == 'graded' and r['value'] is not None)
        if marks:
            s['grades'] = dict(marks)   # a partial counts as wrong above; the grades themselves are kept here
            lines.append(f"{'':10s} graded answers: " + ', '.join(f'{k} {v}' for k, v in sorted(marks.items())) + ' (only a pass is right; "not graded yet" scores nothing: run grade)')
    if any(len(v.get('by_group') or {}) > 1 for v in summary.values()):
        lines += ['', 'By group (right of n, accuracy, $ a question):']
        for arm, v in summary.items():
            lines.append(f'{arm:14s} ' + '  '.join(f"{g}: {x['right']}/{x['n']} ({x['accuracy']:.0%}, ${x['usd_per_question']:.3f})" for g, x in v['by_group'].items()))
    pairs = {}
    for arm, rows in arm_rows.items():
        if arm != 'app' and not arm.startswith('app-'): continue
        tag = arm[len('app'):]
        baseline = 'emr_assistant' + tag
        if baseline in arm_rows:
            pair = _paired(rows, arm_rows[baseline], keyed, len(questions))
            pairs[tag.removeprefix('-') or 'original'] = pair
            if pair['matched']:
                n = pair['matched']
                lines.append(f"Matched {arm} / {baseline}: {pair['app_right']}/{n} at ${pair['app_usd_per_question']:.4f} vs "
                             f"{pair['baseline_right']}/{n} at ${pair['baseline_usd_per_question']:.4f}; "
                             f"{pair['app_attempted']} app and {pair['baseline_attempted']} baseline answers journaled.")
    lost = _losses(questions, keyed)
    if lost:
        lines += ['', f'Right by the LLM alone and not by Agere ({len(lost)}): where each was lost'] + [
            f"  {x['qid']} [{x['group']}] Agere {x['agere']} ({x['kind']}) by {x['tier']}/{x['reader']}; LLM alone {x['alone']}; reference {x['reference']}" for x in lost]
    (OUT / f'report-{data["version"]}{TAG}{"-adjudicated" if adjudicated else ""}.json').write_text(json.dumps(
        {'key_agreement': keyed['agreement'], 'arms': summary, 'matched_pairs': pairs}, indent=1) + '\n')
    return '\n'.join(lines)


if __name__ == '__main__':
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'report'
    if cmd == 'key': print(key(*sys.argv[2:3]))
    elif cmd == 'estimate': print(json.dumps(estimate(), indent=1))
    elif cmd == 'grade': print(grade(*sys.argv[2:3]))
    elif cmd == 'run': print(run(sys.argv[2].split(','), *sys.argv[3:5]))
    else: print(report())
