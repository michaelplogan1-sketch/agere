"""Governed definitions as code checks: a proposed query that contradicts a definition is rejected before it answers.

catalogue.py states the definitions in words for the SQL writer. Words are advice; on every frozen scorecard so far the
same definitions were still missed (stay rows counted as stays, a table holding only the latest value counted as every
result, the wrong claim table, both flu vaccines not counted). Each check here reads the question and the SQL, and when the
SQL takes a reading the definition rules out, returns what to do instead. The router raises it as an execution error, so the
frontier writer gets one corrected attempt, and a saved or chosen recipe that fails a check does not answer.

Checks apply only when the question and SQL make the distinction clear. Built-in recipes (reviewed by hand) are not
checked unless a model chose them for a question.
"""
import contextvars
import os
import re
import sqlite3

ENABLED = contextvars.ContextVar('agere_governed_checks', default=None)   # None: follow AGERE_TIERED_GOVERNED (on by default)


def enabled():
    flag = ENABLED.get()
    return (os.environ.get('AGERE_TIERED_GOVERNED', 'on') == 'on') if flag is None else bool(flag)


def _reads(sql, table):
    return re.search(rf'(?i)\b(?:from|join)\s+(?:main\.)?"?{table}"?(?:\s|$|\)|,)', sql) is not None


def _has(text, pattern):
    return re.search(pattern, text, re.I) is not None


def _about_records(q):
    """A question written in the warehouse's own column names (admit_date, net_payer_paid_cents, {year} templates aside) or
    about a table's types and rows asks about those records as stored, not about the governed measure."""
    names = [w for w in re.findall(r'\b[a-z][a-z0-9]*_[a-z0-9_]+\b', q.lower())]
    return bool(names) or _has(q, r'\bstay types?\b|\bby type\b|\btype of stay|\bclaim rows?\b|\brows?\b|\brecorded\b.*\btime\b')


def _sql_tree(sql):
    import sqlglot
    try:
        return sqlglot.parse_one(sql, read='sqlite')
    except (sqlglot.errors.ParseError, sqlglot.errors.TokenError):
        return None


def explicit_window_issue(question, reads):
    """Require the boundaries of one explicit inclusive date window in executed SQL."""
    from datetime import date, timedelta

    unquoted = re.sub(r'[“"][^”"]+[”"]', '', question)
    windows = re.findall(r'\bfrom (20\d{2}-\d{2}-\d{2}) through (20\d{2}-\d{2}-\d{2})\b',
                         unquoted, re.I)
    if len(windows) != 1:
        return None
    start, end = windows[0]
    try:
        before = (date.fromisoformat(start) - timedelta(days=1)).isoformat()
        after = (date.fromisoformat(end) + timedelta(days=1)).isoformat()
    except ValueError:
        return None
    if start > end:
        return None
    expected = {'lower_inclusive': {start}, 'lower_exclusive': {before},
                'upper_inclusive': {end}, 'upper_exclusive': {after}}
    if start.endswith('-01') and after.endswith('-01'):
        for name, value in zip(expected, (start, before, end, after)):
            expected[name].add(value[:7])
    for sql, params in reads:
        for bounds in _comparison_bounds(sql, params):
            lower = any(bounds[name] & expected[name] for name in ('lower_inclusive','lower_exclusive'))
            upper = any(bounds[name] & expected[name] for name in ('upper_inclusive','upper_exclusive'))
            if lower and upper:
                return None
    return ('The executed result needs both requested date boundaries, '+start+' and '+end+
            ' inclusive, on the same source field.')


def _comparison_bounds(sql, params):
    from collections import defaultdict
    from sqlglot import exp

    tree = _sql_tree(sql)
    if tree is None:
        return []
    bounds = defaultdict(lambda: defaultdict(set))
    operators = {
        exp.GTE: ('lower_inclusive', 'upper_inclusive'),
        exp.GT: ('lower_exclusive', 'upper_exclusive'),
        exp.LTE: ('upper_inclusive', 'lower_inclusive'),
        exp.LT: ('upper_exclusive', 'lower_exclusive'),
    }

    def bind(field, value, kind):
        if field.find(exp.Column) is None or value.find(exp.Column) is not None:
            return
        if isinstance(value, exp.Placeholder):
            bound = params.get(value.name)
            bound = bound.get('value') if isinstance(bound, dict) else bound
        elif isinstance(value, exp.Literal) and value.is_string:
            bound = value.this
        else:
            return
        if isinstance(bound, str):
            # Identically spelled columns in distinct subqueries are distinct scopes.
            key = (id(field.find_ancestor(exp.Select)), field.sql(dialect='sqlite').casefold())
            bounds[key][kind].add(bound)

    for condition in tree.find_all(exp.Where, exp.Having, exp.Join, exp.If, exp.Filter):
        for comparison in condition.find_all(exp.Between, exp.EQ, *operators):
            if isinstance(comparison, exp.Between):
                bind(comparison.this, comparison.args['low'], 'lower_inclusive')
                bind(comparison.this, comparison.args['high'], 'upper_inclusive')
            else:
                kinds = operators.get(type(comparison))
                if kinds:
                    bind(comparison.this, comparison.expression, kinds[0])
                    bind(comparison.expression, comparison.this, kinds[1])
                else:
                    for kind in ('lower_inclusive', 'upper_inclusive'):
                        bind(comparison.this, comparison.expression, kind)
                        bind(comparison.expression, comparison.this, kind)
    return bounds.values()


def calendar_month_ranges(sql, db):
    """Bind full-month range literals to the verified storage grain of member_month.month."""
    if not isinstance(sql, str) or not enabled() or 'member_month' not in sql.lower() or "-01'" not in sql:
        return sql
    from sqlglot import exp
    from sqlglot.errors import OptimizeError
    from sqlglot.optimizer.scope import traverse_scope
    from .warehouse_prompt import member_month_formats

    tree = _sql_tree(sql)
    if not isinstance(tree, exp.Query):
        return sql
    replacements = []
    for scope in traverse_scope(tree):
        where = scope.expression.args.get('where')
        if not where or not isinstance(where.this, exp.And):
            continue
        try:
            sources = scope.selected_sources
        except OptimizeError:
            continue
        ranges = {}
        for predicate in where.this.flatten():
            if not isinstance(predicate, (exp.GTE, exp.LT)):
                continue
            column, bound = predicate.this, predicate.expression
            if not isinstance(column, exp.Column) or column.name.lower() != 'month':
                continue
            if not isinstance(bound, exp.Literal) or not bound.is_string:
                continue
            if not re.fullmatch(r'\d{4}-(?:0[1-9]|1[0-2])-01', bound.this):
                continue
            alias = column.table or (next(iter(sources)) if len(sources) == 1 else None)
            source = sources.get(alias, (None, None))[1]
            if not isinstance(source, exp.Table) or source.name.lower() != 'member_month' or source.db not in ('', 'main'):
                continue
            ranges.setdefault(alias, {}).setdefault(type(predicate), []).append(bound)
        for bounds in ranges.values():
            lower, upper = bounds.get(exp.GTE, []), bounds.get(exp.LT, [])
            if len(lower) == len(upper) == 1 and lower[0].this < upper[0].this:
                replacements.extend([lower[0], upper[0]])
    if not replacements:
        return sql
    try:
        formats = member_month_formats(db)
    except sqlite3.Error:
        return sql
    if formats != ['YYYY-MM'] or any('start' not in node.meta or 'end' not in node.meta for node in replacements):
        return sql
    # Change only the literal spans. Keep dialect, identifier quoting, parameters and comments intact.
    for bound in sorted(replacements, key=lambda node: node.meta['start'], reverse=True):
        start, stop = bound.meta['start'], bound.meta['end'] + 1
        sql = sql[:start] + "'" + bound.this[:7] + "'" + sql[stop:]
    return sql


def bind_query_periods(sql, db, cohort):
    bound = calendar_month_ranges(sql, db)
    if bound != sql:
        from ..clinical import ask_context
        ask_context.remember('calendar_month_bounds', {'proposed_sql': sql, 'executed_sql': bound,
            'reason': 'The received membership source stores calendar months as YYYY-MM.'}, cohort=cohort)
    from . import calendar_sql
    result = calendar_sql.bind(bound, db) if enabled() else bound
    if result != bound:
        from ..clinical import ask_context
        ask_context.remember('calendar_day_offset', {'proposed_sql':bound,'executed_sql':result,
                             'reason':'SQLite day arithmetic on ISO text uses date modifiers.'},cohort=cohort)
    return result


def _admission_membership(sql):
    """Recognize raw admission reads that can only establish patient membership."""
    from sqlglot import exp
    from sqlglot.errors import OptimizeError
    from sqlglot.optimizer.scope import traverse_scope

    tree = _sql_tree(sql)
    if tree is None:
        return False
    try:
        reads = [scope for scope in traverse_scope(tree) if any(
            isinstance(source, exp.Table) and source.name.casefold() in ('stay', 'utilization_event')
            for _, source in scope.selected_sources.values())]
    except OptimizeError:
        return False
    for scope in reads:
        query = scope.expression
        if not isinstance(query, exp.Select) or query.args.get('having') or any(
                isinstance(node, (exp.AggFunc, exp.Window)) for node in scope.walk()):
            return False
        parent = query.parent
        if isinstance(parent, exp.Exists):
            local = {alias.casefold() for alias in scope.selected_sources}
            if not any(
                isinstance(eq.left, exp.Column) and isinstance(eq.right, exp.Column)
                and eq.left.name.casefold() == eq.right.name.casefold() == 'patient_id'
                and eq.left.table and eq.right.table
                and ((eq.left.table.casefold() in local) != (eq.right.table.casefold() in local))
                for eq in scope.find_all(exp.EQ)
            ):
                return False
            continue
        fields = query.selects
        if len(fields) != 1 or not isinstance(fields[0], exp.Column) or fields[0].name.casefold() != 'patient_id':
            return False
        # An IN subquery never multiplies the outer rows. A joined cohort must
        # have one row per patient before its rows can safely filter a measure.
        if isinstance(parent, exp.Subquery) and isinstance(parent.parent, exp.In):
            continue
        group = query.args.get('group')
        if not query.args.get('distinct') and not (
                group and group.expressions == fields and not group.args.get('grouping_sets')):
            return False
    return bool(reads)


def _recorded_admission_date_lookup(question, sql):
    """A request for dated records can select an intake row instead of measuring episodes."""
    if not _has(question, r'\b(?:first|last|earliest|latest|most recent)\s+(?:(?:recorded|documented|inpatient|hospital)\s+)*(?:admission|stay)\b'):
        return False
    if not _has(question, r'\b(?:when|dates?)\b'):
        return False
    from sqlglot import exp
    query = _sql_tree(sql)
    if not isinstance(query, exp.Select) or query.find(exp.AggFunc, exp.Window):
        return False
    limit, order = query.args.get('limit'), query.args.get('order')
    return (limit is not None and isinstance(limit.expression, exp.Literal) and limit.expression.this == '1'
            and order is not None and any(column.name.casefold() in ('event_date', 'admit_date', 'admission_date')
                                          for column in order.find_all(exp.Column))
            and any(column.name.casefold() in ('event_date', 'admit_date', 'admission_date',
                                               'end_date', 'discharge_date')
                    for field in query.selects for column in field.find_all(exp.Column)))


def whole_stays(q, s):
    """A hospital stay is counted once: use stay_episode, not stay rows or inpatient utilization events."""
    asks = _has(q, r'\b(?:stays?|admissions?|admitted|hospitali[sz]\w*|discharg\w*|readmi\w*|length of stay|los)\b')
    if not asks or _about_records(q) or _has(q, r'observation|\bed\b|emergency|utilization event|stay records?|stay rows?|\brecords? of\b|each record|source rows?'): return None
    if _reads(s, 'stay_episode'): return None
    if re.search(r'\bvisit groups?\b', q, re.I) and (_reads(s, 'visit_group') or _reads(s, 'inpatient_transition')):
        return None
    # A question about the stay table's own columns (discharge_known, readmitted_30d, los_days_elapsed ...) is about its rows.
    if _has(q, r'\b(?:discharge_known|readmitted_30d|days_to_readmission|los_days\w*|discharge_date_source|discharge_time_utc|admit_time_utc|stay_source|stay table)\b'): return None
    # Preserve episode rules when the question actually requests an episode
    # count, a per-patient episode threshold, or an episode-based outcome.
    episodes = _has(q, r'\b(?:how many|number of|count(?: of)?)\s+(?:(?:the|all|total|distinct|inpatient|hospital|qualifying|recorded)\s+)*(?:stays?|admissions?|episodes?|hospitali[sz]ations?)\b'
                       r'|\b(?:stay|admission|episode|hospitali[sz]ation)\s+(?:count|rate)\b|\breadmi\w*\b'
                       r'|\b(?:length of stay|duration|how long|los)\b|\b(?:how many|number of)\s+(?:days?|hours?|minutes?|nights?)\b'
                       r'|\b(?:multiple|repeat(?:ed)?|(?:exactly|at most|more than|fewer than)\s+\w+|at least\s+(?!one\b|1\b)\w+|two or more)\s+(?:(?:inpatient|hospital)\s+)*(?:stays?|admissions?|episodes?|hospitali[sz]ations?)\b'
                       r'|\b(?:admitted|hospitali[sz]ed)\b[^,?;]{0,30}\b(?:twice|multiple times|more than once)\b')
    # Counting distinct patients gives the same number from stay rows as from merged stays.
    aggregates = re.findall(r'(?i)\b(count|sum|avg|min|max|total)\s*\(\s*(distinct\s+)?([\w.]*)', s)
    if not episodes and aggregates and all(a[0].lower() == 'count' and a[1] and a[2].split('.')[-1].lower() == 'patient_id' for a in aggregates): return None
    own_merge = _has(s, r'over\s*\(\s*partition\s+by\s+patient_id') and _has(s, r'discharge_date')   # a query that merges stays itself
    if own_merge: return None
    if _reads(s, 'stay') or (_reads(s, 'utilization_event') and _has(s, r"'inpatient'")):
        if not episodes and _recorded_admission_date_lookup(q, s): return None
        cohort = _has(q, r'\b(?:for|among|of|on)\s+(?:the\s+)?(?:patients?|people|members?|those)\b')
        if cohort and not episodes and _admission_membership(s): return None
        return ('Governed definition: a hospital stay is counted once. For a count of people with an inpatient event, count DISTINCT patient_id in the final result. For a count of stays read stay_episode (one row per inpatient stay after repeated, '
                'overlapping and continuing stay rows are merged: patient_id, admit_date, discharge_date, los_days, is_readmission, '
                'readmitted_within_30_days) instead of stay rows or inpatient utilization events.')
    return None


def pcp_practice(q, s):
    """An explicit PCP practice and payer attribution describe different populations."""
    if not _has(q, r'\b(?:pcp|primary[ -]care(?: (?:provider|physician))?)\s+practice\b') or not _reads(s, 'member_month'):
        return None
    from sqlglot import exp
    tree = _sql_tree(s)
    if tree is None:
        return None
    # A top-level output column doesn't constrain the cohort. Keep fields used
    # inside a derived query, where an outer restriction can use their aliases.
    selection = {col.name.casefold() for col in tree.find_all(exp.Column)
                 if (clause := col.find_ancestor(exp.Where, exp.Join, exp.Having, exp.Group, exp.Select))
                 is not None and clause is not tree}
    if 'attribution_practice_id' not in selection or 'pcp_practice_id' in selection:
        return None
    return ('Governed definition: use patient.pcp_practice_id to select the requested PCP practice. '
            'Member-month attribution is a separate payer relationship.')


def latest_for_period(q, s):
    """measurement_latest holds only each patient's latest value; counts or averages of results use measurement."""
    if _reads(s, 'measurement_latest') and not _has(q, r'\b(?:latest|most recent|current|last|newest|currently)\b'):
        return ('Governed definition: measurement_latest holds only each patient\'s most recent value of a concept. To count patients '
                'with a result, or count or average results, read measurement.')
    return None


def spend_flag(q, s):
    """Spend and claim counts include only payer_claim rows with counts_in_metrics = 1."""
    if not _reads(s, 'payer_claim') or _has(s, r'counts_in_metrics') or _about_records(q): return None
    if _has(q, r'duplicate|void|superseded|every version|all claim records|including (?:duplicates|voids)'): return None
    return ('Governed definition: spend and claim counts use payer_claim rows with counts_in_metrics = 1 (duplicate submissions, '
            'superseded and voided claims are 0). Add that filter.')


def _claim_only_phrases():
    """Columns only the claim table has (net_payer_paid_cents, benefit_year, first_payer_cash_date ...), written as words."""
    from . import store
    cache = store.scoped('claim_only_phrases')   # per warehouse; a failed read is not remembered
    if 'p' not in cache:
        try:
            db = store.connect()
            cols = lambda t: {r[1] for r in db.execute(f'PRAGMA table_info("{t}")')}
            only = cols('claim') - cols('payer_claim') - {'claim_id', 'patient_id', 'payer', 'service_date'}
            db.close()
        except Exception:
            return []
        cache['p'] = sorted(c.replace('_cents', '').replace('_', ' ') for c in only)
    return cache['p']


def spend_table(q, s):
    """Spend, paid amounts and claim counts come from payer_claim; the claim table is for denials and adjudication."""
    if not _reads(s, 'claim') or _reads(s, 'payer_claim') or _about_records(q) or _revenue_cycle(q): return None   # revenue cycle: hospital_billing
    if any(phrase in q.lower() for phrase in _claim_only_phrases()): return None   # the question asks for the claim table's own fields
    if _has(q, r'deni|adjudicat|billed|allowed|status|resubmi|reversal|reprocess'): return None
    if _has(q, r'paid|spend|spent|cost|pmpm|per member|dollar|\bclaims?\b'):
        return ('Governed definition: spend, paid amounts and claim counts come from payer_claim (paid_cents, counts_in_metrics = 1, '
                'dated by service_from). The claim table is for denials and adjudication.')
    return None


def condition_source(q, s):
    """'Condition records' / 'the condition table' means condition; 'on record from any source' means concept_patient."""
    if _has(q, r'condition (?:table|records?)|conditions table|clinical (?:condition|record)|problem list'):
        if _reads(s, 'concept_patient') and not _reads(s, 'condition'):
            return 'Governed definition: the question names the clinical condition records: read condition, not concept_patient.'
    if _has(q, r'any source|from any|including claims|claims diagnos|on record from'):
        if _reads(s, 'condition') and not _reads(s, 'concept_patient'):
            return "Governed definition: a condition on record from any source is concept_patient with kind 'condition'."
    return None


def appointment_status(q, s):
    """No-shows and cancellations are appointment.final_status, unless the question asks about the outcome column."""
    if not _reads(s, 'appointment') or not _has(q, r'no[- ]?shows?|cancel|status'): return None
    if _has(s, r'\boutcome\b') and not _has(s, r'final_status') and not _has(q, r'\boutcome'):
        return "Governed definition: a no-show is final_status 'no_show' and a cancellation final_status 'cancelled'; use final_status, not outcome."
    return None


def flu_vaccines(q, s):
    """A flu shot is vaccine 'influenza' or 'influenza high-dose'."""
    if not _has(q, r'\bflu\b|influenza') or _has(q, r'standard[- ]dose|not high|excluding high|only influenza'): return None
    if _has(s, r"'influenza'") and not _has(s, r'high[- ]dose|influenza%|like\s+\'%?influenza'):
        return "Governed definition: a flu shot is vaccine 'influenza' or 'influenza high-dose': count both."
    return None


def _aco_payers():
    """The ACO payer ids the contract files name (aco_contract): the customer's own, never a built-in identifier."""
    from . import aco
    return {str(row[1]).lower() for row in aco.contracts()}


def _explicit_payer_roster(question, sql):
    """A named payer's attribution roster is defined by its member-month records."""
    from sqlglot import exp
    from sqlglot.errors import OptimizeError
    from sqlglot.optimizer.scope import traverse_scope

    if _has(question, r'\b(?:contract|benchmark|quality|payment|claim|settlement|expenditure|savings|cost|spend)\w*\b'):
        return False
    named = re.match(r"\s*(?:for|among)\s+(?:payer\s+)?([\w]+(?:[-_][\w]+)+)\s+(?:attribution|members?\b|roster\b)", question, re.I)
    if not named:
        return False
    payer = named[1].casefold()
    tree = _sql_tree(sql)
    if tree is None:
        return False
    reads = 0
    try:
        for scope in traverse_scope(tree):
            sources = [(alias, source) for alias, (_, source) in scope.selected_sources.items()
                       if isinstance(source, exp.Table)]
            if not sources:
                continue
            if len(sources) != 1 or len(scope.selected_sources) != 1:
                return False
            alias, table = sources[0]
            if table.name.casefold() != 'member_month':
                return False
            where = scope.expression.args.get('where')
            if where is None:
                return False
            conjuncts = where.this.flatten() if isinstance(where.this, exp.And) else [where.this]
            scoped = False
            for condition in conjuncts:
                if not isinstance(condition, exp.EQ):
                    continue
                column, value = condition.this, condition.expression
                if (isinstance(column, exp.Column) and column.name.casefold() == 'payer_id'
                        and (not column.table or column.table.casefold() == alias.casefold())
                        and isinstance(value, exp.Literal) and value.is_string
                        and value.this.casefold() == payer):
                    scoped = True
            if not scoped:
                return False
            reads += 1
    except OptimizeError:
        return False
    return reads > 0


def aco_population(q, s):
    """The ACO (MSSP) population is the members of the payer named in the ACO contract, not every Medicare member."""
    if not _has(q, r'\baco\b|\bmssp\b|accountable care|shared savings'): return None
    # Any patient data read for an ACO question is the ACO's members' (proof_v8: ED visits counted for everyone); only a
    # question about the contract terms alone reads no population.
    tables = set(re.findall(r'(?i)\b(?:from|join)\s+(?:main\.)?"?([a-z_][a-z0-9_]*)', s)) - {'aco_contract'}
    if not tables: return None
    low = s.lower()
    if re.search(r'payer_id\s+in\s*\(\s*select\s+(?:\w+\.)?payer_id\s+from\s+aco_contract', low) or any(f"'{p}'" in low for p in _aco_payers()):
        return None
    if _explicit_payer_roster(q, s):
        return None
    return ("Governed definition: the ACO (MSSP) population is the members with a member_month row in the year for the payer named "
            "in aco_contract, and its spend is that payer's claims with counts_in_metrics = 1. Filter with "
            "payer_id IN (SELECT payer_id FROM aco_contract).")


def hospital_visit_rules(q, s):
    """ED times and the sepsis and heart failure cohorts come from hospital_visit, which applies the governed timing rules."""
    if _reads(s, 'hospital_visit') or _about_records(q): return None
    ed_time = _has(q, r'length of stay in the (?:ed|er|emergency)|(?:ed|er|emergency department) length of stay|boarding|\bboard(?:ed)?\b|throughput|door[- ]to|time in the (?:ed|er|emergency)|hours in the (?:ed|er|emergency)')
    if ed_time and (_reads(s, 'visit_group') or _reads(s, 'utilization_event') or _reads(s, 'encounter') or _reads(s, 'adt_visit')):
        return ('Governed definition: ED times come from hospital_visit (ed_minutes, boarding_minutes: minute-level times only, 0 to 72 hours, '
                'departure of an admitted patient = inpatient admission time). Read hospital_visit, not raw timestamps.')
    cohort = _has(q, r'sepsis|septic|heart failure|\bhf\b') and _has(q, r'hospitali[sz]|admi(?:t|ssion)|stay|mortality|died|death|readmi|length of stay')
    if cohort and any(_reads(s, x) for x in ('condition', 'diagnosis_any', 'concept_patient', 'encounter_diagnosis')):
        return ('Governed definition: sepsis and heart failure hospitalizations are hospital_visit rows with has_inpatient = 1 and is_sepsis = 1 or '
                'is_heart_failure = 1 (principal diagnosis), with length of stay and readmission from the stay_episode the visit falls in.')
    return None


def _revenue_cycle(q):
    """The hospital's own revenue cycle framing (HFMA terms, or 'our' denials); 'claims ever denied' in general is not."""
    if _has(q, r'\bever\b'): return False
    hfma = _has(q, r'initial|first[- ]pass|final deni|overturn|appeal|days to (?:pay|payment|submit|bill)|payment lag|clean claim|revenue cycle|write[- ]off|first adjudicat|'
                   r'(?:claim )?submi(?:t|ssion)\w*\b.{0,30}\b(?:payment|paid|cash)|(?:discharge|service)\b.{0,30}\b(?:claim )?submi(?:t|ssion)|days to (?:get )?paid|time to (?:payment|bill|submit)')
    ours = _has(q, r'deni') and _has(q, r'\b(?:our|we|us|hospital|health system|billing|billed|submitted)\b')
    return bool(hfma or ours)


def hospital_billing(q, s):
    """Revenue cycle questions read the health system's own claims: claim_source 'medical_claims'."""
    if not _reads(s, 'claim') or _about_records(q) or not _revenue_cycle(q): return None
    if not _has(s, r"medical_claims'") or _has(s, r"claim_source\s*(?:=|in\s*\()\s*'payer_medical_claims'"):
        return ("Governed definition: the health system's billing is claim rows with claim_source = 'medical_claims', by "
                "first_adjudication_date; payer_medical_claims rows are payer reports, not the hospital's claims.")
    return None


def unrequested_discharge_exclusion(question, sql):
    """An explicit index definition includes in-hospital deaths unless the requester excludes them."""
    if not _has(question,r'\bvisit groups?\b') or not _has(question,r'known discharge|all dispositions'):
        return None
    from . import catalogue
    audience_removed=catalogue.facility_scope_text(question)
    if _reads(sql,'own_organization') and audience_removed!=str(question).lower() and not re.search(
            r'\bour\b.{0,35}\b(?:hospital|facilit|site|practice|unit)|\bwe (?:admit|treat|discharge)',audience_removed):
        return 'The committee is the audience. The question does not limit eligible discharges to a configured list of owned facilities.'
    if _has(question,r'expir|death|died|deceas|mortal|aliv|surviv|living|exclud|except|eligib\w* for follow.up'):
        return None
    if not _has(sql,r'\bdisposition\b') or not _has(sql,r"""['"](?:expired|deceased|died|death)['"]"""):
        return None
    from sqlglot import exp
    tree=_sql_tree(sql)
    for predicate in tree.find_all(exp.Where) if tree is not None else ():
        if any(c.name.lower()=='disposition' for c in predicate.find_all(exp.Column)) and any(
                v.is_string and v.this.lower() in ('expired','deceased','died','death') for v in predicate.find_all(exp.Literal)):
            return 'The stated index definition includes every qualifying visit group. A disposition restriction changes that denominator.'
    return None


CHECKS = (aco_population, hospital_billing, hospital_visit_rules, whole_stays, unrequested_discharge_exclusion, pcp_practice, latest_for_period, spend_flag, spend_table, condition_source, appointment_status, flu_vaccines)


def check(question, sql, params=None):
    """-> the messages of every governed definition the SQL contradicts for this question ([] when none). Parameter values
    are read as if written into the SQL (a recipe's :kind = 'inpatient' is a literal 'inpatient')."""
    if not enabled(): return []
    text = str(sql)
    for name, value in (params or {}).items():
        if isinstance(value, dict): value = value.get('value')
        if isinstance(value, str): text = re.sub(rf':{re.escape(name)}\b', "'" + value.replace("'", "''") + "'", text)
    q, s = ' ' + str(question) + ' ', ' '.join(text.split())
    # SQL that reads a customer definition view this question calls for follows the customer's certified definition, which
    # overrides the built-in ones (customer.py): the built-in checks do not apply to it.
    from . import customer
    applying = {d['view']['name'].lower() for d in customer.definitions() if isinstance(d.get('view'), dict) and d['view'].get('name')
                and re.search(d.get('applies_when') or r'(?!)', q, re.I)}
    if any(_reads(s, v) for v in applying): return []
    if applying:   # a customer definition governs this question and the SQL reads none of its views: it does not answer
        return ['Customer definition: this question is governed by the customer\'s certified definition; read '
                + ' or '.join(sorted(applying)) + ' instead of re-deriving it.']
    return [m for m in (c(q, s) for c in CHECKS) if m]
