"""Tier 0: the bottle store. A bottle is a solved question shape that runs with zero model calls.

bottle = question pattern + typed parameters + deterministic SQL recipe + the validation it passed + provenance.
Template matching is exact, with each {name} slot filled by a value of that slot's type. Source-bound compiler
workflows can reuse the same recipe across wording that compiles to the same query and permitted parameters.
A bottle carries the schema version it was made under and is ignored under any other.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
import os
import re
import sqlite3
import time
from pathlib import Path

from . import ledger, store

DEFAULT = 'artifacts/agere-tiered-core/bottles.sqlite3'
_REQUEST_PATH = ContextVar('agere_tiered_bottles', default=None)
SLOT = {'year': r'20\d{2}', 'month': r'20\d{2}-(?:0[1-9]|1[0-2])', 'int': r'\d{1,6}',
        'number': r'\d+(?:\.\d+)?', 'text': r'[a-z0-9][a-z0-9 _\-]{0,60}',
        'unit': r'[a-z0-9%][a-z0-9%./ _\-]{0,60}',
        'instant': r'\d{4}-\d{2}-\d{2}t\d{2}:\d{2}:\d{2}z'}


@contextmanager
def bind(path):
    """Select the recipe database for the current workspace question."""
    if path is None:
        yield
        return
    token = _REQUEST_PATH.set(path)
    try:
        yield
    finally:
        _REQUEST_PATH.reset(token)


def _norm(text):
    return ' '.join(str(text).lower().strip().rstrip('?.').split())


def pattern(template, params):
    """Regex for a template, or None when the template does not carry every parameter exactly once."""
    text = _norm(template)
    names = re.findall(r'\{([a-z_][a-z0-9_]*)\}', text)
    if sorted(names) != sorted(params) or len(set(names)) != len(names): return None
    if any(params[n].get('type') not in SLOT for n in names): return None
    parts = re.split(r'\{[a-z_][a-z0-9_]*\}', text)
    out = re.escape(parts[0])
    for name, rest in zip(names, parts[1:]):
        out += f"(?P<{name}>{SLOT[params[name]['type']]})" + re.escape(rest)
    return out


def infer_template(question, params):
    """Bind a slot only when its typed value occurs once in the original wording."""
    spans = []
    for name, spec in params.items():
        value = str(spec.get('value', ''))
        if not value or not re.fullmatch(SLOT[spec['type']], value, re.I):
            return None
        hits = list(re.finditer(r'(?<!\w)' + re.escape(value) + r'(?!\w)', question, re.I))
        if len(hits) != 1:
            return None
        spans.append((*hits[0].span(), name))
    end = len(question)
    template = question
    for start, stop, name in sorted(spans, reverse=True):
        if stop > end:
            return None
        template = template[:start] + '{' + name + '}' + template[stop:]
        end = start
    return template


def review_key(template, params, sql, grain, reading, version, provenance):
    fields = [template, params, sql, grain, reading, version, provenance.get('question'), provenance.get('model')]
    if provenance.get('native_source'):
        fields.append(provenance['native_source'])
    if provenance.get('native_workflow_source'):
        fields.append(provenance['native_workflow_source'])
    if provenance.get('structured_workflow'):
        fields.extend([provenance['structured_workflow'], provenance.get('teaching_params')])
    if provenance.get('clinical_dependencies'):
        fields.append(provenance['clinical_dependencies'])
    return hashlib.sha256(json.dumps(fields, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def confirmed(key, provenance):
    source_review = provenance.get('independent_source_review') or {}
    if isinstance(source_review,dict) and source_review:
        from .linked_lifecycle_review import KINDS, METHOD
        digest = source_review.get('result_sha256')
        if (provenance.get('structured_workflow') in KINDS
                and source_review.get('method') == METHOD and source_review.get('verdict') == 'confirmed'
                and source_review.get('recipe_sha256') == key and type(source_review.get('records')) is int
                and source_review['records'] > 0
                and isinstance(digest,str) and re.fullmatch(r'[0-9a-f]{64}',digest)):
            return True
    review = provenance.get('second_model') or {}
    second_query = provenance.get('second_query')
    return (isinstance(provenance.get('question'), str) and bool(provenance['question'].strip())
            and isinstance(second_query, dict) and isinstance(review, dict) and review.get('verdict') == 'confirmed'
            and review.get('recipe_sha256') == key and bool(review.get('model'))
            and bool(provenance.get('model')) and review['model'] != provenance['model']
            and bool(second_query.get('sql')))


def _confirmed_row(template, params, sql, grain, reading, version, stored):
    prov = json.loads(stored or '{}')
    key = review_key(template, json.loads(params), sql, json.loads(grain), json.loads(reading or 'null'), version, prov)
    return int(confirmed(key, prov))


# Legacy promotions without a review bound to this exact recipe remain available for rechecking.
LIVE_STATUS = """CASE WHEN status='promoted' AND NOT review_matches(template,params_json,sql,grain_json,
                 read_json,schema_version,provenance_json) THEN 'provisional' ELSE status END"""


class Bottles:
    def __init__(self, path=None):
        self.path = Path(path or _REQUEST_PATH.get() or os.environ.get('AGERE_TIERED_BOTTLES', DEFAULT))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=60)   # questions run in parallel; a busy file waits instead of failing the answer
        self.db.create_function('review_matches', 7, _confirmed_row, deterministic=True)
        self.db.execute('''CREATE TABLE IF NOT EXISTS bottle(
            id INTEGER PRIMARY KEY, created TEXT, template TEXT, pattern TEXT UNIQUE, params_json TEXT, sql TEXT, grain_json TEXT,
            validation_json TEXT, provenance_json TEXT, schema_version TEXT, status TEXT, uses INTEGER DEFAULT 0)''')
        if 'read_json' not in [c[1] for c in self.db.execute('PRAGMA table_info(bottle)')]:
            self.db.execute('ALTER TABLE bottle ADD COLUMN read_json TEXT')
        # The track record: every use of a saved recipe, every independent re-check of its answer, and every time it was applied
        # to a question it does not fit. Read by clinical_core/agere/tiered/upkeep.py, which decides whether a recipe keeps answering.
        self.db.execute('''CREATE TABLE IF NOT EXISTS bottle_event(
            id INTEGER PRIMARY KEY, at TEXT, bottle_id INTEGER, kind TEXT, question TEXT, params_json TEXT, detail_json TEXT)''')
        self.db.execute('CREATE INDEX IF NOT EXISTS bottle_event_bottle ON bottle_event(bottle_id, kind)')
        self.db.commit()

    def add(self, question, recipe, validation, provenance, *, status='provisional'):
        """Store a validated Tier 4 recipe as a bottle. -> (id, None) or (None, reason it was not bottled)."""
        from ..clinical import request_guard
        if request_guard.defer(self.path,(question,recipe,validation,provenance),status):
            return None, 'pending complete Ask evidence'
        template, params = recipe.get('question_template'), recipe.get('params') or {}
        if not question or not question.strip(): return None, 'empty question'
        if any(not isinstance(spec, dict) or spec.get('type') not in SLOT or spec.get('value') is None for spec in params.values()):
            return None, 'parameters require typed values'
        if any(p['type'] == 'int' and not re.fullmatch(r'[+-]?\d+', str(p['value'])) for p in params.values()):
            return None, 'integer parameter has a noninteger value'
        # A quarter in the question may be two ISO date bounds in SQL. Keep those
        # values bound by SQLite and offer the plan only on the exact question.
        fixed = {}
        native_source = provenance.get('native_source')
        workflow_source = provenance.get('native_workflow_source')
        native_workflow = provenance.get('native_workflow')
        if status=='validated_native' and not (workflow_source and native_workflow and validation.get('ok')):
            return None, 'native workflow needs a source and validation'
        native_slots = recipe.get('rebind') if native_source or native_workflow else None
        if native_slots is not None:
            if not set(native_slots) <= set(params):
                return None, 'unknown reusable parameter'
            slots = {name:params[name] for name in native_slots}
            fixed = {name:spec for name,spec in params.items() if name not in slots}
            if not template:
                template = infer_template(question,slots) if slots else question
            if template is None:
                return None, 'reusable parameter must occur exactly once'
        if template and isinstance(template, str) and validation.get('ok') and provenance.get('question') == question:
            offered = pattern(template, slots if native_slots is not None else params)
            match = re.fullmatch(offered, _norm(question)) if offered else None
            tested = slots if native_slots is not None else params
            if not match or any(_norm(match.group(n)) != _norm(p['value']) for n, p in tested.items()):
                if native_slots is not None:
                    return None, 'native template does not bind the executed parameters'
                # The executed plan is still recoverable when its suggested paraphrase was wrong.
                template = None
        if not template:
            template = infer_template(question, params)
            if template is None:
                template = question
                fixed = params
        if native_slots is None:
            slots = {} if fixed else params
        rx = pattern(template, slots)
        if rx is None: return None, 'template does not carry each parameter exactly once with a known type'
        m = re.fullmatch(rx, _norm(question))
        if not m: return None, 'template does not reproduce the original question'
        if any(_norm(m.group(n)) != _norm(params[n].get('value')) for n in slots): return None, 'template slots differ from the recipe parameters'
        used = set(re.findall(r'(?<![:\w]):([a-z_][a-z0-9_]*)', recipe['sql']))
        if used != set(params): return None, 'SQL placeholders do not match the parameters'
        version = store.schema_version()
        if native_source:
            # Preserve the unique pattern constraint while keeping these recipes isolated per source.
            rx += '(?#'+hashlib.sha256(native_source.encode()).hexdigest()+')'
        if native_workflow:
            rx += '(?#'+hashlib.sha256(f'{workflow_source}:{native_workflow}'.encode()).hexdigest()+')'
        if not (native_source or workflow_source):
            from . import knowledge

            dependencies = knowledge.dependencies(question)
            if dependencies:
                provenance = {**provenance, 'clinical_dependencies': dependencies}
                rx += '(?#'+hashlib.sha256(json.dumps(dependencies, sort_keys=True).encode()).hexdigest()+')'
        types = {n: {'type': p['type'], **({'fixed': p['value']} if n in fixed else {})} for n, p in params.items()}
        key = review_key(template, types, recipe['sql'], recipe.get('grain') or [], recipe.get('read'), version, provenance)
        if status in ('promoted', 'confirmed') and not confirmed(key, provenance):
            status = 'provisional'
        try:
            cur = self.db.execute('INSERT INTO bottle(created,template,pattern,params_json,sql,grain_json,validation_json,provenance_json,'
                                  'schema_version,status,read_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                                  (time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), template, rx,
                                   json.dumps(types), recipe['sql'],
                                   json.dumps(recipe.get('grain') or []), json.dumps(validation), json.dumps(provenance),
                                   version, status, json.dumps(recipe['read']) if recipe.get('read') else None))
            self.db.commit()
            return cur.lastrowid, None
        except sqlite3.IntegrityError:
            old = self.db.execute('SELECT id, status FROM bottle WHERE pattern = ?', (rx,)).fetchone()
            if not old or old[1] != 'rejected':
                self.db.rollback()
                return None, 'a bottle with this pattern already exists'
            # A rejected plan is replaced by the new validated one, which starts again as provisional.
            self.db.execute('UPDATE bottle SET created=?, template=?, params_json=?, sql=?, grain_json=?, validation_json=?, provenance_json=?, '
                            'schema_version=?, status=?, read_json=? WHERE id=?',
                            (time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), template, json.dumps(types),
                             recipe['sql'], json.dumps(recipe.get('grain') or []), json.dumps(validation),
                             json.dumps({**provenance, 'replaced_rejected': True}), version, status,
                             json.dumps(recipe['read']) if recipe.get('read') else None, old[0]))
            self.db.commit()
            return old[0], None

    def _relabel(self, version):
        """Once per warehouse: recipes saved under the old data-digest key of this very data are relabelled with its schema key,
        so they keep answering after the next data refresh."""
        done = store.scoped('bottles_relabelled')
        if self.path in done: return
        legacy = store.data_version()
        if legacy and legacy != version:
            n = self.db.execute('UPDATE bottle SET schema_version=? WHERE schema_version=?', (version, legacy)).rowcount
            self.db.commit()
            if n: print(f'{n} saved recipes relabelled from {legacy} to {version}', flush=True)
        done[self.path] = True

    def match(self, question, *, statuses=('promoted',), native_workflow=None, candidate_review_keys=None):
        """Match an exact typed template or a source-bound compiler workflow under the current schema."""
        # Matched without regard to case, but slot values keep the question's own case (identifiers are case-sensitive).
        text, version = ' '.join(str(question).strip().rstrip('?.').split()), store.schema_version()
        self._relabel(version)
        marks = ','.join('?' * len(statuses))
        effective_status = LIVE_STATUS if candidate_review_keys is not None else 'status'
        compiled = False
        plan = None
        for bid, template, rx, params_json, sql, grain_json, read_json, stored, status in self.db.execute(
                f'SELECT id, template, pattern, params_json, sql, grain_json, read_json, provenance_json, ({effective_status}) '
                f'FROM bottle WHERE schema_version=? AND ({LIVE_STATUS}) IN ({marks}) ORDER BY id',
                (version, *statuses)):
            provenance = json.loads(stored or '{}')
            workflow_source = provenance.get('native_workflow_source')
            structured = provenance.get('structured_workflow')
            workflow = provenance.get('native_workflow')
            types = json.loads(params_json)
            if structured:
                if workflow_source != str(store.path().resolve()):
                    continue
                if not compiled:
                    from . import structured_workflows
                    plan = structured_workflows.compile_question(question)
                    compiled = True
                if (plan is None or plan.name != structured or plan.sql != sql
                        or list(plan.grain) != json.loads(grain_json) or read_json is not None):
                    continue
                params = dict(plan.params)
            elif workflow:
                if (native_workflow is None or workflow != native_workflow.name
                        or workflow_source != str(store.path().resolve())
                        or sql != native_workflow.sql
                        or tuple(json.loads(grain_json)) != native_workflow.grain or read_json is not None):
                    continue
                params = native_workflow.params
                if types.keys() != params.keys() or any(
                        re.fullmatch(SLOT[spec['type']], str(params[name]), re.I) is None
                        or ('fixed' in spec and params[name] != spec['fixed']) for name, spec in types.items()):
                    continue
            else:
                m = re.fullmatch(rx, text, re.I)
                if not m:
                    continue
                if not (workflow_source or provenance.get('native_source')):
                    from . import knowledge

                    if provenance.get('clinical_dependencies', {}) != knowledge.dependencies(question):
                        continue
                params = {n: (int(v) if types[n]['type'] == 'int' else v) for n, v in m.groupdict().items()}
                params.update({n: (t['fixed'] if t['type'] == 'number' else int(t['fixed']) if t['type'] == 'int' else str(t['fixed']))
                               for n, t in types.items() if 'fixed' in t})
            if candidate_review_keys is not None and status!='promoted':
                key = review_key(template,json.loads(params_json),sql,json.loads(grain_json),json.loads(read_json or 'null'),version,provenance)
                if candidate_review_keys.get(bid)!=key or not confirmed(key,provenance):
                    continue
            if structured:
                return {'id':bid, 'sql':sql, 'grain':list(plan.grain), 'read':None,
                        'compiled_workflow':structured, 'nullable':plan.nullable}, params
            if workflow_source and not workflow:
                from . import structured_workflows
                plan = structured_workflows.compile_question(question)
                if (workflow_source!=str(store.path().resolve()) or plan is None
                        or plan.sql!=sql or plan.params!=params):
                    continue
            source = provenance.get('native_source')
            if source:
                if source != str(store.path().resolve()):
                    continue
                from contextlib import closing
                from . import native_counts
                with closing(store.connect()) as db:
                    plan = native_counts.compile_count(question,db)
                if plan is None or plan.sql!=sql or plan.params!=params:
                    continue
            return {'id': bid, 'sql': sql, 'grain': json.loads(grain_json), 'read': json.loads(read_json) if read_json else None}, params
        return None

    EVENTS = ('use', 'near_use', 'check_agree', 'check_differ', 'misapplied')

    def used(self, bottle_id, question=None, params=None, via='exact', *, expected_key=None):
        """Credit the revision used, once per request, only after successful release."""
        from copy import deepcopy
        from ..clinical import request_guard
        guard=request_guard.current()
        if guard and expected_key is None:
            if guard.released is False:
                return False
            if guard.released is None:
                row=self.details(bottle_id)
                if row:
                    guard.pending_uses[(self.path,bottle_id)]=(row['review_key'],(question,deepcopy(params),via))
                return False
        with self.db:
            # Take the write lock before checking the revision. A replacement
            # must never inherit credit from a request already in flight.
            cur=self.db.execute('UPDATE bottle SET uses = uses + 1 WHERE id=?', (bottle_id,))
            if not cur.rowcount:
                return False
            if expected_key and self.details(bottle_id)['review_key']!=expected_key:
                self.db.rollback()
                return False
            self.event(bottle_id, 'use' if via == 'exact' else 'near_use', question, params)
        return True

    def event(self, bottle_id, kind, question=None, params=None, detail=None, at=None):
        """One line of a recipe's track record. kind: use, near_use, check_agree, check_differ, misapplied."""
        if kind not in self.EVENTS: raise ValueError(f'unknown track-record event {kind}')
        self.db.execute('INSERT INTO bottle_event(at, bottle_id, kind, question, params_json, detail_json) VALUES(?,?,?,?,?,?)',
                        (at or time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), bottle_id, kind,
                         ledger.fingerprint(question) if (question is not None and ledger.hosted()) else question,
                         json.dumps(params, default=str) if params is not None else None, json.dumps(detail, default=str) if detail is not None else None))
        self.db.commit()

    def record(self, bottle_id):
        """-> {kind: count} for one recipe."""
        out = {k: 0 for k in self.EVENTS}
        out.update(dict(self.db.execute("SELECT kind, COUNT(*) FROM bottle_event WHERE bottle_id = ? AND (detail_json IS NULL OR detail_json NOT LIKE '%superseded%') GROUP BY kind", (bottle_id,)).fetchall()))
        return out

    def records(self):
        """-> {bottle_id: {kind: count}} for every recipe with any event."""
        out = {}
        for bid, kind, n in self.db.execute("SELECT bottle_id, kind, COUNT(*) FROM bottle_event WHERE detail_json IS NULL OR detail_json NOT LIKE '%superseded%' GROUP BY bottle_id, kind"):
            out.setdefault(bid, {k: 0 for k in self.EVENTS})[kind] = n
        return out

    def uses(self, bottle_id, limit=20):
        """-> distinct (question, params) this recipe answered, most recent first."""
        seen, out = set(), []
        for q, pj in self.db.execute("SELECT question, params_json FROM bottle_event WHERE bottle_id = ? AND kind IN ('use', 'near_use') AND question IS NOT NULL ORDER BY id DESC", (bottle_id,)):
            if q.lower() in seen: continue
            seen.add(q.lower()); out.append((q, json.loads(pj) if pj else {}))
            if len(out) >= limit: break
        return out

    def near_blocked(self, at_least=2):
        """Recipes applied to a question they do not fit at least this many times: the near-match rung no longer offers them."""
        return {r[0] for r in self.db.execute("SELECT bottle_id FROM bottle_event WHERE kind = 'misapplied' GROUP BY bottle_id HAVING COUNT(*) >= ?", (at_least,))}

    def record_review(self, bottle, key, review, second_query):
        """Update the exact provisional recipe that was reviewed, even with concurrent writers."""
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            current = self.details(bottle)
            if current is None or current['review_key'] != key or current['status'] != 'provisional':
                return False
            prov = {**current['provenance'], 'second_model':{**review, 'recipe_sha256':key}, 'second_query':second_query}
            prov['confirmed_by_second_model'] = confirmed(key, prov)
            self.db.execute("UPDATE bottle SET provenance_json=?,status='provisional' WHERE id=?", (json.dumps(prov), bottle))
        return True

    def record_linked_source_review(self, bottle, key, review):
        """Record the checked source result for the exact provisional recipe version."""
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            current = self.details(bottle)
            if current is None or current['review_key'] != key or current['status'] != 'provisional':
                return False
            provenance = {**current['provenance'],'independent_source_review':{**review,'recipe_sha256':key}}
            if not confirmed(key,provenance):
                return False
            self.db.execute('UPDATE bottle SET provenance_json=? WHERE id=?', (json.dumps(provenance),bottle))
        return True

    def set_status(self, bottle_id, status, reason=None, *, expected_key=None, expected_status=None):
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            row = self.details(bottle_id)
            if row is None:
                raise KeyError(bottle_id)
            if ((expected_key is not None and row['review_key'] != expected_key)
                    or (expected_status is not None and row['status'] != expected_status)):
                return row['status']
            prov = row['provenance']
            if status=='reported' and row['status']!='reported':
                prov['suspended_revision']={'status':row['status'],'key':row['review_key']}
            if status=='restore_after_review':
                prior=prov.pop('suspended_revision',{})
                status=prior.get('status') if prior.get('key')==row['review_key'] else 'provisional'
                if status not in ('promoted','validated_native','rejected','retired','confirmed'):
                    status='provisional'
            if status in ('promoted', 'confirmed') and not confirmed(row['review_key'], prov):
                status, reason = 'provisional', 'Independent confirmation is required for this recipe revision.'
            prov.setdefault('status_history', []).append({'status': status, 'reason': reason,
                                            'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())})
            self.db.execute('UPDATE bottle SET status=?, provenance_json=? WHERE id=?', (status,json.dumps(prov),bottle_id))
        return status

    def details(self, bottle_id):
        return next(iter(self.full(bottle_id)), None)

    def full(self, bottle_id=None):
        query = f'SELECT id,template,({LIVE_STATUS}),sql,params_json,grain_json,read_json,validation_json,provenance_json,schema_version FROM bottle'
        rows = self.db.execute(query+' ORDER BY id' if bottle_id is None else query+' WHERE id=?',
                               () if bottle_id is None else (bottle_id,))
        result = []
        for bid, template, status, sql, params, grain, reading, validation, stored, version in rows:
            types, grain, reading, prov = json.loads(params), json.loads(grain), json.loads(reading or 'null'), json.loads(stored)
            result.append({'id':bid, 'template':template, 'status':status, 'sql':sql, 'params':types, 'grain':grain,
                           'read':reading, 'validation':json.loads(validation), 'provenance':prov,
                           'review_key':review_key(template, types, sql, grain, reading, version, prov)})
        return result

    def all(self):
        cur = self.db.execute(f'SELECT id, template, ({LIVE_STATUS}), uses, schema_version FROM bottle ORDER BY id')
        return [dict(zip(('id', 'template', 'status', 'uses', 'schema_version'), r)) for r in cur.fetchall()]
