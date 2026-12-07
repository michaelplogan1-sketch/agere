"""The measured guarantee in production: a small sample of live questions is also answered by the LLM alone, in the
background, and any route that does worse than it on a kind of question is switched off for that kind.

  sample     after a route answers, with probability RATE the same question is answered again by the LLM-alone
             configuration (takeover.answer: the top-tier model with read-only query and document tools, 12 turns)
  compare    code compares the two answers' figures; when they differ the top-tier model reviews both, with each one's
             method and evidence in front of it, and says which is right (or neither, or that it cannot tell)
  standing   per kind of question (route, structured or documents, and scale) code keeps how often each was right
  switch     a kind with at least MIN_COMPARED comparisons where the route was right less often than the LLM alone is
             switched off: its questions go to the last rung, which is the LLM-alone configuration, until a person resets it

Hosted mode keeps no question text: only the kind, a fingerprint and the verdict are stored. Off unless
AGERE_TIERED_SHADOW_RATE is above 0; the background answer costs what an LLM-alone answer costs.
"""
import json
import os
import random
import sqlite3
import threading
import time
from pathlib import Path

from . import ledger, models

DEFAULT = 'artifacts/agere-tiered-core/shadow.sqlite3'
MIN_COMPARED = 8   # AGERE_TIERED_SHADOW_MIN overrides
ROUTES = ('bottles', 'recipes', 'system1', 'slm', 'near', 'llm', 'analyst', 'methods')
_LOCK = threading.Lock()


def _now():
    import datetime
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='microseconds')


def rate():
    try:
        return max(0.0, min(1.0, float(os.environ.get('AGERE_TIERED_SHADOW_RATE', '0'))))
    except ValueError:
        return 0.0


def _db():
    path = Path(os.environ.get('AGERE_TIERED_SHADOW', DEFAULT))
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.execute('CREATE TABLE IF NOT EXISTS shadow(at TEXT, kind TEXT, question TEXT, agree INTEGER, verdict TEXT, agere TEXT, alone TEXT, why TEXT, usd REAL)')
    db.execute('CREATE TABLE IF NOT EXISTS reset(kind TEXT, at TEXT, by TEXT)')
    return db


def reader(result):
    """Which reader decided the documents: the one measured reading chose, else the cheapest model reader that read.
    A route is only as good as its reader (2026-11-18: every loss at scale came from a cheaper reader), so the reader is part
    of the kind and a reader below the LLM alone is switched off without switching off the route's other readers."""
    steps = ((result or {}).get('planner_receipt') or {}).get('steps') or []
    for s in steps:
        if s.get('reader') == 'calibration' and s.get('chosen'): return s['chosen']
    used = [s.get('reader') for s in steps if s.get('tier') == 'read' and s.get('outcome') == 'read' and s.get('reader') in ('system1', 'slm', 'llm', 'top')]
    return used[0] if used else 'top'


def kind(result):
    """The kind of question a route answered: route, structured or documents, scale and reader. -> str or None."""
    recipe = ((result or {}).get('planner_receipt') or {}).get('recipe') or {}
    if recipe.get('certified_definition'): return None   # independently reconciled on this warehouse during onboarding
    core = (result or {}).get('tiered_core') or {}
    tier = core.get('final_tier')
    if tier not in ROUTES: return None
    docs = len(core.get('documents') or [])
    if not docs: return f'{tier}:structured'
    return f"{tier}:documents:{'small' if docs <= 30 else 'medium' if docs <= 1000 else 'population'}:{reader(result)}"


def standing(k):
    """-> {'compared', 'route_right', 'alone_right', 'disabled'} for one kind, counting only comparisons since its last reset."""
    with _LOCK:
        db = _db()
        try:
            since = db.execute('SELECT MAX(at) FROM reset WHERE kind = ?', (k,)).fetchone()[0] or ''
            rows = db.execute('SELECT agree, verdict FROM shadow WHERE kind = ? AND at > ? AND verdict IS NOT NULL', (k, since)).fetchall()
        finally:
            db.close()
    decided = [(a, v) for a, v in rows if v != 'unclear']
    route = sum(1 for a, v in decided if a or v in ('agere', 'both'))
    alone = sum(1 for a, v in decided if a or v in ('alone', 'both'))
    return {'compared': len(decided), 'route_right': route, 'alone_right': alone,
            'disabled': len(decided) >= int(os.environ.get('AGERE_TIERED_SHADOW_MIN', MIN_COMPARED)) and route < alone}


def disabled(k):
    return bool(k) and standing(k)['disabled']


def reset(k, by='person'):
    """A person switches a kind back on (after the route was fixed); earlier comparisons stop counting."""
    with _LOCK:
        db = _db()
        try:
            db.execute('INSERT INTO reset VALUES(?,?,?)', (k, _now(), by)); db.commit()
        finally:
            db.close()


def _figures(columns, rows, text=''):
    from . import narrative
    nums = {str(v) for r in rows or [] for v in r if isinstance(v, (int, float)) and not isinstance(v, bool)}
    return nums | narrative._numbers(text or '')


def _agree(question, result, alone):
    from . import readings
    table = (result.get('answer') or {}).get('table') or []
    columns = list(table[0]) if table else []
    rows = [[r.get(c) for c in columns] for r in table]
    if rows and alone.get('rows') and readings.same(rows, alone['rows'], question): return True
    mine = {str(v) for r in rows[:1] for v in r if isinstance(v, (int, float)) and not isinstance(v, bool)} if len(rows) == 1 else set()
    return bool(mine) and mine <= _figures(alone.get('columns'), alone.get('rows'), alone.get('text'))


REVIEW = '''Two answers were given to one data question over a health system's records. Decide which is right, from the
methods and evidence shown. Return one JSON object and nothing else:
{"right": "first" or "second" or "both" or "neither" or "unclear", "why": "<one sentence>"}'''


def _review(question, result, alone):
    answer, receipt = result.get('answer') or {}, result.get('planner_receipt') or {}
    recipe = receipt.get('recipe') or {}
    first = (f"Answer: {answer.get('headline')}\nTable (first rows): {json.dumps((answer.get('table') or [])[:10], default=str)}\n"
             f"Method: {str(recipe.get('sql') or '')[:2000]}" + (f"\nEach selected document read against: {recipe['read'].get('statement')}" if recipe.get('read') else '')
             + '\nEvidence: ' + ' | '.join(str(g) for g in (answer.get('grounding') or [])[:12]))
    second = (f"Answer: {alone.get('text')}\nTable (first rows): {json.dumps((alone.get('rows') or [])[:10], default=str)}\n"
              f"Queries: {' | '.join(q[:600] for q in alone.get('queries') or [])}\nDocuments read: {', '.join(alone.get('documents') or [])[:600]}")
    text, step = models._claude(models_top(), REVIEW, f'Question: {question}\n\nFirst answer:\n{first}\n\nSecond answer:\n{second}')
    try:
        out = models._json(text)
        verdict = {'first': 'agere', 'second': 'alone', 'both': 'both', 'neither': 'neither'}.get(out.get('right'), 'unclear')
        return verdict, str(out.get('why') or '')[:300], step
    except (ValueError, json.JSONDecodeError):
        return 'unclear', 'the review was not readable', step


def models_top():
    from . import takeover
    return takeover.MODEL


def compare(question, result, cohort=None):
    """Answer the question the LLM-alone way and record how the route did. -> the stored row as a dict."""
    from . import takeover
    k = kind(result)
    got = takeover.answer(question, cohort)
    usd = (got or {}).get('usd', 0.0)
    if got is None or got.get('ask'):
        agree, verdict, why = None, None, 'the LLM alone produced no answer'
    elif _agree(question, result, got):
        agree, verdict, why = True, 'both', 'same figures'
    else:
        verdict, why, step = _review(question, result, got)
        agree, usd = False, usd + step.get('usd', 0.0)
    row = {'at': _now(), 'kind': k, 'question': ledger.fingerprint(question) if ledger.hosted() else question,
           'agree': agree, 'verdict': verdict, 'agere': None if ledger.hosted() else str((result.get('answer') or {}).get('headline'))[:400],
           'alone': None if ledger.hosted() or not got else str(got.get('text'))[:400], 'why': why, 'usd': round(usd, 6)}
    with _LOCK:
        db = _db()
        try:
            db.execute('INSERT INTO shadow VALUES(?,?,?,?,?,?,?,?,?)', (row['at'], k, row['question'], None if agree is None else int(agree), verdict,
                                                                     row['agere'], row['alone'], why, row['usd'])); db.commit()
        finally:
            db.close()
    return row


def sample(question, result, cohort=None, chance=random.random):
    """Maybe compare this answer in the background. -> the thread started, or None."""
    k = kind(result)
    if not k or rate() <= 0 or chance() >= rate(): return None
    def work():
        try:
            compare(question, result, cohort)
        except Exception as exc:   # the shadow never touches the person's answer
            import sys
            print(f'tiered shadow comparison failed: {type(exc).__name__}: {str(exc)[:200]}', file=sys.stderr, flush=True)
    # A background worker needs the very same warehouse and retained question scope.
    # Do not carry the foreground cost probe into independently accounted shadow traffic.
    from . import store
    from ..clinical import ask_context
    if any(item['kind'] == 'selected_patient_chart' for item in ask_context.scoped_observations(cohort)):
        return None
    database = store.DB_OVERRIDE.get()
    def scoped_work():
        token = store.DB_OVERRIDE.set(database)
        try:
            work()
        finally:
            store.DB_OVERRIDE.reset(token)
    t = threading.Thread(target=scoped_work, daemon=True, name='agere-shadow')
    t.start()
    return t
