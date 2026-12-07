"""The router: code plus Tier 2. A question starts at Tier 0 and climbs one rung only when the current rung
does not apply, is not confident, or its output fails deterministic validation. Every escalation is recorded
with its reason. The frontier model is the last rung; its answer is returned even when validation fails,
labelled partial with the failed checks."""
import re
import time

from . import bottles as bottle_store, governed, knowledge, models, read as reader, recipes, store

ALL_TIERS = ('bottles', 'recipes', 'system1', 'slm', 'near', 'llm')
TOKEN_CEILING = 60000
# The small-model rung (System One picks a built-in recipe, the small model fills its values) is off by default from 2026-11-17
# (Mike approved after the trials): on proof_v13 it answered 20 questions and 19 were wrong, no System One cut-off separated
# them, and on proof_v14 it answered none. Every one of those wrong answers filled a structured-data recipe; on the development
# sets it fills document-reading recipes correctly (D04, D05, D06, D10), so it stays on for those. AGERE_TIERED_SLM_RUNG=on
# restores it for every recipe, so it can be retested.
import os as _os
SLM_RUNG = _os.environ.get('AGERE_TIERED_SLM_RUNG', 'off') == 'on'


def answer(question, ask_first=False, **kw):
    """-> {'status','final_tier','columns','rows','recipe','validation','steps','seconds','escalations'}.

    A question with two plain readings is answered each way: readings found by rule (readings.py) before any model, or
    readings the frontier model returns when the question is unclear in a way no governed definition settles. When the
    readings agree the answer is given once; when they differ the status is 'needs_choice' with each reading's answer under
    'readings', and the person is asked. Nothing is guessed."""
    from . import models, readings
    from . import analyst
    # a reading the person chose is answered as worded; a certified customer definition settles the reading (scale_v2 W01)
    two = None if models.NO_READINGS.get() or analyst.definitions_settle(question) else readings.detect(question)
    if two:
        if ask_first and readings.voi_enabled():   # candidate: compute the readings first; ask only if they differ enough to matter
            out = _each_reading(question, two, kw)
            return _clarification(question, two, prior=out) if out['status'] == 'needs_choice' else out
        return _clarification(question, two) if ask_first else _each_reading(question, two, kw)
    out = _ladder(question, **kw)
    if out['status'] == 'needs_readings':   # the frontier model found readings the rules do not know
        two = {'rule': 'model', 'ask': 'This question can be read more than one way. Which do you mean?',
               'readings': [{'id': f'reading{i + 1}', 'label': r['label'], 'question': r['question'], 'meaning': r['question']}
                            for i, r in enumerate(out['readings'])]}
        return _clarification(question, two, prior=out) if ask_first else _each_reading(question, two, kw, prior=out)
    return out


def _clarification(question, two, prior=None):
    """With a person in the conversation (ask_first), an unclear question is put back to them before anything is computed:
    each reading is an option, and they may type what they mean instead. -> status 'needs_clarification'."""
    return {'status': 'needs_clarification', 'final_tier': 'clarify', 'recipe': None, 'columns': None, 'rows': None, 'validation': None,
            'steps': (prior or {}).get('steps', []), 'escalations': (prior or {}).get('escalations', []), 'seconds': (prior or {}).get('seconds', 0.0),
            'ask': two['ask'], 'rule': two['rule'], 'readings': two['readings']}


def _each_reading(question, two, kw, prior=None):
    from . import models, readings
    started = time.monotonic()
    token = models.NO_READINGS.set(True)   # each reading is answered as asked, never split again
    try:
        outs = [(r, _ladder(r['question'], **kw)) for r in two['readings']]
    finally:
        models.NO_READINGS.reset(token)
    steps = (prior['steps'] if prior else []) + [{**s, 'reading': r['id']} for r, o in outs for s in o['steps']]
    escalations = (prior['escalations'] if prior else []) + [e for _, o in outs for e in o['escalations']]
    seconds = round(time.monotonic() - started + (prior['seconds'] if prior else 0.0), 2)
    answered = [(r, o) for r, o in outs if o['status'] == 'answered']
    if len(answered) == len(outs) and all(readings.same(_asked(answered[0][1], question), _asked(o, question), question) for _, o in answered[1:]):
        r, o = answered[0]
        return {**o, 'steps': steps, 'escalations': escalations, 'seconds': seconds,
                'readings_checked': {'rule': two['rule'], 'agree': True, 'readings': [x['label'] for x in two['readings']]}}
    if len(answered) == 1:   # one reading could not be answered: the other is given, and says which reading it is
        r, o = answered[0]
        return {**o, 'steps': steps, 'escalations': escalations, 'seconds': seconds,
                'readings_checked': {'rule': two['rule'], 'agree': None, 'answered_as': r['label'], 'question': r['question']}}
    if not answered:
        o = outs[0][1]
        return {**o, 'steps': steps, 'escalations': escalations, 'seconds': seconds}
    if readings.voi_enabled() and len(answered) == len(outs):   # candidate, off by default: ask only when the readings differ enough to matter
        v = readings.value_of_asking([o['rows'] for _, o in outs])
        if not v['ask']:
            r, o = outs[v['assume']]
            return {**o, 'steps': steps, 'escalations': escalations, 'seconds': seconds,
                    'readings_checked': {'rule': two['rule'], 'agree': False, 'answered_as': r['label'], 'question': r['question'], 'voi': v,
                                         'others': [{'label': x['label'], 'rows': (p['rows'] or [])[:5]} for x, p in outs if x is not r]}}
    return {'status': 'needs_choice', 'final_tier': 'readings', 'recipe': None, 'columns': None, 'rows': None, 'validation': None,
            'steps': steps, 'escalations': escalations, 'seconds': seconds, 'ask': two['ask'], 'rule': two['rule'],
            'readings': [{**r, 'status': o['status'], 'final_tier': o['final_tier'], 'columns': o['columns'], 'rows': o['rows'],
                          'recipe': o['recipe'], 'validation': o['validation']} for r, o in outs]}


def _asked(outcome, question):
    """The rows two readings are compared on: for a document count, only the figure the question asks for (patients or
    documents stating it), never how many documents each reading happened to read (scale_v1 S05: both readings gave 7
    patients and were shown as disagreeing because one read 15 documents and the other 9)."""
    columns, rows = outcome.get('columns') or [], outcome.get('rows') or []
    if 'documents_stating' in columns and len(rows) == 1:
        col = 'patients_stating' if 'patients_stating' in columns and re.search(r'\bpatients?\b|\bmembers?\b|\bpeople\b', question, re.I) else 'documents_stating'
        return [[rows[0][columns.index(col)]]]
    return rows


def _llm_params(recipe):
    """A frontier recipe's parameters as typed values, or None when they are not well formed (a missing value, a non-number int)."""
    try:
        return {k: (int(v['value']) if v.get('type') == 'int' else str(v['value'])) for k, v in (recipe.get('params') or {}).items()}
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def _ladder(question, *, tiers=ALL_TIERS, bottles=None, bottle_new=False, token_ceiling=TOKEN_CEILING, s1_ledger=None,
            bottle_statuses=('promoted',), readers=reader.READERS, cohort=None, candidate_review_keys=None):
    """One question up the ladder."""
    started = time.monotonic()
    steps, escalations = [], []
    db = store.connect(cohort)        # recipes execute here: inside the cohort when one is given
    lookup = store.connect() if cohort is not None else db  # vocabularies and identifiers are looked up in the whole layer
    def spent(): return sum(s.get('tokens', 0) for s in steps)
    def done(status, tier, recipe=None, columns=None, rows=None, validation=None, **extra):
        db.close()
        if lookup is not db: lookup.close()
        if evidence: extra = {**extra, 'documents': evidence['documents']}
        clinical = knowledge.cited(question)   # the cited clinical definitions this question used, shown with the answer
        if clinical: extra = {**extra, 'clinical_sources': clinical}
        return {'status': status, 'final_tier': tier, 'recipe': recipe, 'columns': columns, 'rows': rows, 'validation': validation,
                'steps': steps, 'escalations': escalations, 'seconds': round(time.monotonic() - started, 2), **extra}
    evidence = {}
    def attempt(tier, sql, params, grain=None, total=None, read=None, *, compiled=None, nullable=()):
        """Execute and validate one proposal. -> (columns, rows, validation) or None with the escalation recorded."""
        t0 = time.monotonic()
        try:
            if tier in ('llm', 'analyst'):
                narrowed = recipes.narrowed_vocabulary(question, params, lookup)
                if narrowed: raise store.RecipeError(narrowed)
            if tier != 'recipes' and not compiled:   # compiled plans use the native result validation below
                unknown = recipes.unknown_filter_values(sql, params, lookup)
                if unknown: raise store.RecipeError(unknown)
                whole = recipes.needs_whole_stays(question, sql)
                if whole: raise store.RecipeError(whole)
                broken = governed.check(question, sql, params)   # a reading the governed definitions rule out never answers
                if broken: raise store.RecipeError(' '.join(broken))
                clinical = knowledge.check(question, sql, params)   # an enforced clinical definition the query contradicts
                if clinical: raise store.RecipeError(' '.join(clinical))
            if compiled:
                checks = governed.check(question, sql, params)
                if checks and checks[0].startswith('Customer definition'):
                    raise store.RecipeError(checks[0])
            if read:
                columns, rows, validation, read_steps, evidence['documents'] = reader.execute(
                    question, sql, params, read, db, readers=readers, s1_ledger=s1_ledger, scale=reader.SCALE if tier == 'analyst' else None)
                steps.extend(read_steps)
            else:
                from ..clinical import ask_context
                prior = ask_context.completed_query(sql, params, cohort)
                columns, rows = prior if prior is not None else store.run(sql, params, db)
        except store.RecipeError as exc:
            steps.append({'tier': tier, 'outcome': 'execution_error', 'reason': str(exc)[:200], 'tokens': 0, 'usd': 0.0})
            escalations.append({'from': tier, 'reason': 'execution error: ' + str(exc)[:160]})
            return None
        if not read: validation = recipes.validate(question, sql, params, columns, rows, grain=grain, total=total, db=db, nullable=nullable)
        steps.append({'tier': tier, 'outcome': 'validated' if validation['ok'] else 'validation_failed', 'tokens': 0, 'usd': 0.0,
                      'seconds': round(time.monotonic() - t0, 3)})
        if not validation['ok']:
            escalations.append({'from': tier, 'reason': 'validation failed: ' + ', '.join(c['name'] for c in validation['checks'] if not c['ok'])})
            return columns, rows, validation, False
        return columns, rows, validation, True

    if 'recipes' in tiers and cohort is None:
        from . import certified, corrections
        recipe = certified.annual_recipe(question)
        if recipe and recipe['source_version'] == store.data_version(db) and recipe['recipe_id'] not in corrections.blocked(question):
            got = attempt('recipes', recipe['sql'], recipe['params'])
            if got and got[3]:
                return done('answered', 'recipes', recipe, *got[:3])
            if got and not got[1]:
                return done('unsupported', 'recipes', recipe, *got[:3],
                            missing=f"The reconciled definition for {recipe['certified_definition']} provides no usable cases for {recipe['params']['year']}.")

    # A question about a year the warehouse holds nothing for is declined before any rung: an empty count would look like an answer.
    missing_years, held = recipes.years_without_data(question, lookup)
    if missing_years:
        steps.append({'tier': 'scope', 'outcome': 'no_data_for_year', 'years': missing_years, 'tokens': 0, 'usd': 0.0})
        escalations.append({'from': 'scope', 'reason': f"no records for {', '.join(missing_years)}; the data covers {held[0]} to {held[-1]}" if held else 'no records for that year'})
        return done('unanswered', None)

    # A measure the readiness probes show this warehouse cannot compute is declined with what is missing: an answer built
    # from nearby columns (DNFB days from claim dates, proof_v12 U05) would look real and be wrong.
    from . import readiness
    blocked = readiness.named_not_ready(question)
    if blocked:
        why = '; '.join(f'{name} needs {missing}' for _, name, missing in blocked)
        steps.append({'tier': 'scope', 'outcome': 'measure_not_computable', 'measures': [m for m, _, _ in blocked], 'tokens': 0, 'usd': 0.0})
        escalations.append({'from': 'scope', 'reason': 'this warehouse cannot compute it: ' + why})
        return done('unanswered', None, missing='This warehouse cannot compute it: ' + why + '. See measure_readiness.')

    # A question a cited clinical definition says needs data this warehouse does not hold (SOFA, device days, bundle times)
    # is declined with what is missing, before any rung: a count of nearby codes would look like the measure.
    lacking = knowledge.not_computable(question)
    if lacking:
        steps.append({'tier': 'scope', 'outcome': 'clinical_definition_not_computable', 'tokens': 0, 'usd': 0.0})
        escalations.append({'from': 'scope', 'reason': 'this warehouse cannot compute it: ' + '; '.join(lacking)})
        return done('unanswered', None, missing='This warehouse cannot compute it: ' + '; '.join(lacking) + '.')

    from . import corrections
    reported = corrections.blocked(question)   # recipes a person reported wrong for this wording, until a reviewer settles it

    # Tier 0: bottles
    if 'bottles' in tiers and bottles is not None:
        options = {'candidate_review_keys':candidate_review_keys} if candidate_review_keys is not None else {}
        hit = bottles.match(question, statuses=bottle_statuses, **options)  # live use still requires promotion
        if hit and hit[0]['id'] in reported:   # reported wrong by this organization (hosted reports do not retire a shared recipe)
            steps.append({'tier': 'bottles', 'outcome': 'reported_wrong_for_this_question', 'bottle_id': hit[0]['id'], 'tokens': 0, 'usd': 0.0})
            escalations.append({'from': 'bottles', 'reason': 'the saved recipe was reported wrong for this question; the report is open'})
            hit = None
        if hit:
            bottle, params = hit
            compiled = bottle.get('compiled_workflow')
            got = attempt('bottles', bottle['sql'], params, grain=bottle['grain'], read=bottle.get('read'),
                          compiled=compiled, nullable=bottle.get('nullable', ()))
            if got and got[3]:
                bottles.used(bottle['id'], question, params)
                if compiled:
                    steps[-1].update(component='bottling', workflow=compiled)
                return done('answered', 'bottles', {'bottle_id': bottle['id'], 'sql': bottle['sql'], 'params': params,
                                                    **({'compiled_workflow': compiled} if compiled else {}),
                                                    **({'read': bottle['read']} if bottle.get('read') else {})}, *got[:3])
            if got and bottle.get('read') and evidence.get('documents'):  # the documents were read; undecided ones make it partial, never a second reading
                return done('partial', 'bottles', {'bottle_id': bottle['id'], 'sql': bottle['sql'], 'params': params, 'read': bottle['read']}, *got[:3])
            steps[-1]['bottle_id'] = bottle['id'] if steps else None
        else:
            steps.append({'tier': 'bottles', 'outcome': 'no_match', 'tokens': 0, 'usd': 0.0})
            escalations.append({'from': 'bottles', 'reason': 'no bottle matches this question shape'})

    def run_recipe(tier, recipe_id, params):
        recipe = recipes.RECIPES[recipe_id]
        if tier == 'recipes':   # even a reviewed built-in recipe gives way to a customer's certified definition for the question
            mine = governed.check(question, recipe['sql'], params) if governed.enabled() else []
            if mine and mine[0].startswith('Customer definition'):
                steps.append({'tier': tier, 'outcome': 'customer_definition_governs', 'recipe': recipe_id, 'tokens': 0, 'usd': 0.0})
                escalations.append({'from': tier, 'reason': mine[0][:160]})
                return None
        if recipe_id in reported:
            steps.append({'tier': tier, 'outcome': 'reported_wrong_for_this_question', 'recipe': recipe_id, 'tokens': 0, 'usd': 0.0})
            escalations.append({'from': tier, 'reason': f'{recipe_id} was reported wrong for this question; the report is open'})
            return None
        if tier != 'recipes':   # a model chose this recipe: it must read every table or column the question names
            from . import near
            whole = recipes.needs_whole_stays(question, recipe['sql'])
            if whole:
                steps.append({'tier': tier, 'outcome': 'recipe_does_not_count_whole_stays', 'recipe': recipe_id, 'tokens': 0, 'usd': 0.0})
                escalations.append({'from': tier, 'reason': whole})
                return None
            broken = governed.check(question, recipe['sql'], params)
            if broken:
                steps.append({'tier': tier, 'outcome': 'recipe_contradicts_a_governed_definition', 'recipe': recipe_id, 'reason': ' '.join(broken)[:200], 'tokens': 0, 'usd': 0.0})
                escalations.append({'from': tier, 'reason': ' '.join(broken)[:160]})
                return None
            clinical = knowledge.check(question, recipe['sql'], params)
            if clinical:
                steps.append({'tier': tier, 'outcome': 'recipe_contradicts_a_clinical_definition', 'recipe': recipe_id, 'reason': ' '.join(clinical)[:200], 'tokens': 0, 'usd': 0.0})
                escalations.append({'from': tier, 'reason': ' '.join(clinical)[:160]})
                return None
            missing = near.named_but_unused(question, recipe, params)
            if missing:
                steps.append({'tier': tier, 'outcome': 'recipe_does_not_read_what_the_question_names', 'recipe': recipe_id, 'names': missing, 'tokens': 0, 'usd': 0.0})
                escalations.append({'from': tier, 'reason': 'the chosen recipe does not read ' + ', '.join(missing)})
                return None
        if recipe.get('read'):
            got = attempt(tier, recipe['sql'], params, read=recipe['read'])
            if got is None: return None
            steps[-1].update({'recipe': recipe_id, 'chosen_by': tier})
            return done('answered' if got[3] else 'partial', tier,
                        {'recipe_id': recipe_id, 'sql': recipe['sql'], 'params': params, 'read': recipe['read']}, *got[:3])
        t0 = time.monotonic()
        try:
            sql, columns, rows = recipes.execute(recipe_id, params, db)
        except store.RecipeError as exc:
            steps.append({'tier': tier, 'outcome': 'execution_error', 'reason': str(exc)[:200], 'tokens': 0, 'usd': 0.0})
            escalations.append({'from': tier, 'reason': 'execution error'})
            return None
        if not rows and recipe.get('empty'):   # a recipe may declare that no rows is itself the supported answer (an empty call queue)
            rows = [[recipe['empty']] + [''] * (len(columns) - 1)]
        validation = recipes.validate(question, sql, params, columns, rows, grain=recipe.get('grain'), total=recipe.get('total'), db=db, nullable=recipe.get('nullable', ()))
        steps.append({'tier': 'recipes', 'outcome': 'validated' if validation['ok'] else 'validation_failed', 'recipe': recipe_id,
                      'chosen_by': tier, 'tokens': 0, 'usd': 0.0, 'seconds': round(time.monotonic() - t0, 3)})
        if validation['ok']:
            reconciled = any(c['name'] == 'total_reconciles' for c in validation['checks'])
            return done('answered', tier, {'recipe_id': recipe_id, 'sql': sql, 'params': params,
                                           **({'reconciled_total': recipe['total']['column']} if reconciled else {})}, columns, rows, validation)
        escalations.append({'from': tier, 'reason': 'validation failed: ' + ', '.join(c['name'] for c in validation['checks'] if not c['ok'])})
        return None

    # Use the same native compiler in the no-bottle comparison and normal Ask.
    if 'recipes' in tiers and cohort is None:
        from . import structured_workflows, warehouse_gpt
        plan = structured_workflows.compile_question(question) if warehouse_gpt.registered_scope(None) else None
        if plan is not None:
            found = attempt('recipes', plan.sql, plan.params, grain=plan.grain, compiled=plan.name, nullable=plan.nullable)
            if found and found[3]:
                steps[-1].update(component='native_sql', workflow=plan.name)
                return done('answered', 'recipes', {'sql':plan.sql,'params':plan.params,'compiled_workflow':plan.name}, *found[:3])

    # Tier 1: deterministic pattern match onto a recipe
    if 'recipes' in tiers:
        hit = recipes.match(question, lookup)
        if hit:
            out = run_recipe('recipes', *hit)
            if out: return out
        else:
            steps.append({'tier': 'recipes', 'outcome': 'no_match', 'tokens': 0, 'usd': 0.0})
            escalations.append({'from': 'recipes', 'reason': 'no recipe pattern matches the wording'})

    def model_rung(tier, fn, *args, fallback):
        """Call one model rung. A provider limit stops everything; any other failure is recorded and the question climbs on."""
        try:
            return fn(*args)
        except store.RecipeError:
            raise
        except Exception as exc:
            if models.is_limit(exc): raise
            steps.append({'tier': tier, 'outcome': 'error', 'reason': f'{type(exc).__name__}: {str(exc)[:160]}', 'tokens': 0, 'usd': 0.0})
            escalations.append({'from': tier, 'reason': f'the {tier} rung failed ({type(exc).__name__}); skipped'})
            return fallback

    # Tier 2 (System One picks the shape) then Tier 3 (small model fills its parameters)
    chosen = None
    if 'system1' in tiers and 'recipes' in tiers:
        chosen, confidence, step = model_rung('system1', models.s1_classify, question, s1_ledger, fallback=(None, None, None))
        if step is not None: steps.append(step)
        if chosen is None and step is not None:
            escalations.append({'from': 'system1', 'reason': step['outcome'] + f" (confidence {step.get('confidence')})"})
    reads_documents = chosen is not None and bool(recipes.RECIPES.get(chosen, {}).get('read'))
    if 'slm' in tiers and 'recipes' in tiers and (SLM_RUNG or reads_documents) and spent() < token_ceiling:
        if chosen is not None:
            try:
                params, step = model_rung('slm', models.slm_slots, question, chosen, lookup, fallback=(None, None))
            except store.RecipeError as exc:   # the recipe's vocabulary cannot be read on this warehouse: the rung does not apply
                params, step = None, {'tier': 'slm', 'outcome': 'not_applicable', 'reason': str(exc)[:160], 'tokens': 0, 'usd': 0.0}
            if step is not None: steps.append(step)
            if params is not None:
                fits, step = model_rung('system1', models.s1_fit, question, chosen, params, s1_ledger, fallback=(False, None))
                if step is not None: steps.append(step)
                if fits:
                    out = run_recipe('slm', chosen, params)
                    if out: return out
                elif step is not None:
                    escalations.append({'from': 'system1', 'reason': f"chosen recipe is not an exact fit (confidence {step.get('confidence')})"})
            elif step is not None:
                escalations.append({'from': 'slm', 'reason': step['outcome'] + ': ' + str(step.get('reason'))[:120]})
        elif 'system1' not in tiers:
            rid, params, step = model_rung('slm', models.slm_choose_and_fill, question, lookup, fallback=(None, None, None))
            if step is not None: steps.append(step)
            if rid is not None:
                out = run_recipe('slm', rid, params)
                if out: return out
            elif step is not None:
                escalations.append({'from': 'slm', 'reason': step['outcome'] + ': ' + str(step.get('reason'))[:120]})

    # Near match (near.py): a promoted saved shape answers a rewording of its question, with no frontier call
    if 'near' in tiers and bottles is not None and spent() < token_ceiling:
        from . import near
        if near.enabled():
            try:
                bottle, params, near_steps = near.propose(question, bottles, s1_ledger)
            except Exception as exc:
                if models.is_limit(exc): raise
                bottle, params, near_steps = None, None, [{'tier': 'near', 'outcome': 'error', 'reason': f'{type(exc).__name__}: {str(exc)[:120]}', 'tokens': 0, 'usd': 0.0}]
            steps.extend(near_steps)
            if bottle is not None:
                got = attempt('near', bottle['sql'], params, grain=bottle['grain'], read=bottle.get('read'))
                if got and got[3]:
                    bottles.used(bottle['id'], question, params, via='near')
                    return done('answered', 'near', {'bottle_id': bottle['id'], 'sql': bottle['sql'], 'params': params, 'near_match_of': bottle['template'],
                                                     **({'read': bottle['read']} if bottle.get('read') else {})}, *got[:3])
                escalations.append({'from': 'near', 'reason': 'the saved shape ran but its result did not pass the checks'})
            else:
                escalations.append({'from': 'near', 'reason': str(near_steps[-1].get('outcome'))})

    # Analyst rung (analyst.py): the top-tier model explores with probes and hands code a plan; code and System One run it at
    # any scale; an independent method and System One check the result; disagreement goes back to the model with both results.
    if 'analyst' in tiers and spent() < token_ceiling:
        from . import analyst
        if analyst.enabled():
            return _analyst(question, analyst, db, cohort, s1_ledger, attempt, done, steps, escalations, evidence, bottles, bottle_new)

    # Tier 4: the frontier model writes a recipe; code executes and validates it
    if 'llm' not in tiers:
        return done('unanswered', None, missing='No enabled tier produced a validated answer')
    if spent() >= token_ceiling:
        return done('partial', None, missing=f'Token ceiling {token_ceiling} reached before the frontier model was called')
    recipe, step = models.llm_recipe(question)
    steps.append(step)
    if recipe is None and step.get('outcome') == 'readings':   # unclear in a way no definition settles: answer each reading (answer())
        return done('needs_readings', 'llm', readings=step['readings'])
    if recipe is None and step.get('outcome') == 'cannot_answer':
        escalations.append({'from': 'llm', 'reason': 'one query over the semantic tables cannot answer this: ' + str(step.get('reason'))[:200]})
        return done('unanswered', None, missing=step.get('reason'))
    if recipe is None:
        return done('partial', 'llm', missing='The frontier model returned no usable recipe: ' + str(step.get('reason')))
    params = _llm_params(recipe)
    if params is None:
        return done('partial', 'llm', missing='The frontier model returned parameters that are not well formed')
    got = attempt('llm', recipe['sql'], params, grain=recipe.get('grain') or None, read=recipe.get('read'))
    if got is None and spent() < token_ceiling:  # one correction for a SQL execution error; validation failures are not retried
        recipe2, step2 = models.llm_recipe(question, error=steps[-1].get('reason'))
        steps.append({**step2, 'retry': 'execution_error'})
        if recipe2 is not None:
            recipe = recipe2
            params = _llm_params(recipe) or {}
            got = attempt('llm', recipe['sql'], params, grain=recipe.get('grain') or None, read=recipe.get('read'))
    if got is None:
        return done('partial', 'llm', recipe, missing='The frontier model recipe did not execute')
    columns, rows, validation, ok = got
    extra = {}
    if ok and cohort is None and bottle_new and bottles is not None:
        try:
            bottle_id, why = bottles.add(question, recipe, validation, {'tier': 'llm', 'model': models.LLM, 'question': question})
        except Exception as exc:
            if models.is_limit(exc): raise
            bottle_id, why = None, f'{type(exc).__name__}: {str(exc)[:120]}'
        extra['bottled'] = bottle_id if bottle_id else {'not_bottled': why}
    return done('answered' if ok else 'partial', 'llm', recipe, columns, rows, validation, **extra)


def _analyst(question, analyst, db, cohort, s1_ledger, attempt, done, steps, escalations, evidence, bottles, bottle_new):
    """The analyst rung. -> done(...): 'answered' only with positive evidence (the plan was seen before it ran, it executed and
    passed every check, and an independent method agreed or the model stood by it with both results in front of it)."""
    session = analyst.Session(question, db, why='; '.join(e['reason'] for e in escalations)[-600:] or None, cohort=cohort, s1_ledger=s1_ledger)
    def finish(status, tier, recipe=None, *got, **extra):
        steps.extend(session.steps)
        return done(status, tier, recipe, *got, analyst=session.receipt(), **extra)
    try:
        recipe = session.plan()
        got, check, confirmed, repairs, reviewed, unresolved = None, None, None, 0, False, None
        while recipe is not None:
            recipe, problem = analyst.shaped(question, recipe)
            if problem:
                if repairs >= 2: break
                repairs += 1; recipe = session.repair(problem); continue
            params = _llm_params(recipe)
            got = attempt('analyst', recipe['sql'], params, grain=recipe.get('grain') or None, read=recipe.get('read')) if params is not None else None
            if got is None or not got[3]:
                why = (escalations[-1]['reason'] if got is None and escalations else 'parameters not well formed' if params is None
                       else 'checks failed: ' + ', '.join(f"{c['name']} ({c.get('detail', '')})" for c in got[2]['checks'] if not c['ok']))
                if repairs >= 2: break
                repairs += 1
                recipe = session.repair(why + ('. ' + analyst.summary(got[0], got[1], evidence.get('documents')) if got else ''))
                continue
            columns, rows, validation, _ = got
            if not recipe.get('read'):
                from ..clinical import ask_context
                ask_context.query_result(recipe['sql'], params, columns, rows, cohort)
            problem = analyst.shape_problem(question, recipe, columns, rows)
            if problem:   # answer exactly what was asked: one number when one is asked
                if repairs >= 2: got = (columns, rows, {**validation, 'ok': False}, False); break
                repairs += 1; recipe = session.repair(problem); continue
            check = analyst.cross_check(question, recipe, columns, rows, db, author=session.model) if analyst.cross_check_on() else \
                {'agree': None, 'steps': [], 'method': None, 'detail': 'evidence: ' + ('the calibration sample read by the top-tier model' if recipe.get('read') else 'the previewed query and the certified definitions')}
            steps.extend(check['steps'])
            confirmed, step = analyst.confirms(question, recipe, columns, rows, s1_ledger, store.as_of(db))
            steps.append(step)
            if (check['agree'] is False or confirmed == 'no') and not reviewed:
                reviewed = True   # escalation: the top-tier model sees both results and decides, once
                lone = check['agree'] is not False   # only System One objected: a cheap judge against the top-tier model's checked plan
                said = ([f"An independent method disagrees. {check['detail']}"] if check['agree'] is False else []) + \
                       (['System One judged that this result does not answer the question as asked.'] if confirmed == 'no' else []) + \
                       (['Decide in your next reply: keep this plan, or give a revised plan if the result really misses what was asked.'] if lone else [])
                again = session.reconcile(analyst.summary(columns, rows, evidence.get('documents')), ' '.join(said))
                if again is None and lone and (session.outcome or {}).get('kind') == 'no_plan':
                    # The top-tier model saw System One's objection with the result in front of it and gave no different plan
                    # before its turns ran out. The checked result stands, with the objection named, rather than the question
                    # being answered again from scratch by the takeover (scale_v4 Q04: a correct 0.0885 cost $1.84 that way).
                    session.kept = 'System One objected; the review gave no different plan, so the checked result stands'
                    session.outcome = None
                    break
                if again is None:
                    unresolved = ' '.join(said)
                    break
                if session.kept: break   # stood by its plan, with the evidence in front of it
                recipe, check = again, None
                continue
            break
        if unresolved:   # the disagreement was not settled: never answered as if it were; the person or the last rung takes it
            outcome = session.outcome or {}
            if outcome.get('kind') == 'readings': return finish('needs_readings', 'analyst', readings=outcome['readings'])
            escalations.append({'from': 'analyst', 'reason': 'independent methods disagreed and the review did not settle it'})
            return finish('unanswered', None, missing='Two independent methods gave different answers and the review did not settle which is right: ' + unresolved[:600])
        if recipe is None or got is None or not got[3]:
            outcome = session.outcome or {}
            if outcome.get('kind') == 'readings':
                return finish('needs_readings', 'analyst', readings=outcome['readings'])
            reason = outcome.get('reason') or 'the plan did not pass its checks after repair'
            escalations.append({'from': 'analyst', 'reason': ('cannot answer: ' if outcome.get('kind') == 'cannot_answer' else 'no checked plan: ') + str(reason)[:200]})
            if got and recipe is not None and evidence.get('documents'):
                return finish('partial', 'analyst', recipe, *got[:3])
            return finish('unanswered', None, missing=f'The analyst rung did not produce a checked plan: {reason}')
        columns, rows, validation, _ = got
        agree = check['agree'] if check else None
        validation = {**validation, 'checks': validation['checks'] + [
            {'name': 'plan_seen_before_it_ran', 'ok': True, 'detail': f"{session.probes['query']} queries, {session.probes['sample']} samples, {session.probes['auto']} shown by code"},
            {'name': 'independent_method_agrees', 'ok': agree is not False or bool(session.kept),
             'detail': 'agreed' if agree else ('kept after review: ' + str(session.kept)) if session.kept else str((check or {}).get('detail', 'no independent plan'))[:300]},
            {'name': 'system_one_confirms_it_answers_the_question', 'ok': confirmed != 'no' or bool(session.kept), 'detail': str(confirmed)}]}
        extra = {'agreement': {'agree': agree, 'method': (check or {}).get('method'), 'detail': str((check or {}).get('detail', ''))[:600],
                               'system_one_confirms': confirmed, 'kept_after_review': session.kept}}
        if cohort is None and bottle_new and bottles is not None and (agree or (agree is None and confirmed != 'no')):
            prov = {'tier': 'analyst', 'model': session.receipt()['model'], 'question': question, 'confirmed_by_second_model': bool(agree), 'independent_agreement': agree,
                    'system_one_confirms': confirmed}
            # Live answer checks may accept this result. Reuse requires a separate independent reproduction.
            try:
                bottle_id, why = bottles.add(question, recipe, validation, prov)
            except Exception as exc:
                if models.is_limit(exc): raise
                bottle_id, why = None, f'{type(exc).__name__}: {str(exc)[:120]}'
            extra['bottled'] = bottle_id if bottle_id else {'not_bottled': why}
        return finish('answered', 'analyst', recipe, columns, rows, validation, **extra)
    except store.RecipeError:
        raise
    except Exception as exc:
        if models.is_limit(exc): raise
        steps.append({'tier': 'analyst', 'outcome': 'error', 'reason': f'{type(exc).__name__}: {str(exc)[:160]}', 'tokens': 0, 'usd': 0.0})
        escalations.append({'from': 'analyst', 'reason': f'the analyst rung failed ({type(exc).__name__})'})
        return finish('unanswered', None, missing='The analyst rung failed')
