"""Stage 7: the learning loop and its promotion gate.

Every answered question is already a ledger row (question, tier, recipe, result, pass/fail): that is the training
log. A recipe the frontier model wrote for a live question becomes a *provisional* bottle and answers nothing.
promote() compares matched eligible transfer cases with and without confirmed candidates and only promotes them when
every assigned binding is complete and correct with no increase in calls or cost. Otherwise they are rejected and the reason is recorded.
Frontier use is measured in frontier calls, because the dollar cost of an identical call varies with prompt caching.

    python -m clinical_core.agere.tiered.learn ask "<question>"      # answer a live question; bottle a frontier recipe as provisional
    python -m clinical_core.agere.tiered.learn promote               # run the gate over all provisional bottles
    python -m clinical_core.agere.tiered.learn training              # write the training log as JSON lines
"""
import json
import math
import fcntl
import os
import sys
import time
from pathlib import Path
from contextlib import closing

from . import bottles as bottle_store, evaluate, ledger as ledger_store, router, store

TIERS = ('bottles', 'recipes', 'system1', 'slm', 'llm')
OUT = Path('artifacts/agere-tiered-core')


def _s1_ledger():
    import os
    os.environ.pop('ANTHROPIC_API_KEY', None)
    from clinical_core.agere.providers import load_keys as keys
    keys(); os.environ.pop('ANTHROPIC_API_KEY', None)
    return os.environ.get('AGERE_TIERED_S1_LEDGER', str(OUT / 'system-one-ledger.sqlite3'))


def ask(question):
    bottles = bottle_store.Bottles()
    outcome = router.answer(question, tiers=TIERS, bottles=bottles, bottle_new=True, s1_ledger=_s1_ledger())
    ledger_store.Ledger().write('live', question, outcome, config={'tiers': list(TIERS)})
    return outcome


LOCK = OUT / 'auto-learn.lock'


def auto_enabled():
    return os.environ.get('AGERE_TIERED_AUTO_LEARN','off') == 'on'


def auto():
    """The whole loop with no manual step: a second model checks each provisional recipe, then the promotion gate runs.
    The operating system releases the worker lock after failures and restarts."""
    OUT.mkdir(parents=True, exist_ok=True)
    with LOCK.open('a+') as worker:
        try:
            fcntl.flock(worker,fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'decision':'already_running'}
        worker.seek(0)
        worker.truncate()
        worker.write(str(os.getpid()))
        worker.flush()
        from . import curriculum
        bottles = bottle_store.Bottles()
        with closing(bottles.db):
            _, _, cases, _ = _gate_inputs(bottles)
        checked = curriculum.confirm(main=True, only=set(cases)) if cases else {}
        gate = promote()
        # Each recipe the gate just promoted is re-checked by a different model before it builds a track record of its own.
        new = {c['bottle'] for c in gate.get('candidates', []) if c['status'] == 'promoted'}
        from . import upkeep
        kept = upkeep.sweep(only=new, workers=4) if new else {'recipes re-checked': 0}
        return {'second_model': checked, 'gate': gate, 'upkeep': kept}


def spawn_auto():
    """Start auto() as a separate process so the question that triggered it is not held up. Never raises."""
    import os, subprocess
    try:
        OUT.mkdir(parents=True, exist_ok=True)
        with LOCK.open('a') as worker:
            try:
                fcntl.flock(worker,fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
        hosted_api = os.environ.get('AGERE_CLAUDE_TRANSPORT') == 'api' and os.environ.get('AGERE_HOSTED') == '1'  # only the hosted server keeps its key
        env = {k: v for k, v in os.environ.items() if k != 'ANTHROPIC_API_KEY' or hosted_api}
        root = str(Path(__file__).resolve().parents[3])
        env['PYTHONPATH'] = os.pathsep.join(filter(None,(root,env.get('PYTHONPATH'))))
        with open(OUT / 'auto-learn.log', 'a') as log:
            subprocess.Popen([sys.executable, '-B', '-m', 'clinical_core.agere.tiered.learn', 'auto'], stdout=log, stderr=log, env=env, start_new_session=True)
        return True
    except Exception:
        return False


def _gate_inputs(bottles):
    candidates = {b['id']:b for b in bottles.full() if b['status']=='provisional'}
    if not candidates:
        return candidates,None,{},None
    try:
        suite = json.loads(evaluate.EVAL.read_text())
    except (OSError, ValueError):
        return candidates,None,{},'The reviewed promotion suite is unavailable.'
    source = store.data_version()
    if not source or suite.get('semantic_layer')!=source:
        return candidates,source,{},'No reviewed promotion suite matches the active source snapshot.'
    bindings = {}
    for case in suite['questions']:
        hit = bottles.match(case['question'],statuses=('provisional',))
        recipient = candidates.get(hit[0]['id']) if hit else None
        provenance = recipient['provenance'] if recipient else {}
        if not provenance.get('question') or bottle_store._norm(case['question'])==bottle_store._norm(provenance['question']):
            continue
        teaching_params = provenance.get('teaching_params')
        if provenance.get('structured_workflow') and teaching_params and hit[1]==teaching_params:
            continue
        bindings.setdefault(recipient['id'],[]).append(case)
    return candidates,source,bindings,None


def promote():
    bottles = bottle_store.Bottles()
    with closing(bottles.db):
        return _promote(bottles)


def paired_cases(cases, *arms):
    """Missing, duplicated, non-finite or unpriced observations cannot prove transfer."""
    ids={case['id'] for case in cases}
    if not ids or len(ids)!=len(cases):
        return False
    for rows in arms:
        if len(rows)!=len(ids) or {r.get('id') for r in rows}!=ids:
            return False
        for row in rows:
            if (type(row.get('correct')) is not bool or type(row.get('frontier_calls')) is not int
                    or row['frontier_calls']<0 or type(row.get('usd')) not in (float,int)
                    or not math.isfinite(row['usd']) or row['usd']<0 or row.get('total_cost_known') is False):
                return False
    return True


def transfer_review(key, ids, baseline, candidate):
    """A win on a cheap binding cannot pay for losing a protected binding."""
    failures=[]
    gains=[]
    unexercised=[]
    for i in ids:
        before,after=baseline[i],candidate[i]
        if after.get('bottle_id')!=key:
            unexercised.append(i)
            continue
        if (not after['correct'] or after.get('status','answered')!='answered'
                or after.get('validation_failed') or after.get('exact_citations',True) is not True
                or ('exact_citations' in before and 'exact_citations' not in after)
                or after['frontier_calls']>before['frontier_calls'] or after['usd']>before['usd']):
            failures.append(i)
        elif (not before['correct'] or before.get('exact_citations') is False
              or after['frontier_calls']<before['frontier_calls'] or after['usd']<before['usd']):
            gains.append(i)
    return dict(failures=failures,improved=gains,unexercised=unexercised)


def _promote(bottles):
    candidates,source,bindings,gap = _gate_inputs(bottles)
    if not candidates:
        return {'decision':'nothing_to_promote','candidates':[]}
    if gap:
        return {'decision':'held','reason':gap,'source_version':source,'candidates':[]}
    supported = {key for key in bindings if bottle_store.confirmed(candidates[key]['review_key'],candidates[key]['provenance'])}
    relevant = [case for key,cases in bindings.items() if key in supported for case in cases]
    decisions = [
        {'bottle':key,'template':b['template'],'status':'provisional',
         'reason':('An independent model has not confirmed this recipe revision.' if key in bindings else
                   'No independently scored case exercised the recipe on a new binding or an eligible paraphrase.')}
        for key,b in candidates.items() if key not in supported
    ]
    if not relevant:
        return {'decision':'held','reason':'No independently scored transfer case can exercise a confirmed recipe.',
                'source_version':source,'candidates':decisions}
    s1 = _s1_ledger()
    base_id, base = evaluate.run('gate-current',TIERS,s1_ledger=s1,promote_by_eval=False,questions=relevant,
                                 full_answer_required=True)
    cand_id, cand = evaluate.run('gate-with-candidates',TIERS,s1_ledger=s1,
        bottle_statuses=('promoted','provisional'),promote_by_eval=False,questions=relevant,
        candidate_review_keys={bid:candidates[bid]['review_key'] for bid in supported},full_answer_required=True)
    if not paired_cases(relevant,base,cand) or store.data_version()!=source:
        return {'decision':'held','reason':'Incomplete paired evidence or changed source snapshot.',
                'source_version':source,'candidates':decisions}
    score = lambda rows: {'correct': sum(r['correct'] for r in rows), 'frontier_calls': sum(r['frontier_calls'] for r in rows),
                          'usd': round(sum(r['usd'] for r in rows), 8)}
    b, c = score(base), score(cand)
    base_by_case = {row['id']:row for row in base}
    candidate_by_case = {row['id']:row for row in cand}
    used_wrong = sorted({r['bottle_id'] for r in cand if r['bottle_id'] in supported and not r['correct']})
    used_right = sorted({r['bottle_id'] for r in cand if r['bottle_id'] in supported and r['correct']} - set(used_wrong))
    passed = c['correct'] >= b['correct'] and c['frontier_calls'] <= b['frontier_calls'] and c['usd'] <= b['usd']

    from . import upkeep
    recipe = {b['id']: b for b in bottles.full()}   # sql and params, for the equivalence step
    for bottle in (candidates[key] for key in sorted(supported)):
        transfer_ids = [case['id'] for case in bindings[bottle['id']]]
        prior = score([base_by_case[key] for key in transfer_ids])
        observed = score([candidate_by_case[key] for key in transfer_ids])
        review=transfer_review(bottle['id'],transfer_ids,base_by_case,candidate_by_case)
        if bottle['id'] in used_wrong:
            status, reason = 'rejected', 'gave a wrong answer to an eval question'
        elif not bottle_store.confirmed(bottle['review_key'], bottle['provenance']):
            status, reason = 'provisional', 'Independent confirmation is required for this recipe revision.'
        elif bottle['id'] not in used_right or review['unexercised']:
            status, reason = 'provisional', 'The candidate did not exercise every assigned transfer binding.'
        elif review['failures']:
            status, reason = 'provisional', (
                f"the recipe's protected cases regressed: correct {prior['correct']}->{observed['correct']}, "
                f"frontier calls {prior['frontier_calls']}->{observed['frontier_calls']}, USD {prior['usd']}->{observed['usd']}")
        elif (eq := upkeep.gate(bottles, recipe.get(bottle['id'], bottle))) and eq['verdict'].startswith('differ'):
            # a counterexample: another parameter value, or NULLs in the data, make it disagree with an independent query
            status, reason = 'provisional', f"not promoted: the bounded equivalence check found a counterexample ({eq['verdict']}): {json.dumps(eq.get('counterexample'))[:300]}"
        else:
            status, reason = 'promoted', (
                f"Independent transfer passed. Matched accuracy {prior['correct']}->{observed['correct']}, "
                f"frontier calls {prior['frontier_calls']}->{observed['frontier_calls']}, USD {prior['usd']}->{observed['usd']}")
        if status != 'provisional':
            status = bottles.set_status(bottle['id'], status, reason, expected_key=bottle['review_key'], expected_status='provisional')
        decisions.append({'bottle':bottle['id'],'template':bottle['template'],'status':status,'reason':reason,
                          'transfer_cases':transfer_ids,'paired_review':review,'current':prior,'with_candidate':observed})
    out = {'decision': 'promoted' if any(c['status']=='promoted' for c in decisions) else 'held' if passed else 'rejected', 'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'current': {'run': base_id, **b},
           'with_candidates': {'run': cand_id, **c}, 'source_version':source,
           'transfer_cases':[case['id'] for case in relevant],'candidates': decisions}
    OUT.mkdir(parents=True, exist_ok=True)
    with open(OUT / 'promotion-log.jsonl', 'a') as f: f.write(json.dumps(out) + '\n')
    return out


def training():
    led = ledger_store.Ledger()
    cur = led.db.execute('SELECT run, question, final_tier, status, validation, recipe_json, result_rows, eval_id, correct, usd, tokens FROM question ORDER BY id')
    names = [d[0] for d in cur.description]
    path = OUT / 'training-log.jsonl'
    rows = 0
    with open(path, 'w') as f:
        for r in cur.fetchall():
            f.write(json.dumps(dict(zip(names, r))) + '\n'); rows += 1
    return {'path': str(path), 'rows': rows}


if __name__ == '__main__':
    if sys.argv[1] == 'ask':
        o = ask(sys.argv[2])
        print(json.dumps({'status': o['status'], 'final_tier': o['final_tier'], 'rows': (o.get('rows') or [])[:5], 'bottled': o.get('bottled'),
                          'escalations': o['escalations'], 'usd': round(sum(s.get('usd', 0) for s in o['steps']), 4)}, indent=1))
    elif sys.argv[1] == 'promote': print(json.dumps(promote(), indent=1))
    elif sys.argv[1] == 'training': print(json.dumps(training()))
    elif sys.argv[1] == 'auto': print(json.dumps(auto(), indent=1, default=str))
    elif sys.argv[1] == 'promote-and-check':
        out = promote(); new = {c['bottle'] for c in out.get('candidates', []) if c['status'] == 'promoted'}
        from . import upkeep
        print(json.dumps({'gate': {k: v for k, v in out.items() if k != 'candidates'}, 'promoted': len(new), 'upkeep': upkeep.sweep(only=new) if new else None}, indent=1, default=str))
