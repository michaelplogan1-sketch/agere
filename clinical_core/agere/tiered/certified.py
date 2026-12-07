"""Certified definitions compiled once into tested views (onboarding), so no answer re-interprets them.

The customer certifies its definitions in words. Until 2026-11-18 the analyst re-read those words and rewrote the SQL on every
question, and could choose differently each time (scale_v4 Q01: merged stay episodes instead of the inpatient visits the
definition names; an LLM alone happened to choose right). A person onboarding a warehouse writes each definition once,
checks it, and reports from it. This module does that:

  compile   the top-tier model writes the definition as one read-only SELECT with a fixed case contract, after probing the
            data (it never sees a question, only the definitions and the tables)
  twice     a second compile writes it again, blind to the first
  compare   code runs both and compares them by period (denominator and numerator totals) and, where they name the same
            cases, case by case
  review    when they differ, the top-tier model sees both, the differences and the data, and says which follows the
            definition (or neither); the other is not used
  reconcile the view must reproduce every figure the customer already certified for the definition (a definition's
            "reported": {"2027": 0.1912}); two compiles by one model can share a misreading, so agreement alone is not enough
  install   only a checked and reconciled view is installed (customer.install, as cust_<id>); the definition then says
            "read it from cust_<id>" to every LLM path. Without reported figures a view stays a candidate (installed only
            with AGERE_TIERED_CERTIFIED_VIEWS=candidates)

The case contract (one row per counted case):
  case_id         the warehouse's own identifier of the thing counted (a visit, a claim, a patient-year)
  patient_id
  period_date     the ISO date that assigns the case to a period under the definition (discharge date, first date of service)
  in_denominator  1 when the case is in the measure's denominator (or in the population counted), else 0
  in_numerator    1 when it is in the numerator (or counted), else 0
A rate or share is SUM(in_numerator) / SUM(in_denominator) over the cases of the period asked; a count is SUM(in_numerator).

    python -m clinical_core.agere.tiered.certified compile <definitions.json>   writes <definitions>.compiled.json
"""
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from datetime import date

from . import models, store

CONTRACT = ('case_id', 'patient_id', 'period_date', 'in_denominator', 'in_numerator')
MAX_TURNS = int(os.environ.get('AGERE_CERTIFIED_TURNS', '8'))
REVIEW_TURNS = 5
ROWS_SHOWN = 15
CASES_SHOWN = 8
COLUMNS_NOTE = ('one row per case: case_id, patient_id, period_date (assigns the case to a period: filter it to the period asked), '
                'in_denominator and in_numerator (1 or 0). A rate or share is ROUND(1.0 * SUM(in_numerator) / SUM(in_denominator), 4) over '
                'the period\'s cases; a count is SUM(in_numerator). Compiled from the certified definition and checked by two independent compiles.')

SYSTEM = '''You are onboarding a health system's warehouse. Write ONE certified definition as one read-only SQLite SELECT that
returns one row per case, with exactly these columns:
  case_id         the warehouse's own identifier of the thing the definition counts (a visit, a claim, a patient-year)
  patient_id
  period_date     ISO date that assigns the case to a period under the definition (for example the discharge date, or the
                  first date of service; for a patient-year, the year's first day)
  in_denominator  1 when the case is in the measure's denominator (or in the population being counted), else 0
  in_numerator    1 when the case is in the numerator (or is counted), else 0
Cover every period in the data; never filter to one year. Follow the definition's words exactly, including what it leaves
out. "Our" hospitals, practices and patients are this health system's own facilities as the tables define them; a source
table may hold other organizations' records, so check which organizations it covers. Reuse the other certified definitions
it depends on. Probe the data before you commit: check the columns, values and organizations you rely on.

On each turn return exactly one JSON object and nothing else:
  {"sql": "<one SELECT to look at the data>"}                 you are shown its columns and first %(rows)d rows
  {"view": {"sql": "<the SELECT with the five columns>"}}      finish
  {"cannot": "<why the data cannot express this definition>"}
You have at most %(turns)d turns.

Tables and columns:
%(schema)s

All of this health system's certified definitions:
%(definitions)s
'''

REVIEW = '''Two independent compiles of one certified definition disagree. Decide which follows the definition's words on this
data. You may run up to %(turns)d queries first. On each turn return exactly one JSON object and nothing else:
  {"sql": "<one SELECT>"}
  {"right": "A" or "B" or "neither", "why": "<one or two sentences naming the decisive difference>"}

Tables and columns:
%(schema)s

All certified definitions:
%(definitions)s
'''


def _all(defs):
    return '\n'.join(f"- {d['id']} ({d.get('name') or d['id']}): {d['text']}" for d in defs)


def _shown(columns, rows):
    return json.dumps([columns, [[v if not isinstance(v, str) or len(v) <= 200 else v[:200] + '...' for v in r] for r in rows[:ROWS_SHOWN]]], default=str)


def _loop(system, opening, db, turns, finish_keys):
    """A bounded model conversation with read-only queries. -> (final JSON object or None, steps)."""
    log, steps = [opening], []
    for turn in range(1, turns + 1):
        text, step = models._claude(_model(), system, '\n\n'.join(log) + f'\n\nTurn {turn} of {turns}.' + (' This is your last turn.' if turn == turns else ''))
        steps.append({**step, 'tier': 'certified'})
        try:
            out = models._json(text)
            if not isinstance(out, dict): raise ValueError('not an object')
        except ValueError:
            log.append('Return exactly one JSON object.'); continue
        if any(k in out for k in finish_keys): return out, steps
        if isinstance(out.get('sql'), str):
            try:
                columns, rows = store.run(out['sql'], db=db)
                log.append(f"Query: {out['sql']}\nRows ({len(rows)}): {_shown(columns, rows)}")
            except store.RecipeError as exc:
                log.append(f'Query failed: {str(exc)[:300]}\nSQL: {out["sql"][:600]}')
            continue
        log.append('Return one JSON object with ' + ' or '.join(f'"{k}"' for k in ('sql', *finish_keys)) + '.')
    return None, steps


def _model():
    from . import analyst
    return analyst.MODEL


def _cases(sql, db):
    """Run a compiled view. -> {case_id: (period_year, in_denominator, in_numerator)} or raises store.RecipeError."""
    sql = str(sql).strip().rstrip(';')
    if ';' in sql or not re.match(r'(?is)^\s*(select|with)\b', sql): raise store.RecipeError('a view is one SELECT')
    try:
        cur = db.execute(f'SELECT * FROM ({sql}) LIMIT 0')
        columns = [c[0] for c in cur.description]
        if [c.lower() for c in columns] != list(CONTRACT):
            raise store.RecipeError(f'the view must return exactly {", ".join(CONTRACT)}; it returns {", ".join(columns)}')
        out = {}
        for case, _, period, den, num in db.execute(f'SELECT * FROM ({sql})'):
            if case is None or not str(case).strip():
                raise store.RecipeError('each row needs a case_id')
            if type(den) is not int or type(num) is not int or not 0 <= num <= den <= 1:
                raise store.RecipeError(f'case {case} needs 0/1 flags with the numerator inside the denominator')
            if den:
                try:
                    if date.fromisoformat(str(period)).isoformat() != period: raise ValueError
                except ValueError:
                    raise store.RecipeError(f'in-scope case {case} needs an ISO period_date') from None
            key = str(case)
            if key in out: raise store.RecipeError(f'case_id {key} appears more than once: one row per case')
            out[key] = (str(period or '')[:4], den, num)
        return out
    except sqlite3.Error as exc:
        raise store.RecipeError(f'the view does not run: {exc}') from exc


def totals(cases):
    by = {}
    for year, den, num in cases.values():
        d, n = by.get(year, (0, 0))
        by[year] = (d + den, n + num)
    return dict(sorted(by.items()))


def compare(a, b):
    """-> {'agree', 'periods': {year: [A, B]}, 'shared', 'different': [case ids], 'only_a', 'only_b'}. Two compiles agree when
    every period has the same denominator and numerator; case ids are compared where both compiles name the same cases."""
    ta, tb = totals(a), totals(b)
    periods = {y: [ta.get(y), tb.get(y)] for y in sorted(set(ta) | set(tb)) if y}
    shared = set(a) & set(b)
    different = sorted(c for c in shared if a[c] != b[c])
    return {'agree': all(x == y for x, y in periods.values()) and not different, 'periods': periods, 'shared': len(shared),
            'different': different, 'only_a': sorted(set(a) - set(b)), 'only_b': sorted(set(b) - set(a))}


def compile_one(definition, defs, db, extra=''):
    """One independent compile. -> {'sql', 'cases', 'steps', 'problem'}."""
    system = SYSTEM % {'rows': ROWS_SHOWN, 'turns': MAX_TURNS, 'schema': store.data_view_text(db), 'definitions': _all(defs)}
    opening = f"Write this definition: {definition['id']} ({definition.get('name') or definition['id']}): {definition['text']}" + extra
    out, steps = _loop(system, opening, db, MAX_TURNS, ('view', 'cannot'))
    if not out or 'cannot' in out or not isinstance(out.get('view'), dict):
        return {'sql': None, 'cases': None, 'steps': steps, 'problem': str((out or {}).get('cannot') or 'no view inside the turns')[:300]}
    sql = str(out['view'].get('sql') or '')
    try:
        return {'sql': sql, 'cases': _cases(sql, db), 'steps': steps, 'problem': None}
    except store.RecipeError as exc:
        # one repair with the code's reason in front of it, as a person would fix a view that does not run
        again, more = _loop(system, opening + f'\n\nYour view could not be used: {exc}\nSQL: {sql[:1500]}\nReturn a corrected view.', db, 2, ('view', 'cannot'))
        steps += more
        sql = str(((again or {}).get('view') or {}).get('sql') or '')
        try:
            return {'sql': sql, 'cases': _cases(sql, db), 'steps': steps, 'problem': None}
        except store.RecipeError as exc2:
            return {'sql': None, 'cases': None, 'steps': steps, 'problem': str(exc2)[:300]}


def review(definition, defs, a, b, diff, db):
    """-> ('A'|'B'|'neither'|None, why, steps)."""
    system = REVIEW % {'turns': REVIEW_TURNS, 'schema': store.data_view_text(db), 'definitions': _all(defs)}
    sample = diff['different'][:CASES_SHOWN] or (diff['only_a'][:CASES_SHOWN // 2] + diff['only_b'][:CASES_SHOWN // 2])
    cases = {c: {'A': a['cases'].get(c), 'B': b['cases'].get(c)} for c in sample}
    opening = (f"Definition {definition['id']}: {definition['text']}\n\nCompile A:\n{a['sql']}\n\nCompile B:\n{b['sql']}\n\n"
               f"By period [denominator, numerator] (A, B): {json.dumps(diff['periods'])}\n"
               f"Cases both name: {diff['shared']}; differing among them: {len(diff['different'])}; only in A: {len(diff['only_a'])}; only in B: {len(diff['only_b'])}.\n"
               f"Example cases as [period, in_denominator, in_numerator]: {json.dumps(cases)}")
    out, steps = _loop(system, opening, db, REVIEW_TURNS + 1, ('right',))
    right = str((out or {}).get('right') or '').strip()
    return (right if right in ('A', 'B', 'neither') else None), str((out or {}).get('why') or '')[:400], steps


def compile_definition(definition, defs, db, extra=''):
    """-> the compiled entry (installed only when 'verified' is set)."""
    started = time.monotonic()
    a = compile_one(definition, defs, db, extra)
    b = compile_one(definition, defs, db, extra)
    steps = a['steps'] + b['steps']
    entry = {'id': definition['id'], 'name': f"cust_{re.sub(r'[^a-z0-9_]', '_', definition['id'].lower())}"}
    if not a['cases'] or not b['cases']:
        entry.update({'verified': None, 'problem': a['problem'] or b['problem'], 'sql': a['sql'] or b['sql']})
    else:
        diff = compare(a['cases'], b['cases'])
        entry['comparison'] = {k: (v if k in ('agree', 'periods', 'shared') else len(v)) for k, v in diff.items()}
        if diff['agree']:
            entry.update({'verified': 'two independent compiles agree on every period and case', 'sql': a['sql']})
        else:
            right, why, more = review(definition, defs, a, b, diff, db)
            steps += more
            chosen = {'A': a, 'B': b}.get(right)
            entry.update({'verified': f'review chose compile {right}: {why}' if chosen else None, 'sql': chosen['sql'] if chosen else None,
                          'review': {'right': right, 'why': why}, 'alternatives': [a['sql'], b['sql']]})
    entry['usd'] = round(sum(s.get('usd', 0.0) for s in steps), 4)
    entry['seconds'] = round(time.monotonic() - started, 1)
    if entry.get('verified') and entry.get('sql'):
        entry['columns'] = COLUMNS_NOTE
        entry['periods'] = totals(_cases(entry['sql'], db))
    return entry


def reconcile(entry, reported, db):
    """Install gate: the compiled view must reproduce every figure the customer has already certified for this definition,
    {"2027": 0.1912} as a rate or share, or a count, by period. -> (ok, detail). Without reported figures it stays a candidate."""
    if not reported: return False, 'no customer-reported figure to reconcile with'
    try:
        cases = _cases(entry['sql'], db)
    except store.RecipeError as exc:
        return False, str(exc)
    by = totals(cases)
    misses = []
    for period, figure in reported.items():
        den, num = by.get(str(period)[:4], (0, 0))
        if isinstance(figure, float) and not den:
            misses.append(f'{period}: no denominator, reported {figure}')
            continue
        ours = round(num / den, 4) if isinstance(figure, float) else num
        if (abs(ours - figure) > 5e-4) if isinstance(figure, float) else ours != figure: misses.append(f'{period}: view {ours}, reported {figure}')
    return not misses, '; '.join(misses) or f'matches {len(reported)} reported figure(s)'


def annual_recipe(question):
    """Bind an exact customer-approved wording to a single reconciled annual measure."""
    from . import bottles, customer

    text = ' '.join(str(question).strip().rstrip('?.').split())
    matches = []
    for definition in customer.definitions():
        spec = definition.get('annual_metric')
        if not isinstance(spec, dict) or spec.get('kind') not in ('count', 'rate') or not definition.get('reconciled_source'):
            continue
        view = definition['view']['name']
        if not re.fullmatch(r'cust_[a-z0-9_]+', view) or not isinstance(spec.get('questions'), list):
            continue
        for template in spec['questions']:
            expression = bottles.pattern(template, {'year': {'type': 'year'}}) if isinstance(template, str) else None
            match = re.fullmatch(expression, text, re.I) if expression else None
            if match:
                matches.append((definition, match['year']))
                break
    if len(matches) != 1: return None
    definition, year = matches[0]
    rate = definition['annual_metric']['kind'] == 'rate'
    value = '1.0 * SUM(in_numerator) / SUM(in_denominator)' if rate else 'SUM(in_numerator)'
    label = 'rate' if rate else 'count'
    view = definition['view']
    source = view['sql'].strip().rstrip(';')
    return {'sql': f'WITH {view["name"]} AS ({source}) '
                   f'SELECT :year AS year, SUM(in_numerator) AS numerator, SUM(in_denominator) AS denominator, {value} AS {label} '
                   f'FROM {view["name"]} WHERE period_date >= :start AND period_date < :end '
                   f'HAVING {"SUM(in_denominator) > 0" if rate else "COUNT(*) > 0"}',
            'params': {'year': year, 'start': f'{year}-01-01', 'end': f'{int(year) + 1}-01-01'},
            'recipe_id': 'certified:' + definition['id'],
            'certified_definition': definition.get('name') or definition['id'], 'source_version': definition['reconciled_source']}


def compiled_path(definitions_file):
    p = Path(definitions_file)
    return p.with_name(p.stem + '.compiled.json')


REPAIR = """The customer has already certified and reported figures for this definition, and your view does not reproduce them:
%s
A reported figure is what this health system published for its own facilities under this definition. Find why your view
differs (probe the data: which organizations, which rows, which rule) and return a corrected view with the same five
columns. Do not fit the numbers by hand: the view must follow the definition's words and the data. The reported years are
the only figures you are given; your view must still cover every period."""
REPAIR_ROUNDS = 2


def repair(definition, defs, sql, mismatch, db, certified_sql=''):
    """One onboarding repair: the top-tier model sees its view, the definition and the reported figures it misses."""
    system = SYSTEM % {'rows': ROWS_SHOWN, 'turns': MAX_TURNS, 'schema': store.data_view_text(db), 'definitions': _all(defs)}
    opening = (f"Write this definition: {definition['id']} ({definition.get('name') or definition['id']}): {definition['text']}{certified_sql}\n\n"
               f"Your current view:\n{sql}\n\n" + REPAIR % mismatch)
    out, steps = _loop(system, opening, db, MAX_TURNS, ('view', 'cannot'))
    fixed = str(((out or {}).get('view') or {}).get('sql') or '')
    try:
        _cases(fixed, db)
        return fixed, steps, None
    except store.RecipeError as exc:
        return None, steps, str((out or {}).get('cannot') or exc)[:300]


def reported_path(definitions_file):
    p = Path(definitions_file)
    return p.with_name(p.stem + '.reported.json')


def _certified_block(done):
    """Definitions already reconciled, as SQL a later definition may reuse in a WITH clause (connections are read-only)."""
    ok = [(v['name'], v['sql']) for v in done['views'].values() if v.get('reconciled') and v.get('sql')]
    return ('\n\nAlready certified and reconciled definitions you may reuse (as WITH name AS (...)):\n'
            + '\n'.join(f'{n} AS ({q})' for n, q in ok)) if ok else ''


def compile_file(definitions_file):
    """Compile every definition in one customer file, reconcile each with the customer's reported figures
    (<definitions>.reported.json) and repair what misses. Saves after each one, so a stop at a provider limit keeps the rest."""
    data = json.loads(Path(definitions_file).read_text())
    defs = [d for d in data.get('definitions') or [] if d.get('id') and d.get('text')]
    rep_file = reported_path(definitions_file)
    reported = (json.loads(rep_file.read_text()).get('reported') or {}) if rep_file.exists() else {}
    out_path = compiled_path(definitions_file)
    done = json.loads(out_path.read_text()) if out_path.exists() else {'schema': 'agere-customer-compiled/1', 'source': Path(definitions_file).name, 'views': {}}
    db = store.connect()
    try:
        source_version = store.data_version(db)
        for d in defs:
            if d.get('view'): continue
            entry = done['views'].get(d['id'])
            if entry and entry.get('reconciled') and (not d.get('annual_metric') or entry.get('source_version') == source_version): continue
            figures = reported.get(d['id'])
            if not entry or not entry.get('sql'):
                print(f"compiling {d['id']} ...", flush=True)
                entry = compile_definition(d, defs, db, _certified_block(done))
            cost = entry.get('usd', 0.0)
            if entry.get('sql'):
                ok, detail = reconcile(entry, figures, db)
                rounds = 0
                while not ok and figures and rounds < REPAIR_ROUNDS:
                    rounds += 1
                    print(f"  {d['id']}: repair {rounds} ({detail})", flush=True)
                    fixed, steps, problem = repair(d, defs, entry['sql'], detail, db, _certified_block(done))
                    cost += sum(st.get('usd', 0.0) for st in steps)
                    if not fixed:
                        detail = f'repair gave no usable view: {problem}'; break
                    entry = {**entry, 'sql': fixed, 'verified': (entry.get('verified') or 'compiled') + f'; repaired against reported figures (round {rounds})'}
                    ok, detail = reconcile(entry, figures, db)
                entry.update({'reconciled': ok, 'reconciliation': detail, 'usd': round(cost, 4), 'source_version': source_version if ok else None})
                if ok:
                    entry.update({'columns': COLUMNS_NOTE, 'periods': totals(_cases(entry['sql'], db)), 'verified': entry.get('verified') or 'reconciled'})
            done['views'][d['id']] = entry
            out_path.write_text(json.dumps(done, indent=1, default=list) + '\n')
            print(f"  {d['id']}: {'INSTALLS (' + entry['reconciliation'] + ')' if entry.get('reconciled') else 'candidate only: ' + str(entry.get('reconciliation') or entry.get('problem'))} (${entry.get('usd')})", flush=True)
    finally:
        db.close()
    return done


if __name__ == '__main__':
    if len(sys.argv) >= 3 and sys.argv[1] == 'compile':
        got = compile_file(sys.argv[2])
        print(json.dumps({k: {'reconciled': bool(v.get('reconciled')), 'usd': v.get('usd')} for k, v in got['views'].items()}, indent=1))
