"""The analyst rung: on a question no verified recipe covers, the top-tier model works the way an analyst would before it
commits to a plan, and code and System One then carry the plan out at any scale.

  model     explores with cheap probes: a query preview (row count and first rows), a sample of the documents a selection
            picks (type, date, opening words, System One's judgment of each against the statement and the kind asked)
  model     ends with one executable plan: the selection SQL, the statement each document is read against (and the kind of
            document it must be), and the aggregation; or a recipe over structured columns
  code      refuses to run a plan blind: a reading plan whose selection was never sampled, or a query never previewed, is
            sampled or previewed first and shown to the model, which confirms or revises it
  code + S1 execute it (router.attempt, read.execute): every selected document is read, System One first, at population
            scale; numbers are computed by code; governed and clinical definitions are checked as on every rung
  check     an independent method (the recipe writer, without probes and without seeing this plan) answers the same
            question; System One judges whether the result answers what was asked. A disagreement goes back to this model
            with both results in front of it (escalation); a reading it cannot settle goes to the person
  save      a plan the independent method reproduced is saved as a recipe, so the next question of that shape is nearly free

The model never reads documents in bulk: it sees at most SAMPLE_MAX documents per sample and SEEN_MAX in all.
"""
import json
import os
import time

from . import models, store

MODEL = os.environ.get('AGERE_TIERED_ANALYST_MODEL', models.LLM)
MAX_TURNS = int(os.environ.get('AGERE_TIERED_ANALYST_TURNS', '8'))
REPAIR_TURNS = 3          # extra turns after the plan ran: a repair, or reconciling with the independent method
MAX_SECONDS = float(os.environ.get('AGERE_TIERED_ANALYST_SECONDS', '360'))
ROWS_SHOWN = 15
CELL = 160
SAMPLE_MAX = 6
SEEN_MAX = 18             # documents the model sees in one question, over every sample
SNIPPET = 700
DEFINITIONS_K = 2         # reference recipes shown in full: the analyst can probe, so it needs fewer worked examples (cost)
CHECK_K = 3               # the same for the independent recipe writer
AGREE_SHARE = 0.9         # two selections agree when they share this much of their union


def enabled():
    return os.environ.get('AGERE_TIERED_ANALYST', 'on') == 'on'


def cross_check_on():
    """The blind independent recipe writer (cost $0.10 a question) is off from 2026-11-18: on document questions the
    calibration sample read by the top-tier model is the evidence, on structured ones the previewed query and the certified
    definitions. AGERE_TIERED_ANALYST_CROSSCHECK=on restores it."""
    return os.environ.get('AGERE_TIERED_ANALYST_CROSSCHECK', 'off') == 'on'


def asks_documents(question):
    """Does the question ask what documents say (notes, letters, reports, summaries, faxes)? Then it is answered by reading
    them; structured columns may only narrow which documents are read (scale_v2 V04, V09 were answered from columns)."""
    import re
    text = re.sub(r'(?i)(?:^|[.!?;]\s*|\band\s+)report\s+(?=(?:the\s+)?(?:dollars?|cents?|percent(?:age)?|counts?|totals?|results?|values?|answers?|amounts?|in\b|to\b|as\b))', ' ', str(question))
    return bool(re.search(r'\b(notes?|documents?|letters?|faxe?s|faxed|scans?|scanned|summar(?:y|ies)|reports?|records? (?:say|state)|consults?)\b', text, re.I))


def definitions_settle(question):
    """A certified customer definition governs this question: it is applied, and no alternative reading is offered on it."""
    from . import customer
    try:
        return bool(customer.relevant(question))
    except Exception:
        return False


def promote_agreed():
    """A plan the independent method reproduced is saved promoted (it is answered from the saved recipe next time); off in
    an evaluation so each held-out question is answered on its own."""
    return os.environ.get('AGERE_TIERED_ANALYST_PROMOTE', 'on') == 'on'


INTRO_OLD = '''You write one SQL recipe that answers a data question over a read-only SQLite semantic layer.
You never see data rows and you never state a number yourself: code will execute your recipe.'''
INTRO = '''You are the analyst for one data question over a read-only SQLite semantic layer of a health system's records
(structured tables, clinical notes, scanned and faxed outside documents, exchange documents). You explore with cheap probes,
then hand code one executable plan. You never state a number yourself: code executes your plan over the whole population.'''

ANALYST = '''

HOW YOU WORK. Each reply is ONE JSON object and nothing else, one of:
  {"probe": "query", "sql": "<one SELECT>", "params": {...}}
      code runs it and shows you the total row count and the first %(rows)d rows. Use it for counts by document_type,
      source, facility and period, for checking a join or a vocabulary value, and to preview a structured answer.
  {"probe": "sample", "sql": "<a document selection whose first columns are record_id, patient_id>", "params": {...},
   "statement": "<the statement you would read each document against>", "kind": "<optional: the kind of document wanted>", "n": <2 to %(sample)d>}
      code draws n documents spread across the selection and shows each one's source, type, date and opening words, with
      System One's judgment of it against the statement (and the kind). You see the documents' openings only, never all of them.
  {"plan": <exactly one recipe or reading plan object as described above, plus
            "answer": {"shape": "number" | "list" | "table", "column": "<for number: the one result column that is the answer>"}>}
      your final, executable answer. A reading plan's "read" may also carry "kind": "<what each document must be>", for
      example "a letter from an outside cardiologist" : System One then classifies every selected document by its content
      and only documents of that kind are read against the statement.
  {"cannot_answer": "<what is missing>"}  or  {"readings": [...]} as described above.

Rules for the analyst:
- Never plan blind. Before a reading plan, sample its selection; before a structured plan, preview its query. Code will
  not run a plan whose selection or query you have not seen; it samples or previews it for you and asks again.
- The selection is the most common failure. Check with counts by source and document_type that it holds the kind of
  document the question means, no narrower and no wider, and that the patients, facility and period are right.
- Every condition a column can decide goes in the SQL: facility, sender (document.sender: who sent a fax or exchange
  document, the facility of a note), how it arrived (document.received_via), its title (document.title), source, dates,
  the patient group. Never drop a filter the question names because a column looks unreliable.
- Add no condition that neither the question nor a certified definition states: no source, claim type, status or
  population filter of your own. When you are unsure whether a condition belongs, leave it out and say so in "why".
- Type labels of scanned and faxed documents are unreliable. Only for the kind of document no column decides, name
  the kind in "read": every document the SQL selected is then classified by its content. The kind narrows the
  question's own scope; it never replaces a column filter.
- Answer exactly what was asked, nothing more. A question asking how many, what share, what rate or how much has
  shape "number" and one answer column: for a reading plan "documents_stating" (how many documents/notes/letters) or
  "patients_stating" (how many patients); for a recipe, the column your SQL computes for it. Do not add neighbouring
  figures (patients beside admissions, outside beside ours): code shows only the answer column.
- Code reads EVERY selected document (up to 20000; System One first, models only where it is unsure). Do not narrow the
  question's scope to save reading, and do not count or judge documents yourself.
- Finish in as few replies as you can: two or three probes usually settle a plan. You have at most %(turns)d replies.'''

SOURCE = None   # store.SOURCE_NOTE: one wording for every LLM path

AFTER = '''Code ran your plan. %s
%s
Decide from the evidence, not from your earlier reasoning. If the other selection applies a column filter the question
names (a facility, sender, period, source), adopt it. Reply with {"keep": "<which documents or rows only your plan has,
and why each belongs in the question as asked>"} to stand by it, or a revised {"plan": ...} (you may probe first), or
{"readings": [...]} if the question genuinely has two readings that give different answers.'''


def _cell(v):
    return v if not isinstance(v, str) or len(v) <= CELL else v[:CELL] + '...'


def plain(params):
    """Probe or plan parameters as plain values: {"year": {"type": "year", "value": "2029"}} or {"year": "2029"}."""
    out = {}
    for k, v in (params or {}).items():
        v = v.get('value') if isinstance(v, dict) else v
        out[str(k)] = int(v) if isinstance(v, str) and v.isdigit() and len(v) < 4 else v
    return out


def _used(sql, params):
    import re
    names = set(re.findall(r'(?<![:\w]):([a-z_][a-z0-9_]*)', sql or ''))
    return {k: v for k, v in params.items() if k in names}


def key(sql, params):
    """Two selections are the same plan when their SQL (spacing and case aside) and their values are the same."""
    return ' '.join(str(sql or '').split()).lower() + '|' + json.dumps(sorted((k, str(v)) for k, v in _used(sql, params).items()))


def selection(sql, params, db):
    """-> record_ids a document selection picks, in its order."""
    columns, rows = store.run(sql, _used(sql, params), db)
    if 'record_id' not in columns: raise store.RecipeError('A document selection must select record_id')
    at = columns.index('record_id')
    return list(dict.fromkeys(r[at] for r in rows))


def summary(columns, rows, documents=None, limit=ROWS_SHOWN):
    text = f'Result: {len(rows or [])} rows, columns {json.dumps(columns)}; first rows: ' + json.dumps([[_cell(v) for v in r] for r in (rows or [])[:limit]], default=str)
    if documents:
        by = {}
        for d in documents: by[str(d.get('label'))] = by.get(str(d.get('label')), 0) + 1
        text += f'. {len(documents)} documents were read: ' + ', '.join(f'{n} {k}' for k, n in sorted(by.items()))
        kinds = [d for d in documents if 'kind' in d]
        if kinds: text += f"; {sum(1 for d in kinds if d.get('kind') == 'yes')} were of the kind asked"
    return text


class Session:
    """One question's analyst conversation. plan() -> a recipe to execute, or None (see .outcome)."""

    def __init__(self, question, db, *, why=None, cohort=None, s1_ledger=None):
        from . import warehouse_prompt
        self.compact = warehouse_prompt.context(question, db)
        if self.compact:
            self.system, prefix = self.compact, ''
        else:
            system, prefix = models.recipe_system(question, DEFINITIONS_K)
            system = system.replace(INTRO_OLD, INTRO) if INTRO_OLD in system else INTRO + '\n\n' + system
            self.system = system + ANALYST % {'rows': ROWS_SHOWN, 'sample': SAMPLE_MAX, 'turns': MAX_TURNS}
            if cohort is None:   # inside a patient group only the layer's tables are restricted to it, so source tables are not offered
                source = store.source_schema_text(db)
                if source: self.system += store.SOURCE_NOTE % source
            from . import layer_audit
            self.system += layer_audit.note()   # built-in tables the onboarding audit found defective (store.data_view_text says the same)
        self.model = models.SLM if self.compact and (not asks_documents(question) or (cohort is not None and len(cohort) == 1)) else MODEL
        self.question, self.db, self.s1_ledger = question, db, s1_ledger
        from ..clinical import ask_context
        self.cohort = cohort
        self.log = [prefix + 'Question: ' + question]
        handoff = ask_context.model_context(cohort)
        if handoff:
            self.log.append(handoff)
        if why: self.log.append('Why the cheaper methods did not answer it: ' + str(why)[:800])
        if cohort is not None: self.log.append(f'Every patient table is already restricted to the {len(cohort)} selected patients.')
        self.steps, self.seen, self.checked = [], 0, set()
        self.turns, self.limit, self.started = 0, min(3, MAX_TURNS) if self.compact else MAX_TURNS, time.monotonic()
        self.outcome, self.current, self.kept = None, None, None
        self.probes = {'query': 0, 'sample': 0, 'auto': 0}

    # ---- one model turn ------------------------------------------------------------------------------------------------
    def _turn(self):
        left = self.limit - self.turns
        remaining = MAX_SECONDS - (time.monotonic() - self.started)
        if left <= 0 or remaining < 10: return None, 'out_of_turns' if left <= 0 else 'out_of_time'
        self.turns += 1
        note = f'\n\nReply {self.turns} (at most {self.limit}).' + (' This is your last reply: give your plan now.' if left == 1 else '')
        text, step = models._claude(self.model, self.system, '\n\n'.join(self.log) + note, timeout=max(30, int(min(240, remaining))))
        self.steps.append({**step, 'tier': 'analyst', 'outcome': 'turn'})
        try:
            out = models._json(text)
            if not isinstance(out, dict): raise ValueError('not an object')
        except (ValueError, json.JSONDecodeError):
            self.log.append('Your last reply was not one JSON object. Reply with exactly one JSON object.')
            return {}, None
        self.log.append('Your reply: ' + json.dumps(out)[:2500])
        return out, None

    # ---- probes ----------------------------------------------------------------------------------------------------------
    def query(self, sql, params):
        from ..clinical import ask_context
        from . import governed
        sql = governed.bind_query_periods(sql, self.db, self.cohort)
        params = _used(sql, plain(params))
        try:
            prior = ask_context.completed_query(sql, params, self.cohort)
            columns, rows = prior if prior is not None else store.run(sql, params, self.db)
        except store.RecipeError as exc:
            self.log.append(f'Query failed: {str(exc)[:300]}'); return None
        ask_context.query_result(sql, params, columns, rows, self.cohort)
        self.checked.add(key(sql, params))
        self.log.append(f'Query result: {len(rows)} rows, columns {json.dumps(columns)}; first rows: '
                        + json.dumps([[_cell(v) for v in r] for r in rows[:ROWS_SHOWN]], default=str))
        return columns, rows

    def sample(self, sql, params, statement=None, kind=None, n=SAMPLE_MAX, auto=False):
        from . import read
        from . import governed
        sql = governed.bind_query_periods(sql, self.db, self.cohort)
        params = plain(params)
        try:
            ids = selection(sql, params, self.db)
        except store.RecipeError as exc:
            self.log.append(f'Sample failed: {str(exc)[:300]}'); return None
        from ..clinical import ask_context
        ask_context.remember('document_selection', {'sql':sql, 'params':params, 'total':len(ids), 'sample_ids':ids[:12]}, cohort=self.cohort)
        self.checked.add(key(sql, params))
        n = max(0, min(int(n or SAMPLE_MAX) if str(n).isdigit() else SAMPLE_MAX, SAMPLE_MAX, SEEN_MAX - self.seen, len(ids)))
        picked = [ids[round(i * (len(ids) - 1) / max(1, n - 1))] for i in range(n)] if n > 1 else ids[:n]
        picked = list(dict.fromkeys(picked))
        meta = {}
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            for rid, source, dtype in self.db.execute(f"SELECT record_id, source, document_type FROM document WHERE record_id IN ({','.join('?' * len(chunk))})", chunk):
                meta[rid] = (source, dtype)
        kinds = {}
        for source, dtype in meta.values(): kinds[f'{source}/{dtype}'] = kinds.get(f'{source}/{dtype}', 0) + 1
        texts, clock, lines = store.texts(picked, self.db), store.as_of(self.db), []
        for rid in picked:
            doc = {'record_id': rid, **(texts.get(rid) or {'text': '', 'event_date': None, 'source': None})}
            line = f'- {rid} ({(meta.get(rid) or ("?", "?"))[0]}, {(meta.get(rid) or ("?", "?"))[1]}, {doc.get("event_date")}): "{" ".join(doc["text"].split())[:SNIPPET]}"'
            for label, said in (('kind', read.kind_statement(kind) if kind else None), ('statement', statement)):
                if not said or not doc['text'].strip(): continue
                got = read.judge(said, doc, readers=('system1',), s1_ledger=self.s1_ledger, as_of=clock)
                conf = ((got['attempts'] or [{}])[-1]).get('confidence')
                line += f' | System One on the {label}: {got["label"] or "undecided"}' + (f' ({conf})' if conf is not None else '')
                self.steps.append({'tier': 'analyst', 'outcome': 'probe_sample_judgment', 'usd': sum(a.get('usd', 0.0) for a in got['attempts']), 'tokens': 0})
            lines.append(line)
        self.seen += len(picked)
        self.probes['auto' if auto else 'sample'] += 1
        top = sorted(kinds.items(), key=lambda kv: -kv[1])[:12]
        self.log.append(('Before your plan runs, code sampled its selection. ' if auto else 'Sample: ') + f'the selection holds {len(ids)} documents'
                        + (' by source/type: ' + ', '.join(f'{k} {v}' for k, v in top) if top else '') + '.\n' + ('\n'.join(lines) or '(no documents to show)')
                        + ('\nReply with the same plan to run it over every selected document, or a revised plan.' if auto else ''))
        return ids

    # ---- the plan ---------------------------------------------------------------------------------------------------------
    def plan(self, feedback=None, extra=0):
        """-> recipe, or None with self.outcome {'kind': 'cannot_answer'|'readings'|'no_plan', ...}."""
        if feedback: self.log.append(feedback)
        self.limit = max(self.limit, self.turns + extra) if extra else self.limit
        while True:
            out, stop = self._turn()
            if stop:
                self.outcome = {'kind': 'no_plan', 'reason': stop}
                return None
            if not out: continue
            if out.get('probe') == 'query' and isinstance(out.get('sql'), str):
                self.probes['query'] += 1; self.query(out['sql'], out.get('params')); continue
            if out.get('probe') == 'sample' and isinstance(out.get('sql'), str):
                if self.seen >= SEEN_MAX:
                    self.log.append('You have seen as many documents as one question allows. Plan from what you have.'); continue
                self.sample(out['sql'], out.get('params'), out.get('statement'), out.get('kind'), out.get('n') or SAMPLE_MAX); continue
            if 'keep' in out and self.current is not None:
                self.kept = str(out.get('keep'))[:400]
                return self.current
            if out.get('cannot_answer'):
                self.outcome = {'kind': 'cannot_answer', 'reason': str(out['cannot_answer'])[:400]}
                return None
            if out.get('readings') and not models.NO_READINGS.get() and definitions_settle(self.question) and not getattr(self, 'pushed', False):
                self.pushed = True   # once: a certified definition settles what the readings differ on
                self.log.append('This health system\'s certified definitions (above) settle how this question is read. Apply them and plan; '
                                'return readings only for a difference no certified definition decides.'); continue
            if out.get('readings') and not models.NO_READINGS.get():
                readings = [{'label': str(r.get('label'))[:60], 'question': str(r.get('question'))[:600]} for r in out['readings'][:3]
                            if isinstance(r, dict) and r.get('question')]
                if len(readings) >= 2:
                    self.outcome = {'kind': 'readings', 'readings': readings}
                    return None
                self.log.append('Readings need at least two restated questions.'); continue
            if isinstance(out.get('plan'), dict):
                try:
                    recipe = models.parse_recipe(out['plan'])
                except ValueError as exc:
                    self.log.append(f'That plan is not well formed: {exc}. Reply with a corrected plan.'); continue
                from . import governed
                recipe['sql'] = governed.bind_query_periods(recipe['sql'], self.db, self.cohort)
                params = plain(recipe['params'])
                if not self.compact and key(recipe['sql'], params) not in self.checked:   # never blind: the selection or query is shown first
                    if recipe.get('read'):
                        if self.seen >= SEEN_MAX:
                            self.checked.add(key(recipe['sql'], params))
                        else:
                            self.sample(recipe['sql'], params, recipe['read']['statement'], recipe['read'].get('kind'), SAMPLE_MAX, auto=True)
                            self.current = None; continue
                    else:
                        self.probes['auto'] += 1
                        self.log.append('Before your plan is used, code previewed its query.')
                        if self.query(recipe['sql'], params) is not None:
                            self.current, self.kept = recipe, None
                            return recipe
                        continue
                self.current, self.kept = recipe, None
                return recipe
            self.log.append('Reply with one JSON object: a probe, a plan, cannot_answer or readings.')

    def repair(self, reason):
        self.model = MODEL
        return self.plan(f'Code could not use your plan: {str(reason)[:600]}. Reply with a corrected plan (you may probe first).', extra=REPAIR_TURNS)

    def reconcile(self, ran, disagreement):
        self.model = MODEL
        return self.plan(AFTER % (ran, disagreement), extra=REPAIR_TURNS)

    def usd(self):
        return sum(s.get('usd', 0.0) for s in self.steps)

    def receipt(self):
        return {'model': self.model, 'turns': self.turns, 'probes': dict(self.probes), 'documents_seen': self.seen, 'usd': round(self.usd(), 6),
                'seconds': round(time.monotonic() - self.started, 2), **({'kept_after_review': self.kept} if self.kept else {}),
                **({'outcome': self.outcome} if self.outcome else {})}


# ---- checks after the plan ran -----------------------------------------------------------------------------------------

def cross_check(question, recipe, columns, rows, db, *, author=None):
    """An independent method answers the same question: the recipe writer, without probes, never shown this plan.
    -> {'agree': True|False|None, 'detail', 'steps'}. Two reading plans agree when they select (nearly) the same documents,
    which code compares without reading anything; two structured answers agree when they hold the same numbers."""
    from . import readings
    reviewer = models.SLM if (author or MODEL) == models.LLM else models.LLM
    second, step = models.llm_recipe(question, k=CHECK_K, model=reviewer, examples=[])
    out = {'steps': [{**step, 'tier': 'analyst_check'}], 'agree': None, 'method': 'independent recipe writer (no probes, plan not shown)'}
    if second is None:
        out['detail'] = f"the independent method returned no plan ({step.get('outcome')}: {str(step.get('reason') or '')[:200]})"
        return out
    p2 = plain(second['params'])
    try:
        if recipe.get('read') and second.get('read'):
            a, b = set(selection(recipe['sql'], plain(recipe['params']), db)), set(selection(second['sql'], p2, db))
            share = len(a & b) / len(a | b) if a | b else 1.0
            out['agree'] = share >= AGREE_SHARE
            only = lambda x, y: sorted(x - y)[:8]
            def show(ids):   # each with its opening words, so the review rests on the documents themselves
                if not ids: return 'none'
                got = db.execute(f"SELECT record_id, source, document_type, event_date FROM document WHERE record_id IN ({','.join('?' * len(ids))})", ids).fetchall()
                texts = store.texts([r[0] for r in got[:4]], db)
                return '; '.join(f'{r[0]} ({r[1]}, {r[2]}, {r[3]})' + (f' "{" ".join(texts[r[0]]["text"].split())[:220]}"' if r[0] in texts else '') for r in got)
            out['detail'] = (f'Your selection has {len(a)} documents; the independent method selects {len(b)} with statement "{second["read"]["statement"]}"; '
                             f'{len(a & b)} are in both. Only in yours: {show(only(a, b))}. Only in the independent one: {show(only(b, a))}.')
        elif not recipe.get('read') and not second.get('read'):
            c2, r2 = store.run(second['sql'], _used(second['sql'], p2), db)
            out['agree'] = readings.same(rows, r2, question)
            out['detail'] = f'The independent method computed: {summary(c2, r2)} with SQL: {second["sql"][:1200]}'
        else:
            out['agree'] = False
            out['detail'] = ('The independent method would read documents with statement "' + second['read']['statement'] + '" selected by: ' + second['sql'][:1000]
                             if second.get('read') else 'The independent method answers from structured columns with SQL: ' + second['sql'][:1000])
    except store.RecipeError as exc:
        out['detail'] = f'the independent method\'s plan did not run: {str(exc)[:200]}'
        out['agree'] = None
    return out


ANSWERS = {'yes': 'The result answers exactly the question asked: its measure, population, period and unit.',
           'no': 'The result answers a different, narrower or wider question, or a different measure.'}


def confirms(question, recipe, columns, rows, s1_ledger=None, as_of=None):
    """System One: does this result answer the question as asked? -> (label 'yes'|'no'|None, step)."""
    from ..clinical import system_one
    described = (f'Question: {question}\nComputed by: {recipe.get("sql", "")[:1500]}\n'
                 + (f'Each selected document read against: "{recipe["read"]["statement"]}"' + (f' (only documents that are {recipe["read"]["kind"]})' if recipe['read'].get('kind') else '') + '\n'
                    if recipe.get('read') else '') + summary(columns, rows, limit=8))
    for provider in ('perplexity', 'jev'):
        try:
            got = system_one.choice('Does this computed result answer the question as asked?', ANSWERS, [{'id': 'result', 'text': described, 'date': as_of}],
                                    as_of=as_of or time.strftime('%Y-%m-%d'), provider=provider, ledger=s1_ledger)
        except Exception:
            continue
        label = got.get('label'); p = float((got.get('probabilities') or {}).get(label, 0.0)) if label else 0.0
        step = {'tier': 'analyst', 'outcome': 'system_one_answer_check', 'label': label, 'confidence': round(p, 4), 'model': provider,
                'usd': got.get('cost_usd') or 0.0, 'tokens': 0}
        if label in ANSWERS and p >= models.S1_THRESHOLD: return label, step
    return None, {'tier': 'analyst', 'outcome': 'system_one_answer_check', 'label': None, 'usd': 0.0, 'tokens': 0}


def one_number(question):
    """Does the question ask for one number (how many, what share or rate, how much), with no breakdown or list?"""
    import re
    q = ' '.join(str(question).lower().split())
    return bool(re.search(r'\b(how many|how much|what (?:share|percent|percentage|proportion|fraction|rate|number|total)|what is the (?:share|rate|total|number|percent))\b', q)) \
        and not re.search(r'\b(by|per|each|which|list|for every|broken down|breakdown|top \d+)\b', q)


def shaped(question, recipe):
    """A structured plan whose answer is one number returns only that column (code wraps its SQL), so the answer, and the
    recipe saved from it, carry no neighbouring figures. -> (recipe, problem or None)."""
    answer = recipe.get('answer') or {}
    if asks_documents(question) and not recipe.get('read'):
        return recipe, ('The question asks what documents say: answer it with a reading plan that reads them. Structured columns may '
                        'narrow which documents are selected; they never replace reading.')
    if recipe.get('read'):
        import re
        ranked = re.search(r'\b(?:which|what)\b[^?]{1,100}\b(?:most |(?:highest|greatest) (?:number|count) of )(?:distinct |unique )?(?:patients?|members?|notes?|documents?)\b', question, re.I)
        if ranked and not recipe['read'].get('group'):
            return recipe, 'Return the leading group and its count. Select the group column alongside record_id and patient_id, then give read.group with column, unit patients or documents, and rank highest.'
        if recipe['read'].get('group'):
            return {**recipe,'answer':{'shape':'table'}}, None
        column = answer.get('column')
        if one_number(question) and recipe['read'].get('mode') == 'list':
            return recipe, 'The question asks for one number; use mode "count" (documents_stating or patients_stating), not a list.'
        if column and column not in ('documents_stating', 'patients_stating', 'documents_read'):
            return recipe, 'For a reading plan the answer column is documents_stating or patients_stating.'
        return recipe, None
    # A model may call a lab value a number even when the person explicitly
    # requested its date or units alongside it. Preserve the complete SQL result.
    import re
    if re.search(r'\b(?:and|along with|together with|including|plus)\s+(?:on\s+)?(?:what date|when|which date|(?:its |the |their )?(?:dates?|units?|times?))\b', question, re.I):
        return {**recipe, 'answer':{'shape':'table'}}, None
    if answer.get('shape') == 'number' or one_number(question):
        column = answer.get('column')
        if not column:
            return recipe, None   # checked after it runs: one row with one number needs no name
        if '"' in column: return recipe, 'The answer column name may not contain a double quote.'
        inner = recipe["sql"].strip().removesuffix(";").rstrip()
        return {**recipe, 'sql': f'SELECT result."{column}" FROM ({inner}) AS result', 'answer': {'shape': 'number', 'column': column}}, None
    return recipe, None


def shape_problem(question, recipe, columns, rows):
    """After it ran: a one-number question answered with several rows, or with several numbers and no answer column named."""
    if recipe.get('read') or not one_number(question): return None
    nums = [v for v in (rows[0] if rows else []) if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if len(rows or []) > 1:
        return f'The question asks for one number but the result has {len(rows)} rows. Return one row, or explain with readings if it truly asks for a breakdown.'
    if rows and not nums:
        return 'The question asks for one number but the result has no numeric value.'
    if len(nums) > 1:
        return (f'The question asks for one number but the result has {len(nums)} numbers ({", ".join(columns)}). Name the answer column in '
                '"answer": {"shape": "number", "column": "..."}; code returns only that column.')
    return None
