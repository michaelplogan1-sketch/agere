"""Bridge from the app's question entry to the tiered core.

try_answer() runs a fresh question through the tiers. A validated answer is returned in the app's result shape.
Anything the core does not answer (no tier fits, the frontier tier says one query cannot answer it, validation
fails) returns None and the caller continues on its existing path, so nothing the app could do before is lost.
"""
import json
import contextvars
import os
from pathlib import Path

from . import VERSION, bottles as bottle_store, ledger as ledger_store, router, store

# One time budget per question, shared by every rung (Mike 2026-11-13: an unbounded run must never happen). The cheap
# rungs finish in seconds; what is left when the last rung starts is all it gets, and it is skipped if too little is left.
QUESTION_SECONDS = float(os.environ.get('AGERE_TIERED_QUESTION_SECONDS', '90'))
TAKEOVER_NEEDS = 20.0
TAKEOVER_FLOOR = float(os.environ.get('AGERE_TIERED_TAKEOVER_FLOOR', '600'))   # the takeover always gets its full time (takeover.MAX_SECONDS)
DEADLINE = contextvars.ContextVar('tiered_question_deadline', default=None)


def _budget(fresh=False):
    """Start the question's clock unless one is already running. -> seconds left."""
    import time
    if fresh or DEADLINE.get() is None: DEADLINE.set(time.monotonic() + QUESTION_SECONDS)
    return DEADLINE.get() - time.monotonic()


EARLIER = contextvars.ContextVar('tiered_earlier_questions', default=())  # earlier questions of this conversation, for the takeover rung
# Three paths (2026-11-18, the design from each part's capability): (1) replay a plan that already passed its checks, or a
# built-in recipe code matches by wording, run by code with every check re-run; (2) the analyst: the top-tier model plans
# after probing, code runs the plan at any scale with System One screening and the top-tier model confirming what counts;
# (3) the takeover when no plan can be checked. System One, the small model and near matches no longer answer on their own:
# they answered without the top-tier model's reading of the question, and most measured losses to an LLM alone came from
# such routes (a referral method answering a notes question, the small model answering after reading 3 of 290 notes).
# AGERE_TIERED_CHEAP_ROUTES=on restores them so they can be measured again.
TIERS = ('bottles', 'recipes', 'llm') if os.environ.get('AGERE_TIERED_CHEAP_ROUTES', 'off') != 'on' else ('bottles', 'recipes', 'system1', 'slm', 'near', 'llm')
ORDER = ('methods', 'bottles', 'recipes', 'system1', 'slm', 'near', 'llm', 'analyst', 'takeover')  # methods and takeover are not router tiers


def _planner():
    """The rung that plans a question no verified recipe covers: the analyst (top-tier model with probes, analyst.py) from
    2026-11-17, or the recipe writer that plans blind when the analyst is switched off."""
    from . import analyst
    return 'analyst' if analyst.enabled() else 'llm'


def _tiers():
    planner = _planner()
    return tuple(planner if t == 'llm' else t for t in TIERS)
MAX_GROUNDING = 200  # evidence lines shown for a document answer
TIER_NAMES = {'methods': 'a built-in analysis method', 'near': 'a saved recipe for the same question in other words (System One picked it, the small model filled its values, System One confirmed the fit)', 'bottles': 'a saved recipe for this question shape', 'recipes': 'a built-in recipe matched by wording',
              'slm': 'a built-in recipe chosen by System One and filled by the small model', 'llm': 'a recipe written by the frontier model and run by code',
              'analyst': 'a warehouse plan executed and checked by code, with System One available for documentary evidence',
              'takeover': 'the conversational planner using read-only evidence'}


def enabled():
    return os.environ.get('AGERE_TIERED_CORE', 'off') == 'on'


def _headline(columns, rows):
    if len(rows) == 1:
        return '; '.join(f"{c.replace('_', ' ')}: {v}" for c, v in zip(columns, rows[0])) + '.'
    return f"{len(rows)} rows by {columns[0].replace('_', ' ')}; see the table."


_HISTORY, _HISTORY_MAX = {}, 2000  # conversation id -> its last complete questions (oldest first); memory only


def _remember(conversation, question):
    if not conversation or not question: return
    if len(_HISTORY) >= _HISTORY_MAX and conversation not in _HISTORY: _HISTORY.pop(next(iter(_HISTORY)))
    _HISTORY[conversation] = [q for q in _HISTORY.get(conversation, []) if q != question][-3:] + [question]


def try_in_conversation(stack, question, previous, looks_like_follow_up, earlier=None, conversation=None):
    got = _in_conversation(stack, question, previous, looks_like_follow_up, earlier or [*_HISTORY.get(conversation, []), previous])
    if got: _remember(conversation, got[1])
    return got


def _paired_evidence(stack, question, **context):
    from ..clinical.prior_auth_access import ask_timeline
    from . import ckd_medication_audit, lab_followup, transition_followup

    for ask in (ask_timeline, lab_followup.ask, transition_followup.ask, ckd_medication_audit.ask):
        result = ask(stack, question, VERSION, **context)
        if result is not None:
            return result
    return None


def _in_conversation(stack, question, previous, looks_like_follow_up, earlier=None):
    """A question asked inside a conversation. -> (result, complete question, note) or None for the existing path.
    A question the zero-cost tiers recognise is complete. Otherwise a follow-up is first made complete from the
    previous question (followup.rewrite); words that are not an edit of the previous question are tried as they are."""
    _budget(fresh=True)
    if not enabled(): return None
    from . import followup
    EARLIER.set(tuple(dict.fromkeys(q for q in (earlier or [previous]) if q))[-4:])  # the takeover rung reads a question in its conversation
    from ..clinical.shared_planner import try_sepsis
    scoped = try_sepsis(stack, question)
    if scoped is not None:
        return scoped, question, 'Hospital and discharge period resolved from the current request.'
    scoped = _paired_evidence(stack, question)
    if scoped is not None:
        return scoped, question, 'Date window and source scope bound to the received warehouse.'
    s1_ledger = getattr(getattr(stack, 'ledger', None), 'path', None) or os.environ.get('AGERE_TIERED_S1_LEDGER')
    try:
        standalone, how = followup.complete_question(question, previous, looks_like_follow_up, bottle_store.Bottles(), s1_ledger)
    except Exception as exc:
        if 'limit' in str(exc).lower(): raise
        return None
    if standalone is None:
        # An edit no cheap method could make safely. The frontier model takes over with both questions in front of it.
        outcome = {'status': 'unanswered', 'steps': [], 'escalations': [{'from': 'followup', 'reason': str((how or {}).get('method'))}], 'seconds': 0.0,
                   'missing': f'This is a follow-up to the previous question in the conversation: "{previous}". Work out what the user means by it and answer that.'}
        result = _takeover(question, None, outcome)
        if result is None: return None
        note = 'The follow-up could not be turned into a complete question by the cheaper methods, so the frontier model answered it with the previous question as context.'
        result['answer']['facts'] = {'follow_up': note, **(result['answer'].get('facts') or {})}
        result['planner_receipt']['follow_up'] = {**(how or {}), 'previous': previous, 'standalone': None}
        return result, question, note
    result = try_answer(stack, standalone)
    if result is None: return None
    note = 'Complete question answered by the tiered core'
    if how and standalone != question:
        by = {'period_swapped_by_code': 'the period was swapped into the previous question by code',
              'period_borrowed_by_code': 'the period was taken from the previous question by code',
              'relative_period_by_code': 'the period was worked out from the previous question by code',
              'small_model_rewrite_confirmed_by_system_one': 'rewritten from the previous question by the small model and confirmed by System One',
              'small_model_rewrite_matched_by_frontier_model': 'rewritten from the previous question by the small model; System One did not confirm it, and the frontier model independently wrote the same question'}[how['method']]
        note = f'Follow-up read as: "{standalone}" ({by}).'
        result['answer']['facts'] = {'follow_up': note, **(result['answer'].get('facts') or {})}
        result['planner_receipt']['follow_up'] = {**how, 'previous': previous, 'standalone': standalone}
        for key in ('new_api_estimate_usd', 'known_api_estimate_usd'): result['planning_economics'][key] += how['usd']
        result['planner_receipt']['known_api_estimate_usd'] += how['usd']
    return result, standalone, note


def try_in_cohort(stack, question, parent, key, scope='result'):
    """A follow-up about a selected patient group (parent: the saved answer whose patients were selected).
    -> the app's result dict bound to that group, or None for the existing path. Code restricts every table to the
    group's patients; the tiers answer the question as if the group were the whole population."""
    _budget(fresh=True)
    if not enabled(): return None
    from . import followup, structured_source
    ids = sorted(set(parent.get('patient_ids') or []))
    if len(ids) > store.MAX_COHORT: return None
    policy = ((parent.get('selected_population') or {}).get('proof') or {}).get('membership_policy') or (parent.get('cohort_transform') or {}).get('population_policy')
    if parent.get('patient_ids') is not None:
        monthly = structured_source.monthly_pharmacy_answer(question, ids)
        if monthly is not None:
            note = f'Computed over the {len(ids)} patients in the selected source-bound group.'
            monthly['answer']['inherited_evidence_context'] = {'id':key,'source':parent.get('source')}
            monthly['planner_receipt']['cohort'] = {'method':'native_monthly_pharmacy','patients':len(ids),'parent_context_id':key}
            monthly['cohort_transform'] = {'parent_context_id':key,'input_patient_ids':ids,'scope':scope,
                'operations':[note],**({'population_policy':policy} if policy else {})}
            return monthly
    if not ids: return None
    simple_group = structured_source.group_ed_patients(question,ids)
    if simple_group is not None:
        note = f'Computed over the {len(ids)} patients in the selected source-bound group.'
        simple_group['answer']['inherited_evidence_context'] = {'id':key,'source':parent.get('source')}
        simple_group['planner_receipt']['cohort'] = {'method':'native_cohort_ed_count','patients':len(ids),'parent_context_id':key}
        simple_group['cohort_transform'] = {'parent_context_id':key,'input_patient_ids':ids,'scope':scope,
            'operations':[note],**({'population_policy':policy} if policy else {})}
        return simple_group
    s1_ledger = getattr(getattr(stack, 'ledger', None), 'path', None) or os.environ.get('AGERE_TIERED_S1_LEDGER')
    if os.environ.get('AGERE_TIERED_HF_OUTPATIENT_REVIEW') == 'on':
        scoped = _hf_outpatient_followup(stack, question, parent, key, scope, ids, s1_ledger)
        if scoped is not None:
            return scoped
    scoped = _paired_evidence(stack, question, parent=parent, context_id=key, selected_scope=scope)
    if scoped is not None:
        return scoped
    try:
        standalone, how = followup.group_question(question, s1_ledger, bottle_store.Bottles())
    except Exception as exc:
        if 'limit' in str(exc).lower(): raise
        return None
    if standalone is None:
        # No cheap method could restate the question safely: the frontier model answers it inside the group.
        outcome = {'status': 'unanswered', 'steps': [], 'escalations': [{'from': 'cohort', 'reason': str((how or {}).get('method'))}], 'seconds': 0.0,
                   'missing': f'Words such as "those patients", "them" or "their" mean the {len(ids)} selected patients. Every patient table is already restricted to them, so query the tables directly.'}
        result, standalone, how = _takeover(question, ids, outcome), question, {'method': 'frontier_takeover_in_group', 'usd': 0.0, 'tokens': 0, 'seconds': 0.0}
    else:
        result = _single(stack, standalone, cohort=ids)
    if result is None: return None
    note = f'Asked about only the {len(ids)} selected patients, as: "{standalone}". Code restricted every patient table to those patients.'
    answer = result['answer']
    answer['facts'] = {'selected_patients': note, **(answer.get('facts') or {})}
    answer['limitations'] = [f'Computed only over the {len(ids)} selected patients; this is not a whole-population figure. '
                             'The selection itself was not re-checked.', *(answer.get('limitations') or [])]
    answer['inherited_evidence_context'] = {'id': key, 'source': parent.get('source')}
    result['question'] = question
    result['planner_receipt']['cohort'] = {**how, 'patients': len(ids), 'parent_context_id': key, 'standalone': standalone}
    for name in ('new_api_estimate_usd', 'known_api_estimate_usd'): result['planning_economics'][name] += how['usd']
    result['planner_receipt']['known_api_estimate_usd'] += how['usd']
    result['cohort_transform'] = {'parent_context_id': key, 'input_patient_ids': ids, 'scope': scope, 'operations': [note],
                                  **({'population_policy': policy} if policy else {})}
    return result


def try_answer(stack, question):
    """-> the app's result dict, or None to continue on the existing path.
    A message that asks several separate questions is split (split.parts) and each part goes through the tiers; it
    is answered as one composite only when every part is answered. Otherwise it is tried as one question."""
    _budget(fresh=True)  # the question's clock starts (or restarts, once a follow-up has been made complete) here
    if not enabled(): return None
    from . import registered_documents, source_composition, warehouse_prompt, warehouse_gpt
    from ..clinical.population_scope import missing_scope
    registered = warehouse_gpt.registered_scope(None)
    public = registered and registered_documents.public_request(question)
    prompt = missing_scope(question) if _interactive(stack) and not public else None
    if prompt:
        return _clarify(stack,question,'reading',prompt,'The requested scope determines which records to count.',[])
    if not (registered and warehouse_gpt.subscription_planner(first_line=True)) and source_composition.opted_in_candidate(question):
        return _single(stack, question)
    from ..clinical.shared_planner import try_sepsis
    scoped = try_sepsis(stack, question)
    if scoped is not None:
        return scoped
    from . import exact_warehouse, structured_source
    if (result := exact_warehouse.answer(question)) is not None:
        return result
    if (result := structured_source.monthly_pharmacy_answer(question)) is not None:
        return result
    if registered:
        from contextlib import closing
        from ..clinical import change_attribution
        from . import prediction_evidence, received_capacity, received_settlement, reviewed_clinical, reviewed_cohorts, risk_corridors, structured_source, versioned_evidence

        if (prediction := prediction_evidence.answer(question, store.path().parent)) is not None:
            return prediction

        bottles = bottle_store.Bottles()
        with closing(bottles.db):
            if (corridors := risk_corridors.answer(question)) is not None:
                return corridors
            if (versioned := versioned_evidence.answer(question,bottles)) is not None:
                return versioned
            if public and warehouse_gpt.subscription_planner(first_line=True):
                return _single(stack,question)
            if (settlement := received_settlement.answer(question,bottles)) is not None:
                return settlement
            if (capacity := received_capacity.answer(question,bottles)) is not None:
                return capacity
            if (clinical := reviewed_clinical.answer(question,bottles)) is not None:
                return clinical
            if (change := change_attribution.registered_answer(question)) is not None:
                return change
            reviewed = reviewed_cohorts.answer(question,bottles)
            if reviewed is not None:
                return reviewed
            if bottles.match(question):
                saved = router.answer(question, tiers=('bottles',), bottles=bottles,
                                      bottle_new=False, ask_first=_interactive(stack))
                if saved['status']=='answered':
                    return _render_outcome(question,None,saved)
            native = structured_source.native_count_answer(question,bottles)
            if native is not None:
                return native
    if registered and warehouse_gpt.subscription_planner(first_line=True):
        from . import exact_note, primary_findings, structured_source

        completed = (primary_findings.answer(question) or structured_source.answer(question, native_only=True)
                     or exact_note.answer(question))
        if completed is not None:
            return completed
    scoped = _paired_evidence(stack, question)
    if scoped is not None:
        return scoped
    if os.environ.get('AGERE_TIERED_HF_DISCHARGE_REVIEW') == 'on':
        from . import hf_review
        scope = hf_review.scope(question)
        if scope is not None:
            return _hf_discharge_review(stack, question, scope)
    from . import certified, split
    s1_ledger = getattr(getattr(stack, 'ledger', None), 'path', None) or os.environ.get('AGERE_TIERED_S1_LEDGER')
    if os.environ.get('AGERE_TIERED_HF_OUTPATIENT_REVIEW') == 'on':
        from . import hf_outpatient_review
        plan = hf_outpatient_review.population_scope(question)
        if plan is not None:
            result = _hf_outpatient_population(stack, question, plan, s1_ledger)
            if result is not None:
                return result
        pairs = hf_outpatient_review.scope(question)
        if pairs is not None:
            review = hf_outpatient_review.run(pairs, _budget(), s1_ledger)
            if review is not None:
                return _hf_outpatient_result(question, pairs, review)
    if registered and warehouse_gpt.subscription_planner(first_line=True):
        return _single(stack, question)
    if warehouse_prompt.focused_tables(question):
        return _single(stack, question)
    if certified.annual_recipe(question):
        return _single(stack, question)
    fixed = split.known(question)
    from . import methods
    if not fixed and (methods.claims(stack, question, bottle_store.Bottles()) or methods.needs(stack, question, bottle_store.Bottles())):
        return _single(stack, question)  # an analysis method reads the whole message; it is not split first
    # In bounded Ask, a speculative splitter must not consume the answer permit.
    # Known decompositions remain local. Other calls retain the whole question.
    from ..clinical import request_guard
    if fixed or (request_guard.current() is None and split.candidate(question, bottle_store.Bottles())):
        try:
            found, how = fixed or split.parts(question, s1_ledger)
        except Exception as exc:
            if 'limit' in str(exc).lower(): raise
            found, how = None, None
        if found:
            results = []
            for part in found:
                results.append(_single(stack, part, takeover_ok=False))  # the takeover rung answers the whole message, never a part
                if results[-1] is None: break  # one unanswered part: the message is not answered in pieces
            if all(results): return _combine(question, found, results, how)
    return _single(stack, question)


def _hf_discharge_review(stack, question, scope):
    from . import hf_review
    review, step = hf_review.run(question, scope, _budget())
    if review is None:
        result = _single(stack, question)
        if step and result:
            receipt, economics = result['planner_receipt'], result['planning_economics']
            usd, known = step['usd'] or 0.0, step['usd'] is not None
            receipt.setdefault('steps', []).insert(0, step)
            receipt['new_paid_api_calls'] = (receipt.get('new_paid_api_calls') or 0) + 1
            receipt['known_api_estimate_usd'] = (receipt.get('known_api_estimate_usd') or 0) + usd
            receipt['api_cost_known'] = receipt.get('api_cost_known', True) and known
            result['new_paid_api_calls'] = (result.get('new_paid_api_calls') or 0) + 1
            for field in ('known_api_estimate_usd', 'new_api_estimate_usd'):
                economics[field] = (economics.get(field) or 0) + usd
            economics['total_cost_known'] = economics.get('total_cost_known', True) and known
        return result

    rows = review['rows']
    headline = (f"{review['eligible']} eligible patients. {review['reviewed']} had a documented discharge medication "
                f"reconciliation and {review['no_review']} had no qualifying review. See the counts and patient-level evidence.")
    answer = {'status':'answered', 'answer_type':'table', 'headline':headline, 'table':rows, 'verification':'unverified',
              'patient_ids':sorted({r['patient_id'] for r in rows}), 'missing':[],
              'facts':{pillar: ', '.join(f'{total} {state}' for state, total in counts.items())
                       for pillar, counts in review['counts'].items()},
              'limitations':[review['limitation']], 'sources':[],
              'grounding':[f"Discharge review evidence: {source}" for source in review['sources']]}
    check = {'name':'patient_pillar_and_quote_binding', 'ok':True}
    receipt = {'route':'tiered_core', 'version':VERSION, 'final_tier':'recipes',
               'recipe':{'recipe_id':'hf_discharge_medication_review', 'params':scope}, 'steps':[step],
               'validation':{'ok':True, 'checks':[check]}, 'escalations':[], 'new_paid_api_calls':1,
               'known_api_estimate_usd':step['usd'], 'api_cost_known':True, 'frontier_called':False,
               'review_counts':{'eligible':review['eligible'], 'reviewed':review['reviewed'], 'no_review':review['no_review'],
                                'pillars':review['counts']}, 'screened_note_ids':review['note_ids']}
    return {'answer':answer, 'results':[], 'new_paid_api_calls':1, 'workflow':[], 'question':question, 'route':'tiered_core',
            'graph':{'interpretation':question, 'coverage':'supported_observation', 'unmet_requirements':[],
                     'nodes':[{'id':'tiered', 'operation':'hf_discharge_medication_review', 'purpose':headline}]},
            'planner_receipt':receipt, 'planning_economics':{'new_api_estimate_usd':step['usd'], 'known_api_estimate_usd':step['usd'],
                                                             'total_cost_known':True, 'scope':'Tiered core model calls only.'},
            'tiered_core':{'final_tier':'recipes', 'seconds':review['seconds'], 'escalations':[], 'documents':review['note_ids']}}


def _hf_outpatient_population(stack, question, plan, ledger):
    from . import hf_outpatient_review as outpatient
    problem_list = plan.get('phenotype') == 'ehr_problem_list'
    if problem_list:
        path = getattr(stack, 'path', None)
        if path is None:
            return _not_answered(question, 'A warehouse snapshot is required for this population.')
        token = store.DB_OVERRIDE.set(Path(path) / 'semantic.sqlite3')
        try:
            population = outpatient.select_population(plan)
        finally:
            store.DB_OVERRIDE.reset(token)
    else:
        population = outpatient.select_population(plan)
    if population is None:
        return None
    if population.get('missing'):
        return _not_answered(question, population['missing'])
    if plan['operation'] == 'reasons':
        return _hf_population_reasons(question, population, ledger)
    notes = population['notes']
    by_patient = {}
    for note in notes:
        row = by_patient.setdefault(note['patient_id'], {'patient_id':note['patient_id'],
                                                         'latest_followup_date':note['event_date'], 'note_ids':[]})
        row['note_ids'].append(note['record_id'])
    selected = population['scope']
    count = len(by_patient)
    headline = (f"{count} distinct patients with documented HFrEF had a received office follow-up at "
                f"{selected['site']} from {selected['start']} through {selected['end']}.")
    answer = {'status':'answered','answer_type':'count','count':count,'unit':'patients','headline':headline,
              'table':list(by_patient.values()),'patient_ids':list(by_patient),'sources':[],'missing':[],
              'verification':'checked','limitations':['One patient per count. The table retains the latest received '
              'office follow-up in the requested window and all eligible notes on that date.'],
              'next_questions':['For those patients, what reasons were documented for missing GDMT pillars at their latest office follow-up?'],
              'table_binding':{'computation':outpatient.POPULATION_SQL,
                               'parameters':{k:selected[k] for k in ('site','start','end','as_of')},
                               'checks_passed':['distinct patient membership']}}
    if problem_list:
        location = selected['site'] or 'the contributing network'
        headline = (f"{count} patients with HFrEF on the EHR problem list had a documented, completed office "
                    f"follow-up in {location} from {selected['start']} through {selected['end']}.")
        answer.update(headline=headline, next_questions=[outpatient.WAREHOUSE_REVIEW_QUESTION])
        answer['table_binding']['computation'] = outpatient.PROBLEM_LIST_POPULATION_SQL
        answer['limitations'].append('The EHR problem-list entry was visible by the visit day.')
    receipt = {'route':'tiered_core','version':VERSION,'final_tier':'recipes','steps':[],
               'recipe':{'recipe_id':outpatient.COUNT_RECIPE,'params':selected},
               'selected_outpatient_reviews':population,
               'validation':{'ok':True,'checks':[{'name':'population_matches_count','ok':True}]},
               'new_paid_api_calls':0,'known_api_estimate_usd':0.0,'api_cost_known':True,'frontier_called':False}
    return {'question':question,'route':'tiered_core','answer':answer,'workflow':[],'results':[],'new_paid_api_calls':0,
            'graph':{'interpretation':question,'coverage':'supported_observation','unmet_requirements':[],
                     'nodes':[{'id':'tiered','operation':outpatient.COUNT_RECIPE,'purpose':headline}]},
            'planner_receipt':receipt,
            'planning_economics':{'new_api_estimate_usd':0.0,'known_api_estimate_usd':0.0,
                                  'total_cost_known':True,'scope':'Tiered core model calls only.'},
            'tiered_core':{'final_tier':'recipes','escalations':[]}}


def _hf_population_reasons(question, population, ledger):
    from . import hf_outpatient_review as outpatient
    notes = population['notes']
    pairs = sorted({(row['patient_id'],row['event_date']) for row in notes})
    review = outpatient.run(pairs, _budget(), ledger, selected_notes=notes)
    if review is None:
        return _not_answered(question, 'The selected note set could not be opened for review.')
    result = _hf_outpatient_result(question, pairs, review)
    result['planner_receipt']['selected_outpatient_reviews'] = population
    bound = population['scope']
    result['answer']['facts'] = {'patients_in_review_scope': f'{len(pairs)} distinct patients',
                                 'clinic':bound['site'], 'period':f"{bound['start']} through {bound['end']}",
                                 'snapshot_as_of':bound['as_of']}
    return result


def _hf_outpatient_followup(stack, question, parent, key, scope, ids, ledger):
    from . import hf_outpatient_review as outpatient
    text = ' '.join(question.split())
    warehouse_review = outpatient.WAREHOUSE_REVIEW.fullmatch(text)
    if not warehouse_review and not outpatient.FOLLOWUP.fullmatch(text):
        return None
    receipt = parent.get('planner_receipt') or {}
    population = receipt.get('selected_outpatient_reviews')
    if not population or (receipt.get('recipe') or {}).get('recipe_id') != outpatient.COUNT_RECIPE:
        return None
    allowed = set(ids)
    notes = [row for row in population['notes'] if row['patient_id'] in allowed]
    if {row['patient_id'] for row in notes} != allowed:
        return None
    if warehouse_review:
        if population['scope'].get('phenotype') != 'ehr_problem_list':
            return None
        result = _hf_warehouse_followup(stack, question, {**population,'notes':notes}, ledger)
        operations = ['Read and join the signed notes, lab results, pharmacy fill evidence and inpatient claims for the saved visits.']
    else:
        result = _hf_population_reasons(question, {**population,'notes':notes}, ledger)
        operations = ['Read the latest notes selected in the saved office follow-up count.']
    result['answer']['inherited_evidence_context'] = {'id':key,'source':parent.get('source')}
    result['cohort_transform'] = {'parent_context_id':key,'input_patient_ids':ids,'scope':scope,
                                  'operations':operations}
    if warehouse_review:
        _offer_hf_continuation(question, result)
    return result


def _hf_warehouse_followup(stack, question, population, ledger):
    from . import hf_outpatient_review as outpatient
    token = store.DB_OVERRIDE.set(Path(stack.path) / 'semantic.sqlite3')
    try:
        patients, eligible = outpatient.warehouse_context(population)
        pairs = [(row['patient_id'], row['visit_date']) for row in patients]
        review = outpatient.run(pairs, _budget(), ledger, selected_notes=eligible,
                                allow_live=getattr(stack, 'allow_live', False), screen_first=True)
    except store.RecipeError as exc:
        return _not_answered(question, str(exc))
    finally:
        store.DB_OVERRIDE.reset(token)
    if review is None:
        return _not_answered(question, 'The saved warehouse selection could not be opened for review.')

    return _hf_warehouse_result(question, population['scope'], patients, review)


def _hf_warehouse_result(question, scope, patients, review):
    from . import hf_outpatient_review as outpatient

    pairs = [(row['patient_id'], row['visit_date']) for row in patients]
    result = _hf_outpatient_result(question, pairs, review)
    answer = result['answer']
    by_patient = {}
    for finding in review['rows']:
        by_patient.setdefault(finding['patient_id'], []).append(finding)
    rows, extra_missing = [], []
    decided = set(review['decided'])
    draft_notes = set(review['frontier_draft_note_ids'])
    for patient in patients:
        patient_id = patient['patient_id']
        findings = by_patient.get(patient_id, [])
        selected = {note['record_id'] for note in patient['notes'] if note['signer_verified']}
        if not selected:
            coverage = 'No clinician-signed note established.'
            extra_missing.append(f'{patient_id}: {coverage}')
        elif selected <= decided:
            coverage = 'Signed notes reviewed.'
        elif selected & draft_notes:
            coverage = 'Frontier interpretation available and awaiting confirmation.'
        else:
            coverage = 'Signed notes awaiting interpretation.'
        if selected and any(not note['signer_verified'] for note in patient['notes']):
            coverage += ' Some linked notes lack an eligible signer.'
            extra_missing.append(f'{patient_id}: Some linked notes lack an eligible signer.')
        if not patient['claims_window_observed_through_snapshot']:
            extra_missing.append(f"{patient_id}: The warehouse snapshot ends inside the 30-day claims window.")
        patient['note_read_status'] = coverage
        patient['documented_findings'] = findings
        reasons = [('Frontier draft — ' if item.get('review_status') == 'frontier_draft' else '')
                   + f"{item['pillar']} ({item['temporal_role'].replace('_',' ')}): "
                   f"{item['quote']} [{item['note_id']}]"
                   for item in findings if item['status'] in ('documented_reason','absence_without_reason')]
        labs = [f"{item['concept']} {item['value_censor'] or ''}{item['value']} {item['unit'] or ''} "
                f"on {item['event_date']} [{item['record_id']}]" for item in patient['labs']]
        fills = [f"{item['drug_name']} on {item['event_date']} [{item['record_id']}]" for item in patient['fills']]
        claims = [f"{item['admission_date']} [{item['payer_claim_id']}]" for item in patient['claims']]
        statement = 'Unresolved.'
        if selected and selected <= decided:
            statement = 'No qualifying statement found.'
        elif selected and selected <= (decided | draft_notes):
            statement = 'Frontier review found no qualifying statement. Interpretation awaits confirmation.'
        rows.append({'patient_id':patient_id,'visit_date':patient['visit_date'],
                     'signed_note_review':coverage, 'documented_gdmt': '\n'.join(reasons) or statement,
                     'visit_day_labs':'\n'.join(labs) or 'No eligible result received by the visit day.',
                     'observed_gdmt_fills':'\n'.join(fills) or 'No qualifying fill observed in the received feeds.',
                     'observed_inpatient_claims':'\n'.join(claims) or (
                        'No qualifying claim observed through the partial follow-up window.'
                        if not patient['claims_window_observed_through_snapshot']
                        else 'No qualifying claim observed in the received feeds.')})

    answer['missing'].extend(extra_missing)
    if answer['missing']:
        answer['status'] = 'partial'
    answer.update(table=rows, patient_ids=[row['patient_id'] for row in rows], warehouse_review=patients,
                  headline=f"Reviewed the available chart, lab, pharmacy and claim evidence for {len(rows)} saved patients.")
    if answer['missing']:
        answer['headline'] += ' Some evidence or interpretation remains incomplete.'
    answer['facts'] = {'scope':'Latest documented office follow-up for each saved patient.',
                       'claim_followup':'Observed inpatient claims by patient and admission date.',
                       'snapshot_as_of':scope['as_of']}
    answer['limitations'].extend(['Latest lab date by the visit day. All eligible results tied on date are shown.',
                                  'A fill does not confirm medication use. A lab result does not establish a chart reason.',
                                  'Claims reflect received data only and do not establish visit-related cause or complete capture.'])
    if draft_notes:
        answer['limitations'].append('Frontier interpretations are drafts. Code checked supplied quotes against '
                                     'the selected signed notes. The interpretations still require confirmation.')
    receipt = result['planner_receipt']
    receipt['recipe'] = {'recipe_id':outpatient.WAREHOUSE_RECIPE,'params':scope}
    frontier_steps = [step for step in review['steps'] if step['stage'] == 'frontier_reread']
    if frontier_steps:
        receipt['frontier_called'] = any(step['paid_calls'] for step in frontier_steps)
        receipt['escalations'] = [{'from':'note_reader','to':'frontier','note_ids':step['note_ids'],
                                   'outcome':step['outcome']} for step in frontier_steps]
        result['tiered_core']['escalations'] = receipt['escalations']
    receipt['frontier_draft_note_ids'] = sorted(draft_notes)
    result['planner_receipt']['validation']['ok'] = not answer['missing']
    for check in result['planner_receipt']['validation']['checks']:
        if check['name'] == 'all_selected_notes_confirmed':
            check['ok'] = not review['missing'] and all(
                all(note['signer_verified'] for note in row['notes']) for row in patients)
    result['graph'].update(coverage='partial' if answer['missing'] else 'supported_observation',
                           unmet_requirements=answer['missing'])
    result['graph']['nodes'][0]['operation'] = outpatient.WAREHOUSE_RECIPE
    return result


def _offer_hf_continuation(question, result):
    from ..clinical import clarification

    if clarification.MODE.get() != 'interactive':
        return
    answer = result['answer']
    open_rows = [row for patient in answer.get('warehouse_review', []) for row in patient['documented_findings']
                 if not row.get('checked_by') and row.get('review_status') != 'frontier_draft']
    if not open_rows:
        return
    steps = result['planner_receipt']['steps']
    blocked = any(step.get('outcome') in ('reader_limit','access_blocked','reader_unavailable') for step in steps)
    # A narrowed read is useful only if it changes the timed-out or ambiguous
    # packet. Repeating a failed single-note request is not a clarification.
    targets = {rid for step in steps if step.get('stage') == 'frontier_reread'
               and step.get('outcome') in ('reader_timeout','response_unresolved')
               and len(step.get('note_ids', [])) > 1 for rid in step['note_ids']}
    focus = max((row for row in open_rows if row['status'] == 'attribution unresolved' and row['note_id'] in targets),
                key=lambda row:(row['note_date'],row['note_id']), default=None) if not blocked else None
    options = [
        {'id':'keep_results','label':'Keep warehouse results',
         'meaning':'Finish with the evidence already gathered and the open chart findings.'},
        {'id':'show_notes','label':'Show notes needing review',
         'meaning':'List the exact note references and which parts of the chart review are unresolved.'},
    ]
    if focus:
        options.append({'id':'focus_visit','label':'Read the most recent unresolved note',
                        'meaning':f"Focus on the {focus['note_date']} visit for {focus['patient_id']}."})
    ask = ('Would you like to focus the chart review on the most recent unresolved visit, '
           'inspect the notes needing review, or keep the warehouse results?') if focus else (
           'Would you like the notes that still need review, or are the warehouse results enough for now?')
    outcomes = {step.get('outcome') for step in steps}
    if 'access_blocked' in outcomes or 'reader_limit' in outcomes:
        reason = 'The chart reader is currently unavailable. Your warehouse results are ready.'
    elif 'reader_timeout' in outcomes:
        reason = 'The chart reader timed out. Your warehouse results are ready.'
    else:
        reason = 'The chart review is incomplete. Your warehouse results are ready.'
    spec = clarification.validate({'slot':'remaining_chart_review','kind':'goal',
                                   'question':ask,'reason':reason,'options':options})
    result['clarification_checkpoint'] = {
        'schema':clarification.VERSION,'kind':'tiered','question':question,
        'cohort':answer['patient_ids'],'pause':{'request':spec},'calls':[],
        'retain_answer':True,'options_only':True,
        'tiered':{'kind':'hf_warehouse_review','focus_note_id':focus['note_id'] if focus else None},
    }


def _resume_hf_warehouse(stack, saved, reply):
    from ..deliverables import answer_context
    from . import hf_outpatient_review as outpatient

    original = saved['question']
    retained = answer_context.load(stack.path, saved['retained_answer']['id'], current=True, follow_up=True)
    receipt = retained['planner_receipt']
    scope = receipt['recipe']['params']
    patients = retained['answer']['warehouse_review']
    findings = [row for patient in patients for row in patient['documented_findings']]
    draft_ids = receipt['frontier_draft_note_ids']
    decided = receipt['confirmed_note_ids']
    documents = receipt['screened_note_ids']
    steps, seconds = [], 0.0
    option = reply['option']['id']
    if option == 'focus_visit':
        target = saved['tiered']['focus_note_id']
        note, = (item for patient in patients for item in patient['notes']
                 if item['record_id'] == target and item['signer_verified'])
        if target in decided or target in draft_ids:
            raise ValueError('That chart review is already available in the saved answer.')
        token = store.DB_OVERRIDE.set(Path(stack.path) / 'semantic.sqlite3')
        ledger = getattr(getattr(stack, 'ledger', None), 'path', None) or os.environ.get('AGERE_TIERED_S1_LEDGER')
        try:
            selected = {key:note[key] for key in ('record_id','patient_id','event_date')}
            # Continue the frontier branch without repeating the earlier reader stages.
            fresh = outpatient.run([(note['patient_id'],note['event_date'])], seconds=0, ledger=ledger,
                                    selected_notes=[selected], screen_first=True,
                                    allow_live=getattr(stack, 'allow_live', False))
        finally:
            store.DB_OVERRIDE.reset(token)
        if fresh is not None:
            findings = [row for row in findings if row['note_id'] != target] + fresh['rows']
            draft_ids = sorted(set(draft_ids) | set(fresh['frontier_draft_note_ids']))
            decided = sorted(set(decided) | set(fresh['decided']))
            documents = sorted(set(documents) | set(fresh['documents']))
            steps, seconds = fresh['steps'], fresh['seconds']
    review = {'rows':findings,'steps':steps,'seconds':seconds,'decided':decided,'documents':documents,
              'frontier_draft_note_ids':draft_ids,
              'missing':[row for row in findings if not row.get('checked_by') and row.get('review_status') != 'frontier_draft']}
    result = _hf_warehouse_result(original, scope, patients, review)
    result['cohort_transform'] = {**retained['cohort_transform'], 'parent_context_id':retained['id'],
                                  'operations':['Continue the chart review within the saved warehouse results.']}
    result['answer']['inherited_evidence_context'] = {'id':retained['id'],'source':retained['source']}
    result['planner_receipt']['retained_answer_id'] = retained['id']
    if option == 'show_notes':
        for patient, row in zip(patients, result['answer']['table']):
            sources = [note for note in patient['notes'] if note['record_id'] not in decided]
            row['notes_needing_review'] = '\n'.join(f"{note['record_id']} ({note['event_date']})" for note in sources)
        result['answer']['facts']['review_scope'] = 'Note references for charts that still need review.'
    elif option == 'focus_visit':
        result['answer']['facts']['review_scope'] = f"Focused on the {note['event_date']} visit for {note['patient_id']}."
    return result


def _hf_outpatient_result(question, pairs, review):
    from .hf_outpatient_review import RECIPE
    rows, steps = review['rows'], review['steps']
    reasons = sum(row['status'] == 'documented_reason' and bool(row.get('checked_by')) for row in rows)
    gaps = sum(row['status'] == 'absence_without_reason' and bool(row.get('checked_by')) for row in rows)
    missing = [f"{row['patient_id']} on {row['note_date']}: {row['status']}." for row in review['missing']]
    headline = (f"Confirmed {reasons} documented reasons and {gaps} pillar gaps without a stated reason "
                f"across {len(review['decided'])} selected notes.")
    if missing:
        headline += f" {len(missing)} chart entries need evidence or review."
    usd = sum(step.get('usd') or 0.0 for step in steps)
    calls = sum(step['paid_calls'] for step in steps)
    known = all(step.get('usd') is not None or not step['paid_calls'] for step in steps)
    checks = [{'name':'exact_source_and_decision_binding','ok':True},
              {'name':'all_selected_notes_confirmed','ok':not missing}]
    answer = {'status':'partial' if missing else 'answered', 'answer_type':'table', 'headline':headline,
              'table':rows,'patient_ids':sorted({row['patient_id'] for row in rows if row.get('checked_by')}),
              'verification':'unverified','missing':missing,'sources':[],
              'limitations':['These are documented decisions or reported use at the dates shown. Historical findings '
                             'retain their own dates. Named-agent non-use does not establish the entire current regimen.'],
              'grounding':[f"Office follow-up note checked: {key}" for key in review['decided']]}
    receipt = {'route':'tiered_core','version':VERSION,'final_tier':'recipes',
               'recipe':{'recipe_id':RECIPE,'params':{'patient_dates':pairs}},'steps':steps,
               'escalations':[],'validation':{'ok':not missing,'checks':checks},'new_paid_api_calls':calls,
               'known_api_estimate_usd':usd,'api_cost_known':known,'frontier_called':False,
               'screened_note_ids':review['documents'],'confirmed_note_ids':review['decided']}
    return {'answer':answer,'results':[],'new_paid_api_calls':calls,'workflow':[],'question':question,'route':'tiered_core',
            'graph':{'interpretation':question,'coverage':'partial' if missing else 'supported_observation',
                     'unmet_requirements':missing,'nodes':[{'id':'tiered','operation':RECIPE,'purpose':headline}]},
            'planner_receipt':receipt,
            'planning_economics':{'new_api_estimate_usd':usd if known else None,'known_api_estimate_usd':usd,
                                  'total_cost_known':known,'scope':'Tiered core model calls only.'},
            'tiered_core':{'final_tier':'recipes','seconds':review['seconds'],'escalations':[],
                           'documents':review['documents']}}


def verification(bottle_id):
    """The saved recipe's own record, in a sentence a reviewer can check: who confirmed it and how often it has been re-checked."""
    if not bottle_id: return None
    try:
        from . import upkeep
        bottles = bottle_store.Bottles()
        row = bottles.db.execute('SELECT created, provenance_json FROM bottle WHERE id = ?', (bottle_id,)).fetchone()
        if not row: return None
        st, prov = upkeep.standing(bottles, bottle_id), json.loads(row[1] or '{}')
        last = bottles.db.execute("SELECT MAX(at) FROM bottle_event WHERE bottle_id = ? AND kind LIKE 'check_%'", (bottle_id,)).fetchone()[0]
        uses = st.get('use', 0) + st.get('near_use', 0)
        how = ('confirmed by a second model writing its own query' if prov.get('confirmed_by_second_model') else 'promoted after the regression set showed no loss')
        return (f"Saved recipe {bottle_id}, saved {str(row[0])[:10]}, {how}. Independent re-checks: {st['check_agree']} agreed, {st['check_differ']} disagreed"
                + (f', last on {str(last)[:10]}' if last else ', none yet') + f". Answered {uses} earlier question{'s' if uses != 1 else ''}.")
    except Exception:
        return None


def _readmission_headline(answers):
    """Code writes the summary of a readmission review from the parts' tables, in the record's own words. No model: the
    review turns on which statement belongs to which stay, and that is exactly what a reworded summary can blur."""
    from . import readmission
    tables = [(a.get('table') or []) for a in answers] + [[]] * 5
    stays, stated, follow, risk, labs = tables[:5]
    re = next((r for r in stays if r.get('stay') == 'readmission'), None)
    before = next((r for r in stays if r.get('stay') == 'stay before the readmission'), None)
    if not re: return 'No inpatient admission on that date is on record for this patient.'
    quotes = lambda label, kinds: list(dict.fromkeys(str(r.get('passage')) for r in stated if r.get('stay') == label and r.get('stated_as') in kinds))
    text = f"Admitted {re['admit_date']}" + (f", discharged {re['discharge_date']}" if re.get('discharge_date') not in (None, 'not recorded') else '')
    if before: text += f", {re['days_after_prior_discharge']} days after discharge from the stay of {before['admit_date']} to {before['discharge_date']}"
    text += '. '
    said = quotes('readmission', readmission.ADMISSION_KINDS)
    text += ('Why admitted, as the record states it: ' + '; '.join(f'"{q}"' for q in said[:3]) + '. ') if said else 'No document states why the patient was admitted on that date. '
    earlier = quotes('stay before the readmission', readmission.ADMISSION_KINDS)
    if before and earlier: text += 'The stay before it: ' + '; '.join(f'"{q}"' for q in earlier[:2]) + '. '
    told = quotes('stay before the readmission', ('follow-up instruction',))
    if told: text += 'Discharge instruction: ' + '; '.join(f'"{q}"' for q in told[:2]) + '. '
    seen = {str(r.get('item')): r for r in follow}
    visit = seen.get('outpatient visit within 7 days of discharge')
    if before and visit:
        text += ('Follow-up: an outpatient visit is on record on ' + str(visit.get('first_date')) + ', within 7 days of discharge. ' if visit.get('on_record') == 'yes'
                 else 'Follow-up: no outpatient visit is on record within 7 days of discharge. ')
    facts = {str(r.get('factor')): r.get('on_record') for r in risk}
    if facts:
        needs = [k.split(': ', 1)[1] for k in facts if k.startswith('positive social-need screen: ')]
        text += (f"Risk factors on record: age {facts.get('age')}, {facts.get('chronic conditions on record')} chronic conditions, "
                 f"{facts.get('inpatient admissions in the prior 12 months')} inpatient admissions in the prior 12 months, "
                 f"{facts.get('emergency visits in the prior 6 months')} emergency visits in the prior 6 months"
                 + (', positive social-need screens for ' + ', '.join(needs) if needs else ', no positive social-need screen') + '. ')
    any_lab = next((r for r in labs if r.get('concept') == '(any lab or vital)'), None)
    named = sorted({str(r.get('concept')) for r in labs if r.get('period') == 'readmission' and r.get('concept') != '(any lab or vital)'})
    if any_lab is not None:
        text += ('Labs and vitals during the readmission: ' + ', '.join(named[:8]) + '. ') if named else 'No lab or vital result is on record during the readmission. '
    imaging = quotes('readmission', ('imaging impression',)) + quotes('between the two stays', ('imaging impression',)) + quotes('stay before the readmission', ('imaging impression',))
    text += ('Imaging: ' + '; '.join(f'"{q}"' for q in imaging[:2]) + '. ') if imaging else 'No imaging report is on record around the two stays. '
    directive = [str(r.get('passage')) for r in stated if r.get('stated_as') == 'advance directive or code status']
    text += ('Advance directive or code status: ' + '; '.join(f'"{q}"' for q in directive[:2]) + '.') if directive and not directive[0].startswith('No advance directive') \
        else 'No advance directive or code status is documented anywhere in the record.'
    return text[:1800]


def _combine(question, parts, results, how):
    """One composite result from the parts' results. The existing answer view draws each section."""
    answers = [r['answer'] for r in results]
    missing = [finding for part, a in zip(parts, answers)
               for finding in (a.get('missing') or ([part] if a.get('status') != 'answered' else []))]
    usd = sum(r['planner_receipt']['known_api_estimate_usd'] for r in results) + how['usd']
    calls = sum(r['new_paid_api_calls'] for r in results) + (1 if how['tokens'] else 0)
    tier = max((r['planner_receipt']['final_tier'] for r in results), key=ORDER.index)
    limitations = list(dict.fromkeys(line for a in answers for line in a.get('limitations') or []))
    headline = _readmission_headline(answers) if how['method'].startswith('readmission') and len(answers) >= 3 else ' '.join(str(a.get('headline') or '') for a in answers)[:1200]
    answer = {'status': 'partial' if missing else 'answered', 'answer_type': 'composite', 'headline': headline,
              'sections': [{'title': part, 'answer': a} for part, a in zip(parts, answers)],
              'table': [], 'sources': [], 'missing': missing, 'patient_ids': [],
              'verification': 'checked' if all(a.get('verification') == 'checked' for a in answers) else 'unverified',
              'limitations': [f'The message was read as {len(parts)} separate questions ' + ('(a fixed split made by code); ' if how['method'].endswith('by_code') else '(split by the small model, confirmed by System One); ')
                              + 'each was answered on its own.',
                              *(['This reports what the fill records show and what the notes state. It does not judge what should be prescribed or what dose is tolerated.']
                                if how['method'].startswith('heart_failure') else []),
                              *(['This reports what the stay records show and what the documents state for each admission, each as a quote assigned to its stay by code. '
                                 'It does not judge what caused the readmission or whether it was avoidable.' + (
                                     ' No date was given, so the most recent readmission on record was used.' if how.get('date_from') != 'question' else '')]
                                if how['method'].startswith('readmission') else []), *limitations],
              'facts': {'read_as': f'{len(parts)} separate questions: ' + ' | '.join(parts),
                        **{f'part_{i}': f"{part} — {a['facts'].get('answered_by', '')}" for i, (part, a) in enumerate(zip(parts, answers), 1)}},
              'grounding': [line for a in answers for line in a.get('grounding') or []]}
    nodes = [{**r['graph']['nodes'][0], 'id': f'tiered_{i}', 'purpose': f'Tiered core recipe (executed) for: {part}'} for i, (part, r) in enumerate(zip(parts, results))]
    return {'answer': answer, 'results': [], 'new_paid_api_calls': calls, 'workflow': [], 'question': question, 'route': 'tiered_core',
            'graph': {'interpretation': question, 'coverage': 'partial' if missing else 'supported_observation',
                      'unmet_requirements': missing, 'nodes': nodes},
            'planner_receipt': {'route': 'tiered_core', 'version': VERSION, 'final_tier': tier, 'split': {**how, 'parts': parts},
                                'parts': [r['planner_receipt'] for r in results], 'new_paid_api_calls': calls, 'known_api_estimate_usd': usd,
                                'api_cost_known': True, 'frontier_called': any(r['planner_receipt']['frontier_called'] for r in results)},
            'planning_economics': {'new_api_estimate_usd': usd, 'known_api_estimate_usd': usd, 'total_cost_known': True, 'scope': 'Tiered core model calls only.'},
            'tiered_core': {'final_tier': tier, 'seconds': round(sum(r['tiered_core']['seconds'] for r in results) + how['seconds'], 2), 'parts': len(parts),
                            'escalations': [e for r in results for e in r['tiered_core']['escalations']]}}


def _single(stack, question, cohort=None, takeover_ok=True):
    """One question through the tiers, inside a patient cohort when one is given. -> the app's result dict, or None.
    When a purpose-built method could answer a nearby wording that System One would not accept as the same question,
    that wording is offered on the answer as a next question, so the user can take the exact route in one click."""
    from ..clinical import ask_context
    from . import source_composition, warehouse_gpt
    if cohort is not None:
        ask_context.remember('selected_population', {'patient_count':len(set(cohort))}, cohort=cohort)
    steps = []
    result = None
    if (cohort is None and takeover_ok and source_composition.opted_in_candidate(question)
            and not (warehouse_gpt.subscription_planner(first_line=True) and warehouse_gpt.registered_scope(None))):
        s1_ledger = getattr(getattr(stack, 'ledger', None), 'path', None) or os.environ.get('AGERE_TIERED_S1_LEDGER')
        result = source_composition.answer(question, s1_ledger, steps)
    near = {}
    if result is None:
        result = _climb(stack, question, cohort, takeover_ok, near)
    if result is not None and steps:
        receipt = result['planner_receipt']
        receipt['steps'] = [*steps, *receipt.get('steps', [])]
        calls, usd = _paid_steps(steps), sum(step['usd'] for step in steps)
        result['new_paid_api_calls'] = receipt['new_paid_api_calls'] = (result.get('new_paid_api_calls') or 0) + calls
        receipt['known_api_estimate_usd'] = (receipt.get('known_api_estimate_usd') or 0) + usd
        economics = result.setdefault('planning_economics', {})
        for field in ('new_api_estimate_usd', 'known_api_estimate_usd'):
            economics[field] = (economics.get(field) or 0) + usd
    from . import shadow
    k = shadow.kind(result)
    if k and shadow.disabled(k):
        # The shadow comparison measured this route below the LLM alone for this kind of question: it is switched off for
        # the kind, and the last rung (the LLM-alone configuration) answers instead.
        receipt = result.get('planner_receipt') or {}
        result = _takeover(question, cohort, {'status': 'unanswered', 'steps': receipt.get('steps') or [], 'seconds': (result.get('tiered_core') or {}).get('seconds', 0.0),
                                              'escalations': (receipt.get('escalations') or []) + [{'from': k, 'reason': 'route switched off for this kind of question by the shadow comparison'}],
                                              'missing': 'The cheaper route for this kind of question is switched off because live comparisons showed it less accurate than a direct answer.'}) \
            if takeover_ok else None
        if result is not None: result['tiered_core']['switched_off'] = {'kind': k, **shadow.standing(k)}
    elif k:
        shadow.sample(question, result, cohort)
    answer = (result or {}).get('answer') or {}
    if near.get('restated') and answer.get('status') in ('answered', 'partial') and (result.get('tiered_core') or {}).get('final_tier') in ('llm', 'analyst', 'takeover'):
        answer['next_questions'] = [near['restated'], *[q for q in answer.get('next_questions') or [] if q != near['restated']]][:4]
        answer.setdefault('facts', {})['a_built_in_method_answers_a_nearby_question'] = (
            f'"{near["restated"]}" runs the {str(near.get("picked")).replace("_", " ")} method, computed by code. It was not used here because it is not exactly what you asked.')
    return result


def _climb(stack, question, cohort, takeover_ok, near):
    s1_ledger = getattr(getattr(stack, 'ledger', None), 'path', None) or os.environ.get('AGERE_TIERED_S1_LEDGER')
    bottles = bottle_store.Bottles()
    assist, prefer = False, None
    from . import analyst as _an, certified, takeover
    documentary = _an.asks_documents(question)
    certified_measure = cohort is None and certified.annual_recipe(question)
    from ..clinical import ask_context
    personal_chart = cohort is not None and len(cohort) == 1 and any(
        obs['kind'] == 'selected_patient_chart' for obs in ask_context.scoped_observations(cohort))
    from . import warehouse_prompt
    focused = warehouse_prompt.focused_tables(question)
    if personal_chart and os.environ.get('AGERE_TIERED_SOURCE_PACKETS') == 'on':
        from . import chart_packets
        if chart_packets.paired_pressure(question):
            from contextlib import closing
            import time
            started=time.monotonic()
            with closing(store.connect(cohort)) as db:
                packet=chart_packets.latest_pressure(question,db,cohort[0])
            if packet:
                result={'columns':packet['columns'],'rows':packet['rows'],'final_tier':'methods',
                    'status':'answered','steps':[],'escalations':[],'seconds':round(time.monotonic()-started,3),
                    'validation':{'ok':True,'checks':[{'name':'paired_chart_date_and_unit','ok':True}]},
                    'recipe':{'sql':packet['sql'],'params':packet['params']}}
                ledger_store.Ledger().write('app_method',question,result,config={'cohort_patients':1})
                rendered=_render_outcome(question,cohort,result)
                rendered['answer']['headline']=packet['headline']
                return rendered
        focused = focused or chart_packets.kind(question)
    from . import warehouse_gpt
    if (takeover_ok and warehouse_gpt.subscription_planner(first_line=True)
            and warehouse_gpt.registered_scope(cohort, personal_chart)):
        outcome = {'steps':[], 'escalations':[], 'seconds':0}
        from contextlib import closing
        from . import bound_evidence, methods, near as near_match, recipes, registered_documents, structured_source
        from ..clinical import patient_ids, routing_proposals
        from time import monotonic
        started = monotonic()
        # Match the whole request. The router enforces reviewed definitions, source
        # version, customer corrections, promoted recipes and result validation.
        if certified_measure or bottles.match(question) or recipes.match(question):
            outcome = router.answer(question, tiers=('bottles','recipes'), bottles=bottles, cohort=cohort,
                                    s1_ledger=s1_ledger, bottle_new=False, ask_first=_interactive(stack))
            if outcome['status'] == 'answered':
                return _render_outcome(question,cohort,outcome)
            if outcome['status'] == 'needs_clarification':
                options = [{'id':r['id'],'label':r['label'],'meaning':r.get('meaning') or r['question']}
                           for r in outcome['readings']]
                return _clarify(stack, question, 'reading', outcome['ask'], 'Choose the intended definition.',
                                options, steps=outcome['steps'], seconds=outcome['seconds'], cohort=cohort)
            recipe = outcome.get('recipe') or {}
            if recipe.get('sql') and outcome.get('columns') and not recipe.get('read'):
                ask_context.query_result(recipe['sql'], recipe.get('params') or {}, outcome['columns'],
                                         outcome.get('rows') or [], cohort)
            if outcome.get('documents'):
                ask_context.remember('specialist_document_findings', {'read':recipe.get('read'),
                    'documents':outcome['documents'][:20], 'total':len(outcome['documents'])},cohort=cohort)
        if cohort is None and not registered_documents.public_request(question):
            direct = structured_source.answer(question,native_only=True)
            if direct is not None:
                return direct
        label, hint = routing_proposals.decide(question,getattr(getattr(stack,'retriever',None),'encoder',None))
        routing_step = {**hint,'tier':'trained_router'}
        outcome['steps'].append(routing_step)
        if cohort is None and registered_documents.public_request(question):
            with closing(store.connect()) as db:
                selected = registered_documents.attempt(question,db,outcome['steps'],proposal=label,public_only=True)
            if selected is not None:
                routing_step['dispatch'] = 'registered_document_read'
                selected['new_paid_api_calls'] = _paid_steps(outcome['steps'])
                selected['planner_receipt']['new_paid_api_calls'] = selected['new_paid_api_calls']
                return selected
            reason = 'The request concerns a published policy. Keep the answer scoped to the original public documents.'
            ask_context.remember('routing_decision',{'reason':reason},cohort=cohort)
            outcome.update(generalist_first=True,missing=reason)
            return _takeover(question,cohort,outcome,stack=stack)
        named_subject = cohort is not None or any(
            ref['status'] == 'found' for ref in patient_ids.find(store.path(),question))
        lookup = bound_evidence.finalized_measurement_request(question) if cohort is None else None
        if lookup:
            with closing(store.connect()) as db:
                try:
                    packet = bound_evidence.finalized_measurements(db, lookup)
                except (ValueError,store.RecipeError):
                    packet = None
            if packet:
                ask_context.query_result(packet['sql'],packet['params'],packet['columns'],packet['rows'],cohort)
                outcome.update(status='answered',final_tier='methods',seconds=round(monotonic()-started,3),
                               columns=packet['columns'],rows=packet['rows'],recipe={'sql':packet['sql'],'params':packet['params']},
                               validation={'ok':True,'checks':[{'name':'all_requested_final_measurements_before_cutoff','ok':True}]})
                ledger_store.Ledger().write('app_method',question,outcome,config={'operator':'latest finalized measurements'})
                result = _render_outcome(question,cohort,outcome)
                result['answer']['headline'] = packet['computed_report']
                result['planner_receipt']['operators'] = ['Latest finalized measurements before the visit']
                return result
        if not named_subject and not documentary and not focused and methods.claims(stack,question,bottles):
            found = methods.plan(stack,question)
            if found and not found[0].get('unmet_requirements'):
                if label in found[2]:
                    routing_step['dispatch'] = label
                detail = {}
                result = _method(stack,question,s1_ledger=s1_ledger,note=detail)
                if result and result['answer'].get('status') == 'answered':
                    receipt = result['planner_receipt']
                    receipt['steps'] = [*outcome['steps'],*receipt['steps']]
                    return result
                if result:
                    partial = result['answer']
                    ask_context.remember('partial_method',{'methods':found[2],'finding':partial.get('headline'),
                        'missing':partial.get('missing',[]),'rows':(partial.get('table') or [])[:8],
                        'total_rows':len(partial.get('table') or [])},cohort=cohort)
                outcome['steps'].extend((result or {}).get('planner_receipt',{}).get('steps',[]) or detail.get('steps',[]))
        if cohort is None and not documentary and near_match.enabled() and near_match.shortlist(question,bottles):
            reused = router.answer(question,tiers=('near',),bottles=bottles,s1_ledger=s1_ledger,
                                   bottle_new=False,ask_first=_interactive(stack))
            if reused['status']=='answered':
                return _render_outcome(question,cohort,reused)
            outcome['steps'].extend(reused['steps'])
            outcome['escalations'].extend(reused['escalations'])
        if cohort is None:
            from . import capability_router, event_facts
            # Hand uncompiled SQL requests to the scoped analyst. A model-written
            # one-query shortcut cannot complete the request before independent review.
            scoped = capability_router.dispatch(question, steps=outcome['steps'], s1_ledger=s1_ledger)
            if scoped is not None:
                receipt = scoped['planner_receipt']
                receipt['steps'] = [*outcome['steps'],*receipt.get('steps',[])]
                if receipt.get('final_tier') == 'source_composition':
                    receipt['new_paid_api_calls'] = scoped['new_paid_api_calls'] = _paid_steps(receipt['steps'])
                    usd = sum(s.get('usd') or 0 for s in receipt['steps'])
                    receipt['known_api_estimate_usd'] = usd
                    scoped['planning_economics'].update(known_api_estimate_usd=usd, new_api_estimate_usd=usd)
                return scoped
            with closing(store.connect()) as db:
                selected = registered_documents.attempt(question,db,outcome['steps'],proposal=label)
            if selected is not None:
                routing_step['dispatch'] = 'registered_document_read'
                selected['new_paid_api_calls'] = _paid_steps(outcome['steps'])
                selected['planner_receipt']['new_paid_api_calls'] = selected['new_paid_api_calls']
                return selected
            selected = event_facts.answer(question)
            if selected is not None:
                receipt = selected['planner_receipt']
                receipt['steps'] = [*outcome['steps'],*receipt.get('steps',[])]
                return selected
        if label:
            ask_context.remember('trained_routing_hint',{'candidate_operator':label,
                'note':'Use only if the operator preserves the exact subject, requested findings and source evidence.'},cohort=cohort)
        ask_context.remember('routing_decision',{'reason':'No local operation completed the original request. '
                             'Passed the question and its scoped evidence to the conversational planner.'},cohort=cohort)
        outcome['generalist_first'] = True
        return _takeover(question, cohort, outcome, stack=stack)
    if cohort is None and focused and os.environ.get('AGERE_TIERED_SOURCE_PACKETS') == 'on' and 'committee' in question.lower():
        from . import clinical_packets
        from contextlib import closing
        with closing(store.connect()) as db:
            missing=clinical_packets.missing_review_register(question,db)
        if missing:
            result=_needs_input(question,['a linked committee review and its disposition for every eligible return'])
            result['answer']['headline']=missing
            result['answer']['grounding']=['Connected warehouse table and column inventory and received record stream inventory.']
            return result
    direct = (takeover_ok and takeover.enabled() and (focused or
              (not documentary and (personal_chart or os.environ.get('AGERE_TIERED_DIRECT_STRUCTURED') == 'on'))))
    if takeover_ok and takeover.enabled() and os.environ.get('AGERE_GPT_WAREHOUSE_CONFIG'):
        from . import warehouse_gpt
        if warehouse_gpt.registered_scope(cohort, personal_chart):
            # One planner owns the source reads. It can send an executed document
            # selection to System One without paying a separate generalist to plan it.
            direct = not certified_measure
    # A question about what documents say is answered by reading them. The built-in methods compute from structured
    # tables, so one cannot answer it, however close its vocabulary (scale_v4 P02 re-run: "how many office follow-up notes
    # say the patient has trouble getting to appointments" was claimed by the social-needs referral method and returned
    # transport referrals, not notes). It goes to the reading tiers instead.
    if cohort is None and not documentary and not certified_measure and not focused:
        from . import methods
        from ..clinical import contract_performance
        if 'contract' in question.lower() or 'settlement' in question.lower() or 'shared' in question.lower():
            from contextlib import closing
            with closing(store.connect()) as db:
                missing = contract_performance.missing_settlement_inputs(question, db)
            if missing:
                return _needs_input(question, missing)
        if methods.claims(stack, question, bottles):
            note = {}
            done = _method(stack, question, s1_ledger=s1_ledger, note=note)
            if done is not None: return done
            prefer = note.get('other')  # System One picked a neighbouring method over the one the compiler named
            assist = bool(prefer) and methods.worth_asking(stack, question, bottles, redirected=True)
        else:
            wanted = methods.needs(stack, question, bottles)
            if wanted and _interactive(stack):
                return _clarify(stack, question, 'needs_input', 'This needs information that is not in the data: ' + '; '.join(wanted) + '. Type it below, or choose how to go on.',
                                'Code recognised which analysis this asks for; it cannot run without these inputs, and no model was asked to guess them.',
                                [{'id': 'without', 'label': 'Answer without it', 'meaning': 'Give the best answer the warehouse supports and say what could not be computed'},
                                 {'id': 'explain', 'label': 'Explain what is needed', 'meaning': 'Describe each missing input and where it usually comes from'}],
                                context={'wanted': wanted})
            if wanted: return _needs_input(question, wanted)
            from . import warehouse_prompt
            assist = not warehouse_prompt.families(question) and methods.worth_asking(stack, question, bottles)
    try:
        # A question in the vocabulary of the analysis methods goes through the cheap tiers first, then the methods rung
        # (small model restates, code and System One check), and only then to a recipe written by the frontier model.
        ask_first = cohort is None and _interactive(stack)   # a person is in the conversation: an unclear question goes back to them
        planner, tiers = _planner(), _tiers()
        if direct:
            assist, tiers = False, ('bottles', 'recipes')
        outcome = router.answer(question, tiers=tuple(t for t in tiers if t != planner) if assist else tiers, bottles=bottles, bottle_new=not ledger_store.hosted(),
                                s1_ledger=s1_ledger, cohort=cohort, ask_first=ask_first)
        if assist and outcome['status'] not in ('answered', 'needs_clarification'):
            try:
                restated, how = methods.assisted(stack, question, s1_ledger, prefer=prefer)
            except Exception as exc:
                if 'limit' in str(exc).lower(): raise
                restated, how = None, None
            if restated:
                done = _method(stack, question, restated=restated, how=how)
                if done is not None: return done
            elif how:
                if how.get('method') == 'restatement_not_confirmed' and how.get('restated'): near.update(restated=how['restated'], picked=how.get('picked'))
                ledger_store.Ledger().write('app_method', question, {'status': 'declined', 'final_tier': None, 'steps': [how], 'seconds': how['seconds'],
                                                                     'validation': {'ok': False, 'reason': how['method']}, 'recipe': None}, config={'tiers': list(ORDER)})
            later = router.answer(question, tiers=(planner,), bottles=bottles, bottle_new=not ledger_store.hosted(), s1_ledger=s1_ledger, cohort=cohort,
                                  ask_first=ask_first)
            outcome = {**later, 'steps': outcome['steps'] + ([how] if how else []) + later['steps'], 'escalations': outcome['escalations'] + later['escalations'],
                       'seconds': round(outcome['seconds'] + (how['seconds'] if how else 0.0) + later['seconds'], 2)}
        outcome = _positive_evidence(question, outcome, bottles, s1_ledger, cohort, ask_first)
    except Exception as exc:  # the bridge never blocks a question: any failure falls through to the existing path
        if 'limit' in str(exc).lower(): raise
        return None
    if isinstance(outcome.get('bottled'), int):
        from . import learn
        if learn.auto_enabled():
            learn.spawn_auto()
    ledger_store.Ledger().write('app', question, outcome, config={'tiers': list(_tiers()), **({'cohort_patients': len(cohort)} if cohort is not None else {})})
    if outcome['status'] == 'unsupported':
        response = _not_answered(question, outcome['missing'])
        response['planner_receipt'].update(final_tier=outcome['final_tier'], recipe=outcome['recipe'],
                                           steps=outcome['steps'], validation=outcome['validation'], escalations=outcome['escalations'])
        response['tiered_core'].update(final_tier=outcome['final_tier'], seconds=outcome['seconds'], escalations=outcome['escalations'])
        return response
    if outcome['status'] == 'needs_clarification':   # unclear, and a person is here: ask them before computing anything
        from . import clarify
        held = _converse(stack, question, clarify.begin(question, outcome['readings'], **({'cohort':cohort} if cohort is not None else {})), outcome['steps'], outcome['seconds'], cohort=cohort)
        if held is not None: return held   # a language model holds the conversation; without one, the one-card question below
        options = [{'id': r['id'], 'label': r['label'], 'meaning': r.get('meaning') or r['question']} for r in outcome['readings']]
        return _clarify(stack, question, 'reading', outcome['ask'],
                        'The question can be read more than one way and nothing in it or in the governed definitions settles which; '
                        'Agere asks rather than guesses. Pick one, or type what you mean.', options,
                        context={'questions': {r['id']: r['question'] for r in outcome['readings']}}, cohort=cohort, steps=outcome['steps'], seconds=outcome['seconds'])
    if outcome['status'] == 'needs_choice':   # two plain readings with different answers (readings.py): the user picks
        outcome = _two_readings(stack, question, outcome, cohort)
        if 'answer' in outcome: return outcome
    if outcome['status'] != 'answered':
        if not takeover_ok: return None
        if direct:
            outcome['escalations'].append({'from': 'routing', 'reason': 'Structured question went directly from checked recipes to the read-only frontier tool loop.'})
        asking = cohort is None and _interactive(stack)
        wide = next((e['reason'] for e in outcome.get('escalations') or [] if 'documents; this tier reads at most' in str(e.get('reason'))), None)
        if asking and wide:   # the answer is in more documents than can be read: the person narrows it, nothing is guessed
            from . import clarify
            held = _converse(stack, question, clarify.begin(question, [{'id': 'reading1', 'label': 'As asked', 'question': question}],
                                                            why='Answering needs reading the documents, and as asked it covers too many to read ('
                                                                + wide.replace('execution error: ', '') + '). Ask the person to narrow it: the period, '
                                                                'the kind of note or document, the facility or the patient group.'),
                             outcome['steps'], outcome['seconds'])
            if held is not None: return held
        done = _takeover(question, cohort, outcome, stack=stack if asking else None)
        if done is not None or not asking: return done
        # Nothing answered and a person is here: talk it through with them (clarify.py), never a dead end; the menu of
        # closest analyses only when no model can hold the conversation.
        from . import clarify
        held = _converse(stack, question, clarify.begin(question, [{'id': 'reading1', 'label': 'As asked', 'question': question}]),
                         outcome['steps'], outcome['seconds'])
        return held if held is not None else _closest(stack, question)
    return _render_outcome(question, cohort, outcome)


def _render_outcome(question, cohort, outcome):
    columns, rows, tier = outcome['columns'], outcome['rows'], outcome['final_tier']
    usd = sum(s.get('usd', 0.0) for s in outcome['steps'])
    calls = _paid_steps(outcome['steps'])
    recipe = outcome['recipe'] or {}
    checks = ', '.join(c['name'].replace('_', ' ') for c in outcome['validation']['checks'])
    documents = outcome.get('documents') or []
    read_by = {}
    for d in documents: read_by[d.get('by')] = read_by.get(d.get('by'), 0) + 1
    statement = str((recipe.get('read') or {}).get('statement') or '')
    for name, value in (recipe.get('params') or {}).items():
        statement = statement.replace('{' + name + '}', str(value.get('value') if isinstance(value, dict) else value))
    reader_names = {'system1': 'System One', 'slm': 'the small model', 'llm': 'the frontier model'}
    agreement = outcome.get('agreement') or {}
    from . import narrative
    summary = narrative.by_code(columns, rows, recipe.get('read'), statement, reconciled_total=recipe.get('reconciled_total'))
    answer = {'status': 'answered', 'answer_type': 'table', 'headline': summary,
              'table': [dict(zip(columns, r)) for r in rows], 'sources': [], 'missing': [], 'patient_ids': [],
              # A recipe the frontier model has just written passed structural checks only; it is not called checked.
              # Document judgments are model readings, so an answer that rests on them is not called checked either.
              'verification': 'unverified' if tier == 'llm' or documents or (tier == 'analyst' and not agreement.get('agree')) else 'checked',
              'limitations': [f'Answered by the tiered core using {TIER_NAMES[tier]}. ' + (
                                  f"{len(documents)} documents were selected by SQL and each was read against: \"{statement}\" "
                                  + 'Read by ' + ', '.join(f'{reader_names.get(k, k)} ({n})' for k, n in read_by.items()) + '. Code counted the readings.'
                                  if documents else 'Every number was computed by SQL on the semantic layer.'),
                              f'Deterministic checks passed: {checks}. These check structure, period and totals, not clinical meaning.',
                              *(['This recipe was written by the frontier model for this question and is not yet confirmed against a reference answer.']
                                if tier == 'llm' else []),
                              *([(('No second method was run; ' + str(agreement.get('detail')) + '.') if agreement.get('agree') is None and not agreement.get('kept_after_review') else
                                  'An independent method (a second model writing its own plan without seeing this one) '
                                  + ('reached the same answer.' if agreement.get('agree') else 'did not reach the same answer; the top-tier model reviewed both and kept this plan: '
                                     + str(agreement.get('kept_after_review'))))
                                 + {'yes': ' System One judged that the result answers the question as asked.', 'no': ' System One judged that it may not answer the question as asked.'}.get(agreement.get('system_one_confirms'), '')]
                                if tier == 'analyst' else [])]}
    if recipe.get('compiled_workflow') == 'received_care_review_records':
        from .care_review_workflows import source_ids
        answer['sources'] = source_ids(columns,rows)
    from . import linked_lifecycles
    linked_lifecycles.cite(answer,recipe.get('compiled_workflow'),columns,rows)
    if (recipe.get('read') or {}).get('mode') == 'extract' and not rows:
        requested = recipe['read'].get('value') or question
        answer.update(status='partial', headline='The selected records did not yield a source quote that answers the requested finding.',
                      missing=[requested])
    sql = store.portable(recipe.get('sql', ''), cohort, recipe.get('params'))  # saved with the answer, so it must run on the semantic layer as it is
    # Shown by the existing answer view with no view change: facts as key findings, grounding as evidence used,
    # table_binding as the computation.
    models_used = ', '.join(dict.fromkeys(str(s['model']) for s in outcome['steps'] if s.get('model'))) or 'none'
    answer['facts'] = {'answered_by': f"{TIER_NAMES[tier][0].upper() + TIER_NAMES[tier][1:]}. {outcome['seconds']} seconds, "
                                      f"${usd:.4f} in model calls (models used: {models_used})."}
    verified = verification(recipe.get('bottle_id')) if tier in ('bottles', 'near') else None
    if verified: answer['facts']['verification'] = verified
    from . import catalogue
    rule = catalogue.stated(question) if catalogue.enabled() else None
    if rule: answer['facts']['definitions_used'] = rule
    if recipe.get('certified_definition'):
        answer['facts']['certified_measure'] = recipe['certified_definition']
    from . import knowledge
    clinical = knowledge.stated(question)   # the cited clinical definitions the answer relied on
    if clinical:
        answer['facts']['clinical_definitions_used'] = clinical
        citations = knowledge.cited(question)
        answer['sources'] = answer['sources'] + [f"{s['citation']}: {s['title']} ({s['url']})" for c in citations for s in c['sources']]
        education = [s['citation']+' ('+s['url']+')' for c in citations for s in c.get('educational_references', [])]
        if education:
            answer['facts']['educational_references'] = '\n'.join(dict.fromkeys(education))
    checked = outcome.get('readings_checked') or {}
    if checked.get('agree'):
        answer['facts']['two_readings'] = f"This question can be read as {' or '.join(r.lower() for r in checked['readings'])}; both were computed and give the same answer."
    elif checked.get('voi'):   # value-of-information candidate: the readings differ too little to be worth asking
        others = '; '.join(f"{x['label'].lower()}: {x['rows'][0][-1] if x['rows'] else 'none'}" for x in checked.get('others') or [])
        answer['facts']['two_readings'] = (f"This question can be read more than one way. The readings differ too little to change the answer, so Agere "
                                           f"did not ask: shown as \"{checked['answered_as'].lower()}\"; the other reading gives {others}.")
    elif checked.get('answered_as'):
        answer['facts']['two_readings'] = f"This question can be read more than one way; only the reading \"{checked['answered_as'].lower()}\" could be answered, and that is what is shown."
    elif outcome.get('two_readings'):
        answer['facts']['two_readings'] = outcome['two_readings']
    answer['facts']['summary_written_by'] = 'Code wrote the summary from the result table.'
    if documents:
        said = {'yes': 'gives it' if (recipe.get('read') or {}).get('mode') == 'extract' else 'states it', 'no': 'does not', None: 'undecided'}
        answer['facts']['documents_read'] = (f'{len(documents)} documents were selected by SQL and each was read against: "{statement}" '
                                             + 'Read by ' + ', '.join(f'{reader_names.get(k, k)} ({n})' for k, n in read_by.items()) + '.')
        answer['grounding'] = [f"{d['record_id']}: {said[d.get('label')]}" + (f" (read by {reader_names.get(d.get('by'), d.get('by'))})" if d.get('by') else '')
                               + (f" — value \"{d['value']}\"" if d.get('value') else '') + (f" — \"{' '.join(d['quote'].split())[:200]}\"" if d.get('quote') else '')
                               for d in (documents if len(documents) <= MAX_GROUNDING else sorted(documents, key=lambda d: d.get('label') != 'yes')[:MAX_GROUNDING])]
        if len(documents) > MAX_GROUNDING:
            answer['grounding'].append(f'... and {len(documents) - MAX_GROUNDING} more documents read, not listed here (documents that state it are listed first).')
    # A one-number answer is shown as that number, not as "1 returned row".
    if len(rows) == 1 and (recipe.get('read') or {}).get('mode') == 'count' and not recipe['read'].get('group'):
        if (recipe.get('answer') or {}).get('column') == 'patients_stating' and 'patients_stating' in columns:
            answer.update({'answer_type': 'count', 'count': rows[0][columns.index('patients_stating')], 'unit': f' patients, from {rows[0][0]} documents read'})
        else:
            answer.update({'answer_type': 'count', 'count': rows[0][1], 'unit': f' documents stating it, of {rows[0][0]} read'})
    elif len(rows) == 1 and len(columns) == 1 and isinstance(rows[0][0], (int, float)) and not isinstance(rows[0][0], bool):
        answer.update({'answer_type': 'count' if isinstance(rows[0][0], int) else 'value', 'count' if isinstance(rows[0][0], int) else 'value': rows[0][0],
                       'unit': ' ' + columns[0].replace('_', ' ')})  # the view prints the unit straight after the number
    answer['table_binding'] = {'computation': sql, 'parameters': recipe.get('params') or {}, **({'reading': recipe['read']} if recipe.get('read') else {}),
                               'checks_passed': [c['name'] for c in outcome['validation']['checks']]}
    return {'answer': answer, 'results': [], 'new_paid_api_calls': calls, 'workflow': [], 'question': question, 'route': 'tiered_core',
            'graph': {'interpretation': question, 'coverage': 'partial' if answer['missing'] else 'supported_observation',
                      'unmet_requirements': answer['missing'],
                      'nodes': [{'id': 'tiered_0', 'operation': 'sql', 'inputs': [], 'parameters': {'query': sql, 'returns': 'table'},
                                 'purpose': 'Tiered core recipe (executed)'}]},
            'planner_receipt': {'route': 'tiered_core', 'version': VERSION, 'final_tier': tier, 'recipe': recipe, 'steps': outcome['steps'],
                                'escalations': outcome['escalations'], 'validation': outcome['validation'], 'new_paid_api_calls': calls,
                                'known_api_estimate_usd': usd, 'api_cost_known': True, 'frontier_called': tier in ('llm', 'analyst'),
                                'narrative': {'by': 'code', 'usd': 0.0, 'tokens': 0},
                                **({'analyst': outcome['analyst'], 'agreement': agreement} if outcome.get('analyst') else {})},
            'planning_economics': {'new_api_estimate_usd': usd, 'known_api_estimate_usd': usd, 'total_cost_known': True,
                                   'scope': 'Tiered core model calls only.'},
            'tiered_core': {'final_tier': tier, 'seconds': outcome['seconds'], 'escalations': outcome['escalations'], 'bottled': outcome.get('bottled'),
                            **({'documents': documents} if documents else {})}}


def _positive_evidence(question, outcome, bottles, s1_ledger, cohort, ask_first):
    """A cheap answer stands only with positive evidence (Mike 2026-11-17). An answer from a recipe a model chose and filled
    (the small-model and near-match rungs) must also be judged by System One to answer the question as asked; when System One
    says it does not, the question goes to the planner rung instead. Verified routes (saved promoted recipes, built-in recipes
    matched by code) and the planner's own checks are unchanged."""
    if outcome.get('status') != 'answered' or outcome.get('final_tier') not in ('slm', 'near') or _planner() != 'analyst': return outcome
    from . import analyst
    db = store.connect(cohort)
    try:
        label, step = analyst.confirms(question, outcome.get('recipe') or {}, outcome.get('columns'), outcome.get('rows'), s1_ledger, store.as_of(db))
    finally:
        db.close()
    if label == 'yes':   # positive evidence: System One must confirm it, not merely fail to object (scale_v4 M02 read 3 of 290 notes)
        return {**outcome, 'steps': outcome['steps'] + [step]}
    later = router.answer(question, tiers=('analyst',), bottles=bottles, bottle_new=not ledger_store.hosted(), s1_ledger=s1_ledger, cohort=cohort, ask_first=ask_first)
    return {**later, 'steps': outcome['steps'] + [step] + later['steps'],
            'escalations': outcome['escalations'] + [{'from': outcome['final_tier'], 'reason': 'System One judged the cheap answer does not answer the question as asked'}] + later['escalations'],
            'seconds': round(outcome['seconds'] + later['seconds'], 2)}


def _method(stack, question, restated=None, how=None, s1_ledger=None, note=None):
    """An analysis method of the wider application answers (methods.py). Code named the method from the question, or from
    a restatement the small model wrote and System One confirmed; code ran it. -> result or None."""
    from . import methods
    steps = [how] if how else []
    if restated is None:  # the compiler named the method from the user's own words: System One may still say it does not fit
        found = methods.plan(stack, question)
        ok, step = methods.fits(stack, question, found[2], s1_ledger) if found else (False, None)
        if step and step.get('label'): steps.append(step)
        if note is not None: note['steps'] = steps
        if not ok:
            if note is not None and step and step.get('other'): note['other'] = step['other']
            ledger_store.Ledger().write('app_method', question, {'status': 'declined', 'final_tier': None, 'steps': steps, 'seconds': step['seconds'] if step else 0.0,
                                                                 'validation': {'ok': False, 'reason': 'system_one_says_method_does_not_fit'},
                                                                 'recipe': {'methods': found[2] if found else []}}, config={'tiers': list(ORDER)})
            return None
    got = methods.run(stack, restated or question)
    if got is None: return None
    usd, calls = sum(s.get('usd', 0.0) for s in steps), _paid_steps(steps)
    got['seconds'] = round(got['seconds'] + sum(s.get('seconds', 0.0) for s in steps), 2)
    named = ', '.join(m.replace('_', ' ') for m in got['methods'])
    if 'result' not in got:
        import sys
        print(f"tiered method declined: {got['declined']}", file=sys.stderr, flush=True)
        ledger_store.Ledger().write('app_method', question, {'status': 'declined', 'final_tier': None, 'steps': steps, 'seconds': got['seconds'],
                                                             'validation': {'ok': False, 'reason': got['declined']}, 'recipe': {'methods': got['methods']}},
                                    config={'tiers': list(ORDER)})
        return None
    result = got['result']
    answer = dict(result['answer'])
    table = answer.get('table') or []
    columns = list(table[0]) if table and isinstance(table[0], dict) else []
    ledger_store.Ledger().write('app_method', question, {'status': 'answered', 'final_tier': 'methods', 'steps': steps, 'seconds': got['seconds'],
                                                         'validation': {'ok': True, 'checks': [{'name': 'method_named_by_code', 'ok': True}]},
                                                         'recipe': {'methods': got['methods']}, 'columns': columns,
                                                         'rows': [[r.get(c) for c in columns] for r in table[:50]]},
                                config={'tiers': list(ORDER)})
    models_used = ', '.join(dict.fromkeys(str(s['model']) for s in steps if s.get('model'))) or 'none'
    answer['facts'] = {**(answer.get('facts') or {}),
                       'answered_by': f"{TIER_NAMES['methods'][0].upper() + TIER_NAMES['methods'][1:]}: {named}. {got['seconds']} seconds, ${usd:.4f} in model calls (models used: {models_used})."}
    chosen = ('The wording was not one the code recognises, so the small model restated the question as: "' + restated + '". Code checked that the restatement adds no '
              'number or period and that it names this method; System One confirmed it asks the same thing.'
              if restated else 'Code read the question and chose the method' + ('; System One confirmed the method fits the question.' if calls else '.'))
    answer['limitations'] = [f'Answered by the tiered core using {TIER_NAMES["methods"]} ({named}). {chosen} Code ran the method on the warehouse; no model computed any figure.',
                             'The method states its own assumptions below. Forecasts, simulations and estimated effects are model outputs under those assumptions, not measured facts.',
                             *(answer.get('limitations') or [])]
    if restated: answer['verification'] = 'unverified'  # the choice of method rests on a model restatement, so it is not called checked
    try:  # related analyses the stack can run next, offered as questions (code only)
        menu = methods._menu(stack)
        near = [op for op in methods.shortlist(stack, restated or question, k=4) if op not in got['methods'] and menu['examples'].get(op)][:2]
        if near:
            answer['next_questions'] = [menu['examples'][op][0] for op in near]
            answer['facts']['you_could_ask_next'] = ' / '.join(answer['next_questions'])
    except Exception:
        pass
    return {**result, 'answer': answer, 'question': question, 'route': 'tiered_core', 'new_paid_api_calls': calls,
            'planner_receipt': {'route': 'tiered_core', 'version': VERSION, 'final_tier': 'methods', 'recipe': {'methods': got['methods'], **({'restated': restated} if restated else {})}, 'steps': steps,
                                'escalations': [], 'validation': {'ok': True, 'checks': [{'name': 'method_named_by_code', 'ok': True}]},
                                'new_paid_api_calls': calls, 'known_api_estimate_usd': usd, 'api_cost_known': True, 'frontier_called': False,
                                'compiler': {k: v for k, v in got['info'].items() if k in ('compiler', 'recognised', 'route', 'operation')}},
            'planning_economics': {'new_api_estimate_usd': usd, 'known_api_estimate_usd': usd, 'total_cost_known': True, 'scope': 'Tiered core model calls only.'},
            'tiered_core': {'final_tier': 'methods', 'seconds': got['seconds'], 'escalations': [], 'bottled': None, 'methods': got['methods']}}


def _interactive(stack):
    """May the stack put a question back to the user? Only in the local app (it holds the saved-question store), only
    when the request is interactive, and not when switched off."""
    if getattr(stack, 'path', None) is None or os.environ.get('AGERE_TIERED_CLARIFY', 'on') != 'on': return False
    from ..clinical import clarification
    return clarification.MODE.get() == 'interactive'


def _paid_steps(steps):
    """A reused full response is free. A new request with cached input still counts."""
    return sum(step.get('paid_calls', 1) for step in steps
               if step.get('model') and not step.get('cache_hit') and step.get('outcome') != 'prepared')


def _used_frontier(steps):
    from . import models, takeover, warehouse_gpt
    frontier = {takeover.MODEL, models.LLM, warehouse_gpt.MODEL} - {models.SLM, warehouse_gpt.PLANNER}
    return any(step.get('model') in frontier and _paid_steps([step]) for step in steps)


def _clarify(stack, question, kind, ask, reason, options, context=None, steps=(), seconds=0.0, cohort=None):
    """The stack asks the user one question instead of guessing. The app's existing clarification store saves it with
    the conversation and shows it as a card with the options and a free-text box; the reply comes back to resume()."""
    from ..clinical import clarification
    usd, calls = sum(s.get('usd', 0.0) for s in steps), _paid_steps(steps)
    slot = {'needs_input': 'missing_input', 'reading': 'intended_reading', 'closest': 'closest_analysis', 'conversation': 'intended_reading', 'population': 'population_reference', 'unfinished':'unfinished_request', 'prescription_order':'prescription_order'}[kind]
    spec = clarification.validate({'slot': slot, 'kind': {'needs_input':'input', 'population':'population'}.get(kind, 'goal'), 'question': ask, 'reason': reason,
                                   'options': [{'id': o['id'], 'label': o['label'], 'meaning': o['meaning']} for o in options]})
    ledger_store.Ledger().write('app_clarify', question, {'status': 'clarify', 'final_tier': None, 'steps': list(steps), 'seconds': seconds,
                                                          'validation': {'ok': True, 'reason': kind}, 'recipe': {'asked': ask, 'options': [o['label'] for o in options]}},
                                config={'tiers': list(ORDER)})
    checkpoint = {'schema': clarification.VERSION, 'kind': 'tiered', 'question': question, 'cohort': list(cohort) if cohort is not None else None, 'pause': {'request': spec}, 'calls': [],
                  'tiered': {'kind': kind, 'earlier': [q for q in EARLIER.get() if q], **(context or {})}}
    return {'answer': {'status': 'clarify', 'answer_type': 'unsupported', 'headline': ask, 'missing': [reason], 'patient_ids': [], 'actionable_cohort': False,
                       'sources': [], 'table': [], 'limitations': ['The stack is waiting for your choice of interpretation.'],
                       'facts': {'answered_by': f'The stack asked a question instead of guessing. {seconds} seconds, ${usd:.4f} in model calls.'}},
            'results': [], 'workflow': [], 'question': question, 'route': 'tiered_core', 'new_paid_api_calls': calls, 'synthetic': True,
            'clinical_execution_authorized': False, 'clarification_checkpoint': checkpoint,
            'graph': {'interpretation': question, 'coverage': 'unsupported', 'unmet_requirements': [reason], 'nodes': []},
            'planner_receipt': {'route': 'tiered_core', 'version': VERSION, 'final_tier': 'clarify', 'recipe': None, 'steps': list(steps), 'escalations': [],
                                'validation': {'ok': True, 'checks': []}, 'new_paid_api_calls': calls, 'known_api_estimate_usd': usd, 'api_cost_known': True,
                                'frontier_called': _used_frontier(steps), 'clarification': {'kind': kind, 'asked': ask}},
            'planning_economics': {'new_api_estimate_usd': usd, 'known_api_estimate_usd': usd, 'total_cost_known': True, 'scope': 'Tiered core model calls only.'},
            'tiered_core': {'final_tier': 'clarify', 'seconds': seconds, 'escalations': [], 'bottled': None, 'asked': ask}}


def pause_unfinished(stack,original,active_question,cohort):
    from ..clinical import ask_context
    observations = ask_context.scoped_observations(cohort)
    reason = ("The bounded analysis ended before it could deliver the whole answer. "
              f"The original question, source selection and {len(observations)} evidence observations are saved.")
    paused = _clarify(stack,original,'unfinished','Continue the original analysis or inspect the evidence collected so far?',
                    reason,[{'id':'continue','label':'Continue the analysis','meaning':'Keep the question and the existing evidence.'},
                            {'id':'evidence','label':'Show saved evidence','meaning':'Inspect the source observations already collected.'}],
                    context={'active_question':active_question},cohort=cohort)
    paused['answer']['facts'] = {'answered_by':'The warehouse investigation paused before completing the answer.'}
    paused['answer']['limitations'] = [reason]
    return paused


def _converse(stack, question, turn, steps=(), seconds=0.0, cohort=None):
    """One turn of the clarifying conversation (clarify.py) as the app's result. -> result dict, or None to fall back.
    'ask': the model's question goes to the person as a card, the conversation saved with it; 'ready': the one explicit
    question runs through the normal stack; 'side_by_side': each reading still open is computed and shown together."""
    if turn is None: return None
    from . import clarify, models
    from ..clinical import clarification
    state = turn['state']
    if turn['action'] == 'ask':
        n = len(state['exchanges']) + 1
        return _clarify(stack, question, 'conversation', turn['ask'],
                        f'Question {n} of at most {clarify.MAX_EXCHANGES}: the customer\'s definitions, its own facilities and your saved defaults do not settle this, '
                        'and the answers would differ. Pick one, or say what you mean.', turn['options'],
                        context={'conversation': state}, cohort=cohort, steps=list(steps) + turn['steps'], seconds=seconds)
    asked = state['readings'] if turn['action'] == 'side_by_side' else [{'id': 'explicit', 'label': 'As clarified', 'question': turn['question']}]
    results = []
    with clarification.interaction('autonomous'):
        settled = models.NO_READINGS.set(True)   # the person has said what they mean: answered as worded, never split or asked again
        try:
            for r in asked:
                from ..clinical.record_lookup import lookup
                got = (lookup(stack, r['question']) if cohort is None and turn['action'] == 'ready' else None)
                if got is None:
                    got = try_answer(stack, r['question']) if cohort is None else _single(stack, r['question'], cohort)
                if got is None and turn['action'] == 'ready':
                    got = _takeover(r['question'], cohort, {'status': 'unanswered', 'steps': [], 'escalations': [{'from': 'clarification', 'reason': 'clarified question'}],
                                                          'seconds': 0.0, 'missing': 'The person clarified the question in conversation; answer it exactly as worded.'})
                if got is not None: results.append((r, got))
        finally:
            models.NO_READINGS.reset(settled)
    if turn['action'] == 'side_by_side':   # a reading answered only by "needs an input" has no computation to set beside the others
        results = [(r, g) for r, g in results if (g.get('graph') or {}).get('nodes')]
    if not results: return None
    usd, calls = clarify.spent(state)
    talk = ' | '.join(f'Asked: "{x["asked"]}" Replied: "{x["reply"]}"' for x in state['exchanges']) or 'no question was needed; your saved defaults settled it'
    if len(results) == 1:
        r, result = results[0]
    else:
        how = {'method': 'clarification_side_by_side', 'usd': 0.0, 'tokens': 0, 'seconds': 0.0}
        result = _combine(question, [x['question'] for x, _ in results], [g for _, g in results], how)
        result['answer']['limitations'][0] = (f'After {len(state["exchanges"])} questions the reading was still open, so each remaining reading was '
                                              'computed by the stack and is shown side by side. Agere does not choose between them for you.')
        result['answer']['headline'] = 'Each reading still open, side by side. ' + result['answer']['headline']
    receipt, econ = result.setdefault('planner_receipt', {}), result.setdefault('planning_economics', {})
    receipt['known_api_estimate_usd'] = round((receipt.get('known_api_estimate_usd') or 0.0) + usd + sum(s.get('usd', 0.0) for s in steps), 6)
    econ['known_api_estimate_usd'] = econ['new_api_estimate_usd'] = receipt['known_api_estimate_usd']
    result['new_paid_api_calls'] = (result.get('new_paid_api_calls') or 0) + calls
    receipt['clarifying_conversation'] = {'exchanges': state['exchanges'], 'outcome': turn['action'], 'read_as': [x['question'] for x, _ in results],
                                          'defaults_applied': state['defaults'], 'defaults_saved': state.get('choices') or [], 'usd': usd,
                                          'models': list(dict.fromkeys(s['model'] for s in state['steps'] if s.get('model'))), 'authority': 'user_intent_only'}
    facts = result['answer'].setdefault('facts', {})
    result['answer']['facts'] = {'clarified': f'{talk}. Read as: ' + ' / '.join(f'"{x["question"]}"' for x, _ in results)
                                              + f'. The conversation cost ${usd:.4f} in model calls; the language model only clarified, the stack computed the answer.'
                                              + (' Your choices were saved as your defaults: ' + '; '.join(f'{c["about"]}: {c["choice"]}' for c in state['choices']) + '.'
                                                 if state.get('choices') else ''), **facts}
    return result


def _figure(columns, rows):
    """A one-row answer as its numbers ('175' or '261, 0.12'); None for a longer answer."""
    if not rows or len(rows) != 1: return None
    nums = [v for v in rows[0] if isinstance(v, (int, float)) and not isinstance(v, bool)]
    return ', '.join(f'{v:,}' if isinstance(v, int) else f'{v:,.4g}' for v in nums) or None


def _two_readings(stack, question, outcome, cohort=None):
    """Both readings were answered and differ. In the local app the user is asked, with each reading's figure on its option;
    elsewhere both readings are returned side by side as one table, labelled, so no reading is chosen for the user."""
    rs = outcome['readings']
    usd = sum(s.get('usd', 0.0) for s in outcome['steps'])
    if _interactive(stack):
        options = [{'id': r['id'], 'label': r['label'] + (f": {_figure(r['columns'], r['rows'])}" if _figure(r['columns'], r['rows']) else ''),
                    'meaning': r['meaning']} for r in rs]
        return _clarify(stack, question, 'reading', outcome['ask'],
                        'Both readings were computed and the answers differ; Agere does not choose between them for you.', options,
                        context={'questions': {r['id']: r['question'] for r in rs}, 'computed_readings': {r['id']: r for r in rs}}, cohort=cohort, steps=outcome['steps'], seconds=outcome['seconds'])
    first = rs[0]
    if all(len(r['rows'] or []) == 1 and r['columns'] == first['columns'] for r in rs):
        columns, rows = ['reading', *first['columns']], [[r['label'], *r['rows'][0]] for r in rs]
    else:   # longer answers cannot share one table: the first reading is shown and the other is named
        columns, rows = first['columns'], first['rows']
    validation = {'ok': True, 'checks': [c for r in rs for c in (r['validation'] or {}).get('checks', [])]}
    return {**outcome, 'status': 'answered', 'final_tier': first['final_tier'], 'recipe': first['recipe'], 'columns': columns, 'rows': rows, 'validation': validation,
            'two_readings': f"{outcome['ask'].split('?')[0]}? Both are shown: " + '; '.join(f"{r['label'].lower()}: {_figure(r['columns'], r['rows']) or 'see rows'}" for r in rs) + '.'}


def _closest(stack, question):
    """Nothing answered: offer the closest analyses the stack can run, as questions the user can pick, or let them rephrase."""
    from . import methods
    if not methods.enabled(stack): return None
    try:
        menu = methods._menu(stack)
        near = [op for op in methods.shortlist(stack, question, k=3) if menu['examples'].get(op)][:3]
    except Exception:
        return None
    if len(near) < 2: return None
    options = [{'id': op, 'label': menu['examples'][op][0], 'meaning': ' '.join(menu['ops'][op].split())[:160]} for op in near]
    return _clarify(stack, question, 'closest', 'I could not answer that as asked. Is one of these what you need, or can you say it another way?',
                    'No method, recipe or the frontier model produced an answer inside the limits.', options,
                    context={'questions': {op: menu['examples'][op][0] for op in near}})


def _not_answered(question, note):
    """A reply could not be turned into an answer: say so plainly, with what was tried. No model."""
    return {'answer': {'status': 'unsupported', 'answer_type': 'unsupported', 'headline': 'That still could not be answered. ' + note, 'missing': [note], 'patient_ids': [],
                       'sources': [], 'table': [], 'limitations': ['Nothing was computed.']},
            'results': [], 'workflow': [], 'question': question, 'route': 'tiered_core', 'new_paid_api_calls': 0,
            'graph': {'interpretation': question, 'coverage': 'unsupported', 'unmet_requirements': [note], 'nodes': []},
            'planner_receipt': {'route': 'tiered_core', 'version': VERSION, 'final_tier': None, 'recipe': None, 'steps': [], 'escalations': [],
                                'validation': {'ok': False, 'checks': []}, 'new_paid_api_calls': 0, 'known_api_estimate_usd': 0.0, 'api_cost_known': True, 'frontier_called': False},
            'planning_economics': {'new_api_estimate_usd': 0.0, 'known_api_estimate_usd': 0.0, 'total_cost_known': True, 'scope': 'Tiered core model calls only.'},
            'tiered_core': {'final_tier': None, 'seconds': 0.0, 'escalations': [], 'bottled': None}}


def resume(stack, saved, reply):
    """The user answered a question the stack asked (_clarify). -> the app's result dict. The reply is answered, never
    met with a second question: an option that is itself a question runs through the ladder; added detail is joined to
    the original question and tried through the ladder; otherwise the frontier model answers with the exchange in front of it."""
    _budget(fresh=True)
    from ..clinical import clarification
    context, original, request = saved.get('tiered') or {}, saved['question'], saved['pause']['request']
    option, text = reply.get('option') or {}, ' '.join(str(reply.get('text') or '').split())
    cohort = saved.get('cohort')
    if context.get('kind') == 'claims_receipt_scope':
        from . import claim_receipts
        return claim_receipts.resume_scope(original, context, text)
    if context.get('kind') == 'unfinished':
        from ..clinical import ask_context
        if option.get('id') == 'evidence':
            result = _not_answered(original,'These observations are intermediate results from the original investigation.')
            samples = []
            for item in ask_context.scoped_observations(cohort):
                if item['kind'] == 'read_only_query':
                    evidence=item['evidence']
                    samples.append({'query':evidence['sql'],'columns':evidence['columns'],
                                    'rows':evidence['rows'],'total_query_rows':evidence.get('row_count'),'complete_query_result':evidence.get('complete',False)})
            result['answer'].update(status='partial', headline=f'{len(samples)} saved query results. The full question remains unresolved.',table=samples)
            return result
        if not text and option.get('id') != 'continue':
            raise ValueError('Choose a saved continuation or supply a scope clarification.')
        effective = context.get('active_question') or original
        why = ('Continue from the saved observations. ' + ('The requester clarified their intent: '+text if text else 'Keep the original scope.'))
        result = _takeover(effective,cohort,{'status':'unanswered','steps':[],'escalations':[],'seconds':0,'missing':why},stack=stack)
        if result is None:
            return pause_unfinished(stack,original,effective,cohort)
        result['question'] = original
        return result
    if context.get('kind') == 'hf_warehouse_review':
        return _resume_hf_warehouse(stack, saved, reply)
    if context.get('kind') == 'population':
        if option.get('id') == 'saved':
            return _not_answered(original, 'Open the conversation containing your earlier result and select that result to continue with its exact patient list.')
        if not text and option.get('id') != 'stated':
            raise ValueError('A population definition or a registered population choice is required.')
        # A choice conveys intent. It cannot certify membership or invent unstated selection criteria.
        from ..clinical import population_scope
        if not text and not population_scope.local_population(original):
            return _not_answered(original, 'Please supply the selection criteria or open the earlier result. No eligible population could be established from this question.')
        if text:
            from ..clinical.conversation import requires_saved_cohort
            if population_scope.EXTERNAL.search(text) or requires_saved_cohort(text):
                return _not_answered(original, 'That selection still refers to another result. Reopen the saved result to preserve its exact membership.')
        read_as = original if not text else original + '\nUse this population definition from the requester: ' + text
        with clarification.interaction('autonomous'):
            result = try_answer(stack, read_as)
        if result is None:
            return _not_answered(original, 'The available evidence did not establish an answer for the specified population.')
        result['question'] = original
        return result
    said = text or option.get('meaning') or option.get('label') or ''
    EARLIER.set(tuple(context.get('earlier') or ())[-4:])
    result, read_as = None, None
    if context.get('kind') == 'conversation':   # the clarifying conversation goes on: the model reads the reply and asks, or hands over
        from . import clarify
        held = _converse(stack, original, clarify.reply(context['conversation'], text, option), cohort=cohort)
        if held is not None: return held
    with clarification.interaction('autonomous'):
        picked = (context.get('questions') or {}).get(option.get('id'))
        if picked:
            read_as = picked
        elif text and context.get('kind') == 'closest':
            read_as = text  # the user said it another way: that is the question now
        elif text and context.get('kind') == 'needs_input':
            read_as = original.rstrip(' ?.') + ', ' + text
        elif text and context.get('kind') == 'reading':   # they said what they mean in their own words
            read_as = original + '\nRequester clarification: ' + said
        computed = (context.get('computed_readings') or {}).get(option.get('id'))
        if computed and picked:
            result = _render_outcome(read_as, cohort, {**computed, 'steps': [], 'escalations': [], 'seconds': 0})
            result['planner_receipt']['reused_verified_reading'] = option['id']
        elif read_as:
            from . import models
            from ..clinical.record_lookup import lookup
            settled = models.NO_READINGS.set(True)   # the person has said which reading: it is answered, not split or asked again
            try:
                result = lookup(stack, read_as) if cohort is None else _single(stack, read_as, cohort)
                if result is None and cohort is None:
                    result = try_answer(stack, read_as)
            finally:
                models.NO_READINGS.reset(settled)
            if result is not None and (result.get('tiered_core') or {}).get('needs_input'): result = None  # still short of an input: the frontier model answers
        if result is None:
            if context.get('kind') == 'needs_input' and option.get('id') == 'explain':
                why = ('The user asked what these missing inputs are: ' + '; '.join(context.get('wanted') or []) + '. Explain in plain language what each one is and where an '
                       'organisation usually finds it. Then say what the warehouse does hold that relates to the question. Do not invent any of the missing values.')
            elif context.get('kind') == 'needs_input' and not text:
                why = ('These inputs are not in the question or the warehouse: ' + '; '.join(context.get('wanted') or []) + '. The user asked for the best answer the warehouse '
                       'supports without them. Compute what can be computed, and state plainly what cannot be computed without each input. Do not invent them.')
            else:
                why = f'The user was asked: "{request["question"]}" and answered: "{said}". Answer the original question on that basis. State the chosen reading as a caveat.'
            result = _takeover(original, cohort, {'status': 'unanswered', 'steps': [], 'escalations': [{'from': 'clarification', 'reason': 'user replied'}],
                                                'seconds': 0.0, 'missing': why})
    if result is None: return _not_answered(original, 'Try a narrower question: one measure, one period, or one patient.')
    note = f'You were asked: "{request["question"]}" and answered: "{said}".' + (f' Read as: "{read_as}".' if read_as and read_as != said else '')
    result['answer']['facts'] = {'your_reply': note, **(result['answer'].get('facts') or {})}
    result['planner_receipt']['clarification_reply'] = {'asked': request['question'], 'reply': said, 'read_as': read_as, 'authority': 'user_intent_only'}
    return result


def _needs_input(question, wanted):
    """The application's compiler recognised the question and named what it lacks (methods.needs). The user is told what
    to add; no model is asked to guess a contract term or a benchmark. Code only, no cost."""
    listed = '; '.join(wanted)
    ledger_store.Ledger().write('app_method', question, {'status': 'needs_input', 'final_tier': 'methods', 'steps': [], 'seconds': 0.0,
                                                         'validation': {'ok': True, 'checks': [{'name': 'missing_input_named_by_code', 'ok': True}]},
                                                         'recipe': {'requires_input': wanted}}, config={'tiers': list(ORDER)})
    answer = {'status': 'unsupported', 'answer_type': 'table', 'headline': 'This needs information that is not in the data. Add it to the question and ask again: ' + listed + '.',
              'table': [{'needed': w} for w in wanted], 'sources': [], 'patient_ids': [], 'missing': [f'Missing input: {w}' for w in wanted],
              'facts': {'answered_by': 'Code recognised the question and named the inputs it needs. 0 seconds, $0.0000 in model calls (models used: none).'},
              'limitations': ['Answered by the tiered core: code recognised which analysis this asks for and which inputs it needs that are neither in the question nor in the warehouse. '
                              'No model was asked to guess them.']}
    return {'answer': answer, 'results': [], 'new_paid_api_calls': 0, 'workflow': [], 'question': question, 'route': 'tiered_core',
            'graph': {'interpretation': 'Needs inputs not in the data: ' + question, 'coverage': 'unsupported', 'unmet_requirements': answer['missing'], 'nodes': []},
            'planner_receipt': {'route': 'tiered_core', 'version': VERSION, 'final_tier': 'methods', 'recipe': {'requires_input': wanted}, 'steps': [], 'escalations': [],
                                'validation': {'ok': True, 'checks': [{'name': 'missing_input_named_by_code', 'ok': True}]}, 'new_paid_api_calls': 0,
                                'known_api_estimate_usd': 0.0, 'api_cost_known': True, 'frontier_called': False},
            'planning_economics': {'new_api_estimate_usd': 0.0, 'known_api_estimate_usd': 0.0, 'total_cost_known': True, 'scope': 'Tiered core model calls only.'},
            'tiered_core': {'final_tier': 'methods', 'seconds': 0.0, 'escalations': [], 'bottled': None, 'needs_input': wanted}}


def _takeover(question, cohort, outcome, stack=None):
    """No tier answered: the frontier model takes over, bounded by turns and seconds (takeover.py). -> result or None."""
    from . import takeover
    if not takeover.enabled(): return None
    why = str(outcome.get('missing') or '; '.join(e.get('reason', '') for e in outcome.get('escalations') or [])[-400:])
    earlier = [q for q in EARLIER.get() if q and q != question]
    if earlier and 'previous question in the conversation' not in why:
        why += ' | Earlier questions in this conversation, oldest first (use them only if this question refers to them): ' + ' / '.join(f'"{q}"' for q in earlier)
    left = (DEADLINE.get() - __import__('time').monotonic()) if DEADLINE.get() is not None else None
    # The last rung is never skipped for time (Mike 2026-11-17: an unanswered question goes to the frontier model). When the
    # cheaper rungs used the question's budget, the takeover still gets its full TAKEOVER_FLOOR seconds (notes_v1: 60 s ran out on note questions); it stays bounded.
    if left is not None: left = max(left, TAKEOVER_FLOOR)
    from ..clinical import ask_context
    prior_intents = (ask_context.current() or {}).get('intents', [])
    settled = any(item.get('slot') == 'intended_reading' for item in prior_intents)
    chart_code = None
    try:
        if cohort is None:
            from . import structured_source, warehouse_gpt
            chart_code = structured_source.exact_chart_code(question)
            if chart_code and warehouse_gpt.registered_scope(None):
                from contextlib import closing
                with closing(store.connect()) as db:
                    cohort = [row[0] for row in db.execute(structured_source.EXACT_COHORT,
                                                          {'code':chart_code.replace('.','')})]
                ask_context.remember('selected_population', {'patient_count':len(cohort),
                    'definition':'Exact chart code, including problem-list entries', 'code':chart_code},cohort=cohort)
            else:
                chart_code = None
        got = takeover.answer(question, cohort, why=why, **({'may_ask': True} if stack is not None and not settled else {}),
                              **({'seconds': left} if left is not None else {}),
                              **({'chart_code':chart_code} if chart_code else {}))
    except Exception as exc:
        if 'limit' in str(exc).lower(): raise
        import sys
        print(f'tiered takeover failed: {type(exc).__name__}: {str(exc)[:200]}', file=sys.stderr, flush=True)
        return None
    if got is None: return None
    if got.get('ask'):
        options = [{'id': f'r{i}', 'label': value[:120], 'meaning': value}
                   for i, value in enumerate(got.get('options') or [], 1)]
        paused = _clarify(stack, question, 'reading', got['ask'],
                        'Your choice changes which evidence answers the question.', options,
                        steps=outcome['steps'] + got['steps'],
                        seconds=round(outcome['seconds'] + got['seconds'], 2), cohort=cohort)
        if got.get('supported_text'):
            paused['answer']['headline']=got['supported_text']+'\n\n'+got['ask']
            paused['answer']['evidence_tables']=got['evidence_tables']
        return paused
    spent = sum(s.get('usd', 0.0) for s in outcome['steps'])
    usd, calls = spent + got['usd'], _paid_steps(outcome['steps']) + _paid_steps(got['steps'])
    seconds = round(outcome['seconds'] + got['seconds'], 2)
    missing = got.get('missing_output')
    if got['unsupported']:
        missing = ' '.join(filter(None, [missing, 'Some values in the draft could not be verified.']))
    status = 'partial' if missing else 'answered'
    ledger_store.Ledger().write('app_takeover', question, {**outcome, 'status': status, 'final_tier': 'takeover', 'columns': got['columns'], 'rows': got['rows'],
                                                           'steps': outcome['steps'] + got['steps'], 'seconds': seconds},
                                config={'tiers': list(ORDER), **({'cohort_patients': len(cohort)} if cohort is not None else {})})
    sql = store.portable(got['sql'], cohort, **({'params':got['params']} if got.get('params') else {})) if got['sql'] else ''
    from . import models, warehouse_gpt
    steps = outcome['steps'] + got['steps']
    recorded_models = [step['model'] for step in steps if step.get('model')]
    final_model = got.get('model') or 'unknown'
    prefetched = got.get('prefetched_sources') or []
    origin = (f"Code read {len(prefetched)} scoped evidence tables before the first conversational model turn. The model requested "
              f"{got['model_query_count']} additional successful read-only queries" if prefetched else
              f"The conversational model ({final_model}) requested {len(got['queries'])} read-only queries")
    answer = {'status': 'answered', 'answer_type': 'table', 'headline': got['text'], 'table': [dict(zip(got['columns'], r)) for r in got['rows'][:500]],
              'sources': [], 'missing': [], 'patient_ids': [], 'verification': 'unverified',
              'limitations': [origin
                              + (f" and read {len(got['documents'])} documents" if got['documents'] else '')
                              + ('. Code rendered the findings from the scoped records.' if got.get('rendered_report')
                                 else '. Code rendered the executed SQL row.' if got.get('delivered_sql_rows')
                                 else ', then wrote this answer.') + ' It is not checked against a reference.',
                              *([f"These numbers in the answer were not found in any query result and should not be relied on: {', '.join(got['unsupported'][:12])}."] if got['unsupported'] else
                                ['The displayed values and counts were computed from the scoped records.' if got.get('rendered_report')
                                 else 'Code checked that every number in the answer appears in a query result, a document it read, or the question.']),
                              *got['caveats']],
              'facts': {'answered_by': f"{TIER_NAMES['takeover'][0].upper() + TIER_NAMES['takeover'][1:]}. {seconds} seconds, ${usd:.4f} in model calls (model: {got['model']})."},
              'grounding': [f'Query {i}: {q}' for i, q in enumerate(got['queries'], 1)] + [f'Document read: {d}' for d in got['documents']]}
    if got.get('bounded_note_delivery'):
        answer['limitations'][0] = ('SQL selected the eligible notes and lab results. System One reviewed the notes. '
                                    'Only unresolved originals are sent for a second read. Code assembled the answer from these sources.')
        answer['facts']['answered_by'] = f"Source-checked note review and SQL. {seconds} seconds, ${usd:.4f} in model calls."
    if got.get('evidence_tables'):
        answer['evidence_tables'] = got['evidence_tables']
    if missing:
        answer['status'] = status
        answer['missing'] = [missing]
    requirements = got.get('requirements') or []
    bindings = got.get('source_bindings') or {}
    evidence_nodes = [{'id':f'request_{i}', 'operation':req['tool'],'purpose':req['request'],
                       'inputs':[], 'parameters':{'source_evidence':bindings.get(i,[])}}
                      for i,req in enumerate(requirements,1)]
    if requirements:
        answer['sources'] = list(dict.fromkeys(b['record_id'] for values in bindings.values() for b in values if 'record_id' in b))
    if sql: answer['table_binding'] = {'computation': sql, 'parameters': got.get('params') or {}, 'checks_passed': []}
    if got.get('reused_table'):
        answer['grounding'].insert(0, f"Reused earlier table {got['reused_table']}: {got['sql']}")
    if got.get('next'):
        answer['next_questions'] = got['next']
        answer['facts']['you_could_ask_next'] = ' / '.join(got['next'])
    return {'answer': answer, 'results': [], 'new_paid_api_calls': calls, 'workflow': [], 'question': question, 'route': 'tiered_core',
            'graph': {'interpretation': question, 'coverage': 'partial' if answer['missing'] else 'supported_observation', 'unmet_requirements': answer['missing'],
                      'nodes': evidence_nodes or [{'id': 'tiered_0', 'operation': 'sql', 'inputs': [], 'parameters': {'query': sql, 'returns': 'table'},
                                 'purpose': 'Conversational planner, with queries executed by code'}]},
            'planner_receipt': {'route': 'tiered_core', 'version': VERSION, 'final_tier': 'haiku_ask' if outcome.get('generalist_first') else 'takeover', 'inherited_tables': got.get('inherited_tables',0), 'reused_table': got.get('reused_table'), 'recipe': {'sql': got['sql'], 'params':got.get('params') or {}}, 'steps': outcome['steps'] + got['steps'],
                                'escalations': outcome['escalations'] + ([] if outcome.get('generalist_first') else [{'from': 'tiers', 'reason': 'Earlier routes left an unresolved question for the conversational planner.'}]),
                                'validation': {'ok': not missing, 'checks': [
                                    {'name': 'numbers_in_answer_are_in_results', 'ok': not got['unsupported']},
                                    {'name': 'requested_outputs_resolved', 'ok': not missing}]},
                                'new_paid_api_calls': calls, 'known_api_estimate_usd': usd, 'api_cost_known': True, 'frontier_called': _used_frontier(steps),
                                'model_sequence': recorded_models, 'final_model': final_model, 'handoff_policy': got.get('handoff_policy'),
                                **({'cohort_binding':{'definition':'Exact chart code, including problem-list entries',
                                    'code':chart_code,'patient_count':len(cohort)}} if chart_code else {}),
                                'requested_evidence':requirements,'source_bindings':bindings,
                                'delivery_reviews': got.get('delivery_reviews', []),
                                'takeover': {'queries': got['queries'], 'prefetched_sources': prefetched, 'model_query_count': got.get('model_query_count', len(got['queries'])), 'delivered_sql_rows': got.get('delivered_sql_rows', False), 'documents': got['documents'], 'unsupported_numbers': got['unsupported']}},
            'planning_economics': {'new_api_estimate_usd': usd, 'known_api_estimate_usd': usd, 'total_cost_known': True, 'scope': 'Tiered core model calls only.'},
            'tiered_core': {'final_tier': 'haiku_ask' if outcome.get('generalist_first') else 'takeover', 'seconds': seconds, 'escalations': outcome['escalations'], 'bottled': None}}
