"""Batch learning: many generated healthcare questions through the tiers, so that question shapes are learned
(bottled) and the questions the stack cannot answer are listed.

    python -m clinical_core.agere.tiered.curriculum generate 500      # small model writes questions from table and column names only
    python -m clinical_core.agere.tiered.curriculum run               # every question through all tiers; resumable; stops on a usage limit
    python -m clinical_core.agere.tiered.curriculum confirm           # second model writes its own query for each new recipe; equal result = confirmed
    python -m clinical_core.agere.tiered.curriculum merge             # confirmed recipes enter the main store as provisional, for the promotion gate
    python -m clinical_core.agere.tiered.curriculum report

The run uses its own bottle store, ledger and System One ledger under artifacts/agere-tiered-core/curriculum/, so it
never writes to the stores the app and the evals use. A frontier-written recipe is only ever provisional here. It is
confirmed when a different model, asked the same question on its own, writes a query that returns the same rows;
anything else stays unconfirmed and is never merged. No model sees data rows when writing questions.
"""
import json
import os
import shutil
import sys
import time
from contextlib import closing
from collections import Counter
from pathlib import Path

from . import bottles as bottle_store, evaluate, ledger as ledger_store, models, recipes, router, store

HOME = Path('artifacts/agere-tiered-core/curriculum')
QUESTIONS, BOTTLES, LEDGER, S1 = HOME / 'questions.jsonl', HOME / 'bottles.sqlite3', HOME / 'ledger.sqlite3', HOME / 'system-one-ledger.sqlite3'
RUN = 'curriculum'
BATCH = 25
ROLES = ('care manager', 'medical director', 'quality lead', 'value-based contract lead', 'finance lead', 'population health analyst',
         'pharmacy lead', 'access and scheduling manager', 'utilization management nurse', 'health plan account manager')
TOPICS = ('emergency visits, admissions and observation stays', 'readmissions and length of stay', 'medication fills by drug class and patients on therapy',
          'claims, billed, allowed and paid amounts, denials by payer', 'enrollment, member months and payers', 'appointments, no-shows and cancellations',
          'conditions and how many patients have them', 'deaths', 'immunizations, wellness visits and cancer screening', 'social needs and smoking status',
          'what scanned radiology reports, consult notes and letters say', 'what HIE discharge summaries and ED summaries give for one patient',
          'facts and therapy changes already extracted from notes', 'encounters and visits by type and organization', 'patients by sex, coverage type and age',
          # added 2026-11-14: tables and shapes the saved recipes barely cover (latest labs, visits, prescriptions, allergies, clinicians, organizations)
          'latest lab and vital values: how many patients have a latest HbA1c, eGFR, LDL, blood pressure or potassium above or below a stated threshold',
          'outpatient visits by type, by month and by organization, and patients with no visit in a year',
          'prescriptions ordered versus filled: fill status, days supply, refills and ordering organization',
          'allergies on record and how many patients have each',
          'clinicians and organizations: patients, visits, stays or appointments per clinician or per organization',
          'patients who have two things at once: a condition and a medication class, a condition and an ED visit, two conditions, a condition and a social need',
          'month by month trends across one year for visits, fills, claims, appointments or stays',
          'care gaps: patients with a condition who have no fill of a stated drug class, no wellness visit, no immunization or no screening in a year',
          'time between events: days from discharge to the next visit, days between fills, length of stay, lead time of appointments',
          'cost and utilisation per patient or per member month by payer, coverage type or condition',
          'high-need patients: counts of patients with three or more ED visits, two or more stays, or five or more chronic conditions in a year',
          'enrollment churn: members gained and lost by month, continuous enrollment through a year, coverage gaps',
          # added 2026-11-14 (evening): what drives a return beyond follow-up, and the tables the three agent prototypes read
          'where hospital stays discharge patients to (home, home health, skilled nursing, rehabilitation) from the admission-discharge feed, and what happens next',
          'emergency arrivals within 30 days of a hospital discharge: how many, admitted or sent home, by condition and by days since discharge',
          'social risk from the outside vendor: isolation, transport, housing, financial stress, food access and health literacy across patients, payers and conditions',
          'neighbourhood vulnerability (SVI) of patients against utilisation, readmission and missed appointments',
          'chronic disease burden: patients by number of chronic conditions, serious conditions, and admissions per patient in a year',
          'what is on record in the first days after a hospital discharge: fills, visits, telephone contacts and appointments booked',
          'patients living alone or needing an interpreter against visits, admissions and missed appointments',
          'deaths after a hospital stay: within 30, 90 and 180 days, by condition, age band and discharge destination')
GENERATE = '''Write %d different questions that a %s at a health system or health plan would type into an analytics tool.
Topic for this batch: %s.
Each question must be answerable from the tables below with one count, one table, or by reading a bounded set of
documents (always narrowed by a patient, or by a document type and one month). Vary the wording and the shape:
counts, breakdowns, top-N, rates, comparisons of two filters, distinct patients versus events. Use calendar years
2027 to 2029 or months such as 2029-03, and only these vocabulary values where a value is needed.
Do not ask why, do not ask for advice, forecasts or statistical modelling, and do not invent patient identifiers.
Return exactly one JSON object: {"questions": ["...", "..."]}

Tables and columns (names only):
%s

Vocabulary:
conditions: %s
drug classes: %s
scanned document types: %s'''


def _keys():
    os.environ.pop('ANTHROPIC_API_KEY', None)
    from clinical_core.agere.providers import load_keys as keys
    keys(); os.environ.pop('ANTHROPIC_API_KEY', None)


def _preload():
    """Import everything the run touches now, so later edits to the source on disk cannot change a run in progress."""
    from . import followup, narrative, read, split  # noqa: F401
    from ..clinical import system_one  # noqa: F401


def _norm(text):
    return ' '.join(str(text).lower().strip().rstrip('?.').split())


def _load():
    return [json.loads(line) for line in QUESTIONS.read_text().splitlines() if line.strip()] if QUESTIONS.exists() else []


def generate(n):
    """The small model writes questions from names and vocabulary only. Appends to questions.jsonl; duplicates dropped."""
    HOME.mkdir(parents=True, exist_ok=True)
    db = store.connect()
    def vocab(sql):
        try:
            return ', '.join(str(r[0]) for r in db.execute(sql))
        except Exception:  # a layer without that table simply offers no values for it
            return ''
    schema, conditions = store.schema_text(db), vocab("SELECT DISTINCT concept FROM concept_patient WHERE kind = 'condition' ORDER BY 1")
    classes = vocab('SELECT drug_class FROM fill WHERE drug_class IS NOT NULL GROUP BY 1 ORDER BY COUNT(*) DESC LIMIT 30')
    types = vocab('SELECT DISTINCT document_type FROM scanned_document WHERE readable = 1 ORDER BY 1')
    have, seen, usd, batch = _load(), None, 0.0, 0
    seen = {_norm(q['question']) for q in have}
    with open(QUESTIONS, 'a') as out:
        while len(seen) - len(have) < n and batch < 4 * (n // BATCH + 1):
            role, topic = ROLES[(len(have) // BATCH + batch) % len(ROLES)], TOPICS[(len(have) // BATCH + batch) % len(TOPICS)]
            batch += 1
            text, step = models._claude(models.SLM, 'You write realistic analytics questions. You never state data values you were not given.',
                                        GENERATE % (BATCH, role, topic, schema, conditions, classes, types))
            usd += step['usd']
            try:
                found = models._json(text).get('questions') or []
            except ValueError:
                continue
            for q in found:
                q = ' '.join(str(q).split())
                if 12 <= len(q) <= 300 and _norm(q) not in seen:
                    seen.add(_norm(q))
                    out.write(json.dumps({'id': f'Q{len(seen):05d}', 'question': q, 'role': role, 'topic': topic}) + '\n'); out.flush()
            print(f'batch {batch}: {len(seen) - len(have)} new questions, ${usd:.4f}', flush=True)
    return {'new': len(seen) - len(have), 'total': len(seen), 'usd': round(usd, 4)}


def library(paths):
    """Add questions from question-library files (JSON holding {"id", "question"} entries at any depth) to the run's
    question list. Text only: nothing else in the file is used, and a question already listed is not added twice."""
    HOME.mkdir(parents=True, exist_ok=True)
    have = {_norm(q['question']) for q in _load()}
    added = []
    def walk(node, topic):
        if isinstance(node, dict):
            if isinstance(node.get('question'), str) and node.get('id'):
                text = ' '.join(node['question'].split())
                if len(text) >= 12 and _norm(text) not in have:
                    have.add(_norm(text)); added.append({'id': f"LIB-{node['id']}", 'question': text, 'role': 'research question library', 'topic': topic})
            for value in node.values(): walk(value, node.get('title') if isinstance(node.get('title'), str) else topic)
        elif isinstance(node, list):
            for value in node: walk(value, topic)
    for path in paths: walk(json.loads(Path(path).read_text()), Path(path).stem)
    with QUESTIONS.open('a') as out:
        for q in added: out.write(json.dumps(q) + '\n')
    return {'added': len(added), 'total': len(_load())}


def run(limit=None):
    """Every not-yet-run question through all tiers. New frontier recipes are bottled as provisional in the run's own
    store. Stops cleanly on a usage limit; run again to continue."""
    _keys(); _preload()
    HOME.mkdir(parents=True, exist_ok=True)
    if not BOTTLES.exists() and Path(bottle_store.DEFAULT).exists(): shutil.copyfile(bottle_store.DEFAULT, BOTTLES)  # start from what is already learned
    bottles, led = bottle_store.Bottles(BOTTLES), ledger_store.Ledger(LEDGER)
    done = {r['eval_id'] for r in led.rows(RUN)}
    todo = [q for q in _load() if q['id'] not in done][:limit]
    print(f'{len(done)} already run, {len(todo)} to run', flush=True)
    for n, q in enumerate(todo, 1):
        try:
            outcome = router.answer(q['question'], bottles=bottles, bottle_new=True, s1_ledger=str(S1))
        except Exception as exc:
            if 'limit' in str(exc).lower():
                print(f'stopped on a usage limit after {n - 1} questions: {str(exc)[:160]}', flush=True)
                break
            outcome = {'status': 'error', 'final_tier': None, 'steps': [], 'seconds': 0.0, 'validation': None, 'recipe': None, 'rows': None,
                       'missing': f'{type(exc).__name__}: {str(exc)[:200]}'}
        led.write(RUN, q['question'], outcome, eval_id=q['id'], config={'role': q.get('role'), 'topic': q.get('topic'), 'bottled': outcome.get('bottled'),
                                                                        'missing': str(outcome.get('missing'))[:300] if outcome.get('missing') else None})
        usd = sum(s.get('usd', 0.0) for s in outcome['steps'])
        print(f"{n}/{len(todo)} {q['id']} {str(outcome['final_tier']):8} {outcome['status']:10} ${usd:.4f} {outcome['seconds']:5.1f}s | {q['question'][:110]}", flush=True)
    return report()


SUBSET_SHARES = (0.5, 0.5, 0.1, 0.02)  # shares of patients; two different halves, a tenth and a fiftieth


def patient_subsets(seed, db=None):
    """Code only. Repeatable random subsets of the patients, for testing whether two queries agree beyond the full data.
    Two queries that mean different things can return the same rows on one database; they rarely do on several."""
    import hashlib, random
    own = db is None
    db = db or store.connect()
    try:
        try:
            everyone = sorted(r[0] for r in db.execute('SELECT patient_id FROM main.patient'))
        except Exception:
            return []  # no patient table to take subsets of: the subset test does not apply to this database
        if not everyone: return []
    finally:
        if own: db.close()
    out = []
    for n, share in enumerate(SUBSET_SHARES):
        rng = random.Random(int(hashlib.sha256(f'{seed}|{n}'.encode()).hexdigest()[:12], 16))
        out.append(rng.sample(everyone, max(1, int(len(everyone) * share))))
    return out


def agree_on_subsets(first_sql, first_params, second_sql, second_params, seed):
    """-> (all subsets agree, [per-subset detail]). Each query runs unchanged inside each subset of patients."""
    detail = []
    for cohort in patient_subsets(seed):
        db = store.connect(cohort)
        try:
            first, second = store.run(first_sql,first_params,db),store.run(second_sql,second_params,db)
            a,b = evaluate.paired_query_evidence(first,first_sql,first_params,second,second_sql,second_params)
            same = Counter(a)==Counter(b)
        except store.RecipeError as exc:
            same = False; a = b = []
            detail.append({'patients': len(cohort), 'same': False, 'error': str(exc)[:120]}); continue
        finally:
            db.close()
        detail.append({'patients': len(cohort), 'same': same, 'rows': [len(a), len(b)]})
    return all(d['same'] for d in detail), detail


def audit(limit=None):
    """Measure the promotion test itself. For each promoted recipe that a second model once confirmed, a second model
    writes a fresh query; where the two agree on the full data, do they still agree on subsets of patients? Changes no
    recipe's status. -> counts, and a report file."""
    _keys(); _preload()
    bottles, db, out, lines = bottle_store.Bottles(), store.connect(), Counter(), []
    todo = [b for b in bottles.full() if b['status'] == 'promoted' and not b.get('read') and (b.get('provenance') or {}).get('question')][:limit]
    for bottle in todo:
        question = bottle['provenance']['question']
        author = bottle['provenance'].get('model')
        reviewer = next((model for model in (models.SLM,models.LLM) if model!=author),None)
        if reviewer is None:
            out['independent reviewer unavailable'] += 1
            continue
        try:
            hit = bottles.match(question, statuses=('promoted',))
            if not hit or hit[0]['id'] != bottle['id']: out['question no longer selects this recipe'] += 1; continue
            first = store.run(bottle['sql'], hit[1], db)[1]
            second, step = models.llm_recipe(question, model=reviewer, examples=[])
            if step.get('model')!=reviewer:
                out['independent reviewer identity unavailable'] += 1
                continue
            if second is None or second.get('read'): out['second model wrote no query'] += 1; continue
            params = {k: (int(v['value']) if v.get('type') == 'int' else str(v.get('value'))) for k, v in second['params'].items()}
            rows = store.run(second['sql'], params, db)[1]
            if not (evaluate.correct(first, rows) and evaluate.correct(rows, first)):
                out['differ on the full data'] += 1
                lines.append(f"{bottle['id']} DIFFER ON FULL DATA | {question}\n   saved ({len(first)} rows, first {str(first[:2])[:160]}):  {bottle['sql'][:300]}\n"
                             f"   second ({len(rows)} rows, first {str(rows[:2])[:160]}): {second['sql'][:300]}")
                continue
            ok, detail = agree_on_subsets(bottle['sql'], hit[1], second['sql'], params, question)
            out['agree on the full data and every subset' if ok else 'agree on the full data, differ on a subset'] += 1
            if not ok: lines.append(f"{bottle['id']} | {question} | {[d for d in detail if not d['same']][:2]}\n   saved:  {bottle['sql'][:300]}\n   second: {second['sql'][:300]}")
        except Exception as exc:
            if 'limit' in str(exc).lower(): print('stopped on a usage limit', flush=True); break
            out[f'error: {type(exc).__name__}'] += 1
        print(f"{sum(out.values())}/{len(todo)} {dict(out)}", flush=True)
    HOME.mkdir(parents=True, exist_ok=True)
    (HOME / f"gate-audit-{time.strftime('%Y%m%d-%H%M%S')}.txt").write_text(json.dumps(dict(out), indent=1) + '\n\n' + '\n\n'.join(lines) + '\n')
    return dict(out)


def _independent_review(reviewer, bottle, question, first, bindings, db):
    second, step = models.llm_recipe(question, model=reviewer, examples=[])
    usd = step.get('usd') or 0.0
    if step.get('model') != reviewer:
        return 'unconfirmed: reviewer identity unavailable', None, usd
    if second is None:
        return 'unconfirmed: the second model wrote no query', None, usd
    params = {k: (int(v['value']) if v.get('type') == 'int' else str(v.get('value')))
              for k, v in second['params'].items()}
    actual = store.run(second['sql'], params, db)
    a, b = evaluate.paired_query_evidence(first, bottle['sql'], bindings, actual, second['sql'], params)
    evidence = {'sql':second['sql'], 'params':params, 'read':second.get('read')}
    if not a:
        return 'unconfirmed: empty source result', evidence, usd
    if bottle['read'] != second.get('read') or (bottle['read'] and bindings != params) or Counter(a) != Counter(b):
        return 'unconfirmed: the second query returned different rows', evidence, usd
    if os.environ.get('AGERE_TIERED_GATE_SUBSETS', 'on') == 'on':
        held, evidence['subsets'] = agree_on_subsets(bottle['sql'], bindings, second['sql'], params, question)
        if not held:
            return 'unconfirmed: queries differ on a patient subset', evidence, usd
    if (bottle.get('provenance') or {}).get('structured_workflow') and not bottle['read']:
        from . import upkeep
        if upkeep.equivalence_enabled():
            changed = upkeep.bounded(bottle['sql'], bottle['params'], bindings, second['sql'], {'second_params':params})
            evidence['changed_input_check'] = changed
            if changed['verdict'].startswith('differ'):
                return 'unconfirmed: queries differ on changed inputs or missing values', evidence, usd
    return 'confirmed', evidence, usd


def confirm(limit=None, main=False, only=None):
    """An independent author reproduces the teaching result before changed-scope promotion tests."""
    _keys()
    _preload()
    out = Counter()
    library = bottle_store.Bottles(None if main else BOTTLES)
    with closing(library.db), closing(store.connect()) as db:
        candidates = [b for b in library.full() if b['status']=='provisional' and (only is None or b['id'] in only)]
        for bottle in candidates[:limit]:
            prov = bottle['provenance']
            question, author = prov.get('question'), prov.get('model')
            key = bottle['review_key']
            if not author or not question or (prov.get('second_model') or {}).get('recipe_sha256') == key:
                continue
            reviewers = list(dict.fromkeys(model for model in (models.SLM, models.LLM) if model != author))
            if not prov.get('structured_workflow'):
                reviewers = reviewers[:1]
            if not reviewers:
                continue
            hit = library.match(question, statuses=('provisional',))
            if not hit or hit[0]['id'] != bottle['id']:
                continue
            try:
                first = store.run(bottle['sql'], hit[1], db)
            except store.RecipeError:
                out['invalid_teaching_sql'] += 1
                continue
            from . import linked_lifecycle_review
            workflow = prov.get('structured_workflow')
            if workflow in linked_lifecycle_review.KINDS:
                review = linked_lifecycle_review.check(workflow,hit[1],first)
                accepted = bool(review and library.record_linked_source_review(bottle['id'],key,review))
                out['confirmed' if accepted else 'source audit mismatch'] += 1
                continue
            attempts, second_query = [], None
            for reviewer in reviewers:
                try:
                    verdict, second_query, usd = _independent_review(reviewer,bottle,question,first,hit[1],db)
                except Exception as exc:
                    if models.is_limit(exc):
                        print('stopped on a usage limit', flush=True)
                        return dict(out)
                    verdict, second_query, usd = f'unconfirmed: {type(exc).__name__}', None, 0.0
                attempts.append({'model':reviewer,'verdict':verdict,'usd':usd,'query':second_query})
                if verdict == 'confirmed':
                    break
            record = {'model':reviewer,'verdict':verdict,'usd':sum(a['usd'] for a in attempts),'attempts':attempts}
            if not library.record_review(bottle['id'],key,record,second_query):
                out['changed_while_reviewing'] += 1
                continue
            if verdict == 'confirmed' and not main:
                library.set_status(bottle['id'],'confirmed','Independent query reproduced the source result.',
                                   expected_key=key,expected_status='provisional')
            out[verdict.split(':')[0]] += 1
            print(f"{bottle['id']} {verdict} | {bottle['template'][:110]}", flush=True)
    return dict(out)


def merge():
    """Confirmed recipes are copied into the main store as provisional (they answer nothing there until the promotion gate passes)."""
    source, main, out = bottle_store.Bottles(BOTTLES), bottle_store.Bottles(), Counter()
    for b in source.full():
        if b['status'] != 'confirmed': continue
        prov = b.get('provenance') or {}
        recipe = {'sql': b['sql'], 'params': {n: {**p, 'value': None} for n, p in b['params'].items()}, 'grain': b.get('grain') or [], 'question_template': b['template'], 'read':b.get('read')}
        hit = source.match(prov.get('question', ''), statuses=('confirmed',))
        if not hit: out['skipped: original question no longer matches'] += 1; continue
        if hit[0]['id'] != b['id']: out['skipped: the question matches another saved recipe first'] += 1; continue   # its slots are not this recipe's slots
        for name, value in hit[1].items(): recipe['params'][name]['value'] = value
        bid, why = main.add(prov['question'], recipe, b.get('validation') or {}, {**prov, 'from': 'curriculum', 'confirmed_by_second_model': True})
        out['merged as provisional' if bid else f'skipped: {why}'] += 1
    return dict(out)


def report():
    led, bottles = ledger_store.Ledger(LEDGER), bottle_store.Bottles(BOTTLES) if BOTTLES.exists() else None
    rows = led.rows(RUN)
    if not rows: return 'no questions run yet'
    declined = [r for r in rows if r['status'] != 'answered']
    lines = [f'CURRICULUM  questions run: {len(rows)} of {len(_load())} generated',
             f"answered: {sum(r['status'] == 'answered' for r in rows)}; not answered: {len(declined)}",
             f"answering tier: {dict(Counter(str(r['final_tier']) for r in rows if r['status'] == 'answered'))}",
             f"cost: ${sum(r['usd'] for r in rows):.2f} total, ${sum(r['usd'] for r in rows) / len(rows):.4f} per question; mean {sum(r['seconds'] for r in rows) / len(rows):.1f}s",
             'answered here is not checked for correctness: there are no reference answers for generated questions.']
    if bottles: lines.append(f"recipes in the run's store: {dict(Counter(b['status'] for b in bottles.all()))}")
    by_topic = Counter(json.loads(r['config_json'] or '{}').get('topic') for r in declined)
    if declined: lines += ['not answered, by topic:'] + [f'  {n:4d}  {t}' for t, n in by_topic.most_common()]
    reasons = Counter(' '.join(str(json.loads(r['config_json'] or '{}').get('missing') or r['status']).split())[:90] for r in declined)
    if declined: lines += ['most common reasons:'] + [f'  {n:4d}  {t}' for t, n in reasons.most_common(12)]
    text = '\n'.join(lines)
    (HOME / 'report.txt').write_text(text + '\n')
    return text


def main(argv):
    command = argv[0] if argv else 'report'
    number = int(argv[1]) if len(argv) > 1 and argv[1].isdigit() else None
    if command == 'generate':
        os.environ.pop('ANTHROPIC_API_KEY', None)
        print(json.dumps(generate(number or 100)))
    elif command == 'library': print(json.dumps(library(argv[1:])))
    elif command == 'run': print('\n' + run(number))
    elif command == 'confirm': print(json.dumps(confirm(number)))
    elif command == 'audit': print(json.dumps(audit(number)))
    elif command == 'merge': print(json.dumps(merge()))
    else: print(report())


if __name__ == '__main__':
    main(sys.argv[1:])
