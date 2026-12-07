"""The built-in layer checked against the records it is built from (onboarding), so a wrong built-in table cannot make every
answer wrong at once.

Agere's semantic layer merges and derives: stays from encounter versions, hospital visits from ED and inpatient legs, own
facilities, claim flags. Its answers, and an LLM-alone arm shown the same tables, inherit any defect in them. scale_v4
found one only because a blind evaluator counted from individual inpatient visits: hospital_visit merged separate stays into
groups spanning months and dropped some (113 against 117 in 2028). The certified definitions already have to reproduce the
customer's reported figures before they install (certified.py); this applies the same rule to the built-in tables.

  count     for each layer table the top-tier model names the central thing it holds and writes two counts by year: one from
            the table, one from the other tables, closest to the raw records, never using the table itself. It is not shown
            how the table is built.
  compare   code runs both; a year that differs by more than 1% is a disagreement
  review    the top-tier model sees both counts and may probe: the table has a defect, the difference is by design, or the
            check itself was wrong
  flag      a table with a defect is named to every Agere LLM path (store.data_view_text): what is wrong and how to count
            from the source instead. The LLM-alone comparison arm never gets Agere's audit.

    python -m clinical_core.agere.tiered.layer_audit run [table ...]      writes AUDIT (resumes)
"""
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

from . import models, store

AUDIT = Path(os.environ.get('AGERE_TIERED_LAYER_AUDIT', 'artifacts/agere-tiered-core/layer-audit.json'))
TURNS = int(os.environ.get('AGERE_LAYER_AUDIT_TURNS', '6'))
REVIEW_TURNS = 4
CHECKS = 3
ROWS_SHOWN = 15
SKIP = {'own_organization', 'organization', 'clinician', 'document'}   # reference lists and the document index: nothing is merged in them

COUNT = '''You are auditing one of Agere's built-in warehouse tables before a health system relies on it. The table is
%(table)s(%(columns)s). You are not shown how it is built. A table can be right on its overall count and wrong on a part
(a grouping that merges two separate stays still has one row per group), so write up to %(checks)d checks, one for each
distinct kind of thing people will count from it (for example inpatient stays, ED visits and observation stays separately).
Each check is two SQLite queries that each return exactly two columns, year and n, counting that thing per calendar year:
  table_sql   counts it from %(table)s
  source_sql  counts the same thing from the individual records it is built from (each encounter, visit, claim, fill),
              NEVER using %(table)s and never a table of the same grouping (one sharing its identifier column)
They must count the same thing by the same date, so that a correct table gives the same n in every year. Probe the data
first (one SELECT per turn). On each turn return exactly one JSON object and nothing else:
  {"sql": "<one SELECT>"}
  {"checks": [{"what": "<the thing counted and the date used>", "table_sql": "...", "source_sql": "..."}, ...]}
  {"skip": "<why no independent count exists, for example a reference list or a model-extracted table>"}
You have at most %(turns)d turns.

Layer tables:
%(layer)s

Source tables:
%(source)s
'''

REVIEW = '''An audit of Agere's built-in table %(table)s found that it disagrees with an independent count.
What was counted: %(what)s
From the table:  %(table_sql)s
From the source: %(source_sql)s
By year [table, source]: %(years)s
Decide why. You may run up to %(turns)d queries first (one SELECT per turn). Then return exactly one JSON object:
  {"defect": "<what is wrong in the table, in one or two sentences>", "use_instead": "<how to count it from the source tables>"}
  {"by_design": "<the documented reason the two differ, such as a deliberate merge>"}
  {"check_wrong": "<why the two queries do not count the same thing>"}
On other turns return {"sql": "<one SELECT>"}.

Layer tables:
%(layer)s

Source tables:
%(source)s
'''


def _model():
    from . import analyst
    return analyst.MODEL


def _loop(system, opening, db, turns, finish):
    log, steps = [opening], []
    for turn in range(1, turns + 1):
        text, step = models._claude(_model(), system, '\n\n'.join(log) + f'\n\nTurn {turn} of {turns}.' + (' Last turn: finish now.' if turn == turns else ''))
        steps.append({**step, 'tier': 'layer_audit'})
        try:
            out = models._json(text)
            if not isinstance(out, dict): raise ValueError('not an object')
        except ValueError:
            log.append('Return exactly one JSON object.'); continue
        if any(k in out for k in finish): return out, steps
        if isinstance(out.get('sql'), str):
            try:
                columns, rows = store.run(out['sql'], db=db)
                log.append(f"Query: {out['sql']}\nRows ({len(rows)}): {json.dumps([columns, rows[:ROWS_SHOWN]], default=str)}")
            except store.RecipeError as exc:
                log.append(f'Query failed: {str(exc)[:300]}')
            continue
        log.append('Return one JSON object with "sql" or ' + ' or '.join(f'"{k}"' for k in finish) + '.')
    return None, steps


def by_year(sql, db):
    columns, rows = store.run(sql, db=db)
    if len(columns) != 2: raise store.RecipeError(f'a count returns year and n; this returns {columns}')
    out = {}
    for year, n in rows:
        if year is None: continue
        out[str(year)[:4]] = out.get(str(year)[:4], 0) + int(n or 0)
    return out


def differs(a, b):
    """Years both counts cover where they differ by more than 1%. -> {year: [table, source]}."""
    return {y: [a[y], b[y]] for y in sorted(set(a) & set(b)) if abs(a[y] - b[y]) > 0.01 * max(a[y], b[y])}


def _grouping(table, sql, db):
    """A source count that reads a table of the same grouping (sharing the audited table's identifier column) only
    re-counts the same rows: hospital_visit against visit_group passed while the grouping itself merged separate stays."""
    ident = [c[1] for c in db.execute(f'PRAGMA table_info("{table}")')][:1]
    if not ident or not ident[0].endswith('_id'): return None
    names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view') UNION SELECT name FROM sqlite_temp_master WHERE type='view'")}
    for other in names:
        if other != table and re.search(rf'\b{re.escape(other)}\b', sql, re.I):
            try:
                if ident[0] in [c[1] for c in db.execute(f'PRAGMA table_info("{other}")')][:1]: return other
            except sqlite3.Error:
                continue
    return None


def _one(table, check, fill, db):
    """-> (result, steps) for one check."""
    out = {'what': str(check.get('what'))[:300], 'table_sql': check.get('table_sql'), 'source_sql': check.get('source_sql')}
    source = str(check.get('source_sql') or '')
    if re.search(rf'\b{re.escape(table)}\b', source, re.I): return {**out, 'status': 'check_wrong', 'why': 'the source count uses the audited table itself'}, []
    same = _grouping(table, source, db)
    if same: return {**out, 'status': 'check_wrong', 'why': f'the source count reads {same}, the same grouping as {table}'}, []
    try:
        a, b = by_year(check['table_sql'], db), by_year(source, db)
    except (store.RecipeError, KeyError, TypeError, ValueError) as exc:
        return {**out, 'status': 'check_wrong', 'why': f'a count did not run: {str(exc)[:200]}'}, []
    out.update({'table_by_year': a, 'source_by_year': b, 'years_compared': len(set(a) & set(b))})
    if not out['years_compared']: return {**out, 'status': 'check_wrong', 'why': 'the two counts share no year'}, []
    bad = differs(a, b)
    if not bad: return {**out, 'status': 'agrees'}, []
    out['differs'] = bad
    verdict, steps = _loop(REVIEW % {**fill, 'what': out['what'], 'table_sql': out['table_sql'], 'source_sql': source, 'years': json.dumps(bad),
                                     'turns': REVIEW_TURNS}, f'Review {table}.', db, REVIEW_TURNS + 1, ('defect', 'by_design', 'check_wrong'))
    verdict = verdict or {}
    if verdict.get('defect'): return {**out, 'status': 'defect', 'why': str(verdict['defect'])[:500], 'use_instead': str(verdict.get('use_instead') or '')[:500]}, steps
    if verdict.get('by_design'): return {**out, 'status': 'by_design', 'why': str(verdict['by_design'])[:500]}, steps
    return {**out, 'status': 'check_wrong' if verdict.get('check_wrong') else 'unresolved', 'why': str(verdict.get('check_wrong') or 'the review did not finish')[:500]}, steps


ORDER = ('defect', 'unresolved', 'by_design', 'agrees', 'check_wrong', 'skipped')   # a table's status is its worst check's


def audit_table(table, db):
    started = time.monotonic()
    columns = [c[1] for c in db.execute(f'PRAGMA table_info("{table}")')]
    fill = {'table': table, 'columns': ', '.join(columns), 'turns': TURNS, 'checks': CHECKS, 'layer': store.schema_text(db), 'source': store.source_schema_text(db)}
    out, steps = _loop(COUNT % fill, f'Audit {table}.', db, TURNS, ('checks', 'check', 'skip'))
    checks = (out or {}).get('checks') or ([out['check']] if isinstance((out or {}).get('check'), dict) else [])
    checks = [c for c in checks if isinstance(c, dict)][:CHECKS]
    entry = {'table': table}
    if not checks:
        entry.update({'status': 'skipped', 'why': str((out or {}).get('skip') or 'no check inside the turns')[:300]})
    else:
        results = []
        for c in checks:
            got, more = _one(table, c, fill, db)
            results.append(got); steps += more
        worst = min(results, key=lambda r: ORDER.index(r['status']))
        entry.update({'status': worst['status'], 'checks': results,
                      **{k: worst[k] for k in ('what', 'why', 'use_instead', 'differs', 'table_sql', 'source_sql') if k in worst}})
    entry['usd'] = round(sum(s.get('usd', 0.0) for s in steps), 4)
    entry['seconds'] = round(time.monotonic() - started, 1)
    return entry


def load():
    """The audit of the warehouse this connection reads, or {} (another warehouse's audit never applies)."""
    # On by default from 2026-11-18: the clean scale_v4 pass with it on was 13/15 at $0.72 a question, with it off 12/15 at $0.92;
    # no answer was lost. AGERE_TIERED_LAYER_AUDIT_USE=off turns it off (the LLM-alone arm always runs with it off).
    if os.environ.get('AGERE_TIERED_LAYER_AUDIT_USE', 'on') != 'on' or not AUDIT.exists(): return {}
    try:
        data = json.loads(AUDIT.read_text())
    except (OSError, ValueError):
        return {}
    return data if data.get('warehouse') == store.schema_version() else {}


def note():
    """What every Agere LLM path is told about built-in tables with a defect. '' when none."""
    bad = [e for e in (load().get('tables') or {}).values() if e.get('status') == 'defect']
    if not bad: return ''
    return ('\n\nLAYER CHECK. An onboarding audit counted these built-in tables against the records they are built from and found '
            'defects. Do not rely on them for what is named; count from the source as stated:\n'
            + '\n'.join(f"- {e['table']} ({e.get('what')}): {e['why']} Instead: {e.get('use_instead') or 'count from the source tables'}" for e in bad))


def run(tables=None):
    data = json.loads(AUDIT.read_text()) if AUDIT.exists() else {}
    if data.get('warehouse') != store.schema_version(): data = {'schema': 'agere-layer-audit/1', 'warehouse': store.schema_version(), 'tables': {}}
    db = store.connect()
    try:
        for t in tables or [t for t in store.tables(db) if t not in SKIP and not t.startswith('cust_')]:
            if t in data['tables'] and not tables: continue   # named tables are audited again
            print(f'auditing {t} ...', flush=True)
            entry = audit_table(t, db)
            data['tables'][t] = entry
            AUDIT.parent.mkdir(parents=True, exist_ok=True)
            AUDIT.write_text(json.dumps(data, indent=1) + '\n')
            print(f"  {t}: {entry['status']}{': ' + entry['why'][:200] if entry.get('why') else ''} (${entry['usd']})", flush=True)
    finally:
        db.close()
    return data


if __name__ == '__main__':
    if len(sys.argv) >= 2 and sys.argv[1] == 'run':
        got = run(sys.argv[2:] or None)
        print(json.dumps({t: e['status'] for t, e in got['tables'].items()}, indent=1))
