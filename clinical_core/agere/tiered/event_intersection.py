"""Compute intersections after applying one reporting interval to every event input."""
from dataclasses import dataclass
import re

from .scoped_analytics import calendar_period


@dataclass(frozen=True)
class Relation:
    table: str
    clock: str
    fields: tuple[str, ...]
    mention: str


SOURCES = {
    'screen': Relation('social_need', 'event_date', ('need', 'positive', 'source_stream'), r'screen'),
    'appointment': Relation('appointment', 'scheduled_date', ('final_status',), r'appointment'),
    'pharmacy_claim': Relation('pharmacy_claim_event', 'event_date', ('status',), r'pharmacy claim'),
    'visit': Relation('visit', 'event_date', ('type_concept', 'status'), r'visits?|encounters?'),
    'measurement': Relation('measurement', "coalesce(date(event_time),event_date)", ('name', 'unit'), r'.'),
}

CONTRACT = (
    'Count unique keys in two source-defined event sets and their intersection during the one given reporting '
    'interval. Every input uses that same interval. A person can have the two events on different dates; '
    'for a single patient chart the key is the UTC date of an exact numeric measurement, and all matching dates are returned. '
    'Return args with left and right, each {"source":"a supplied source","filters":{"field":"observed exact value"}}. '
    'Use only supplied fields and source labels. Preserve positivity, source feed, measurement kind and units exactly, '
    'including a domain or feed shared by both groups. Use numeric 1 or 0 for screen positivity. '
    'Do not count events, calculate rates, infer treatment, or apply this operation to relative or differently dated event sets. '
    'If any requested condition is outside these operations, return uncovered. Do not duplicate an event set.'
)


def applicable(question, personal):
    text = question.casefold()
    if not re.search(r'\b(?:both|intersection|overlap)\b', text):
        return False
    # Calendar parsing here is deliberately limited to one shared period of whole months.
    # Explicit days, frequencies and unequal windows need a richer plan.
    extra_numbers = re.sub(r'\b(?:19|20)\d{2}\b', '', text)
    if re.search(r'\d', extra_numbers):
        return False
    if not calendar_period(text) or re.search(
        r'\b(?:ever|previously|history|before|after|prior|subsequent|within|quarter|first|last|week|weekend|weekday|through today|as of|any year|all years|same (?:day|visit|encounter)|by (?:month|week|site)|follow.up)\b',
        text,
    ):
        return False
    if personal:
        return bool(re.search(r'\b(?:days|dates)\b', text) and re.search(r'\bUTC\b', question, re.I))
    return bool(re.search(r'\b(?:people|persons|patients)\b', text) and any(
        re.search(spec.mention, text) for name, spec in SOURCES.items() if name != 'measurement'
    ))


def vocabulary(db, question, personal):
    choices = {}
    for name, spec in SOURCES.items():
        if personal != (name == 'measurement') or not re.search(spec.mention, question, re.I):
            continue
        # Measurement name and unit must describe the same observed quantity.
        if personal:
            pairs = db.execute('SELECT DISTINCT name,unit FROM measurement WHERE name IS NOT NULL AND unit IS NOT NULL ORDER BY name,unit LIMIT 181').fetchall()
            if len(pairs) == 181:
                continue
            choices[name] = [{'name': label, 'unit': unit} for label, unit in pairs]
        else:
            values = {}
            for field in spec.fields:
                rows = db.execute(f'SELECT DISTINCT {field} FROM {spec.table} WHERE {field} IS NOT NULL ORDER BY 1 LIMIT 81').fetchall()
                if len(rows) < 81:
                    values[field] = [r[0] for r in rows]
            choices[name] = values
    return choices


def _input(binding, choices, person, prefix, params):
    if not isinstance(binding, dict) or set(binding) != {'source', 'filters'}:
        raise ValueError('Each event set needs a source and its filters.')
    name = binding['source']
    filters = binding['filters']
    if not isinstance(name, str) or name not in choices or not isinstance(filters, dict) or not filters:
        raise ValueError('Unbound event set.')
    spec = SOURCES[name]
    clauses = [f'{spec.clock} BETWEEN :scope_start AND :scope_end', 'patient_id IS NOT NULL']
    if person:
        if filters not in choices[name]:
            raise ValueError('No matching source measurement and unit.')
        clauses.extend(["patient_id=:chart_person", "typeof(value) IN ('real','integer')", "coalesce(result_current,1)=1",
                        "excluded_reason IS NULL", "coalesce(value_censor,'') IN ('','=')"])
        params['chart_person'] = person
        key = spec.clock
    else:
        if any(field not in choices[name] or value not in choices[name][field] for field, value in filters.items()):
            raise ValueError('Unrecognized event field or value.')
        key = 'patient_id'
    labels = []
    for field, value in sorted(filters.items()):
        param = f'{prefix}_{field}'
        params[param] = value
        clauses.append(f'{field}=:{param}')
        labels.append(f'{field}={value}')
    title = spec.table + ' (' + ', '.join(labels) + ')'
    return 'SELECT DISTINCT ' + key + ' AS member FROM ' + spec.table + ' WHERE ' + ' AND '.join(clauses), title


def execute(question, args, choices, people, as_of, db, select):
    span = calendar_period(question)
    if not span or span[1] > as_of or not isinstance(args, dict) or set(args) != {'left', 'right'} or args['left'] == args['right']:
        raise ValueError('Two distinct event definitions and one complete period are required.')
    params = dict(scope_start=span[0], scope_end=span[1])
    person = people[0] if people else None
    bindings = [args['left'], args['right']]
    # A binder cannot silently drop a requested event feed or screening polarity.
    for binding in bindings:
        if not isinstance(binding, dict) or not isinstance(binding.get('filters'), dict):
            raise ValueError('Incomplete event criteria.')
    sources = {binding.get('source') for binding in bindings}
    if sources != set(choices):
        raise ValueError('The proposed inputs do not cover the named sources.')
    for binding in bindings:
        if binding['source'] == 'screen':
            filters = binding['filters']
            feeds = [feed for feed in choices['screen'].get('source_stream', [])
                     if re.search(r'(?<!\w)' + re.escape(feed) + r'(?!\w)', question, re.I)]
            if len(feeds) == 1 and filters.get('source_stream') != feeds[0]:
                raise ValueError('The specified screening feed must bind every screening set.')
            if re.search(r'\bpositive\b', question, re.I) and not re.search(r'\bnegative\b', question, re.I) and filters.get('positive') != 1:
                raise ValueError('Screening positivity must constrain the event set.')
    left, left_title = _input(args['left'], choices, person, 'left', params)
    right, right_title = _input(args['right'], choices, person, 'right', params)
    common = f'WITH left_set AS ({left}), right_set AS ({right}), shared AS (SELECT member FROM left_set INTERSECT SELECT member FROM right_set) '
    sql = common + ('SELECT (SELECT count(*) FROM left_set) AS left_count, '
                    '(SELECT count(*) FROM right_set) AS right_count, (SELECT count(*) FROM shared) AS intersection_count')
    row = select(db, sql, params, people)[0]
    key = 'UTC dates' if person else 'distinct people'
    row.update(left_definition=left_title, right_definition=right_title, period_start=span[0], period_end=span[1])
    summary = (f"From {span[0]} through {span[1]}, {row['intersection_count']} {key} met both criteria. "
               f"{left_title}: {row['left_count']} {key}. {right_title}: {row['right_count']} {key}.")
    if person:
        if row['intersection_count'] > 120:
            raise ValueError('The complete list exceeds the chart display limit.')
        dates = select(db, common + 'SELECT member AS day FROM shared ORDER BY member', params, people)
        row['matching_dates'] = ', '.join(r['day'] for r in dates)
        summary += ' Matching UTC dates: ' + (row['matching_dates'] or 'none') + '.'
    return [row], summary


def planner_query(question, sql):
    """Inherit an explicit shared reporting period when a planner composes its own aggregate.

    Resolve real source tables through SQL scopes. A same-named CTE, a dimension
    lookup and an aggregate asking for a lookback must keep their own semantics.
    """
    if not applicable(question, False) or not re.search(r'\b(?:that|the same|during the) year\b', question, re.I):
        return sql
    if not re.search(r'\bcount\s*\(', sql, re.I):
        return sql
    from sqlglot import exp
    from sqlglot.errors import OptimizeError
    from sqlglot.optimizer.scope import traverse_scope
    from .governed import _sql_tree

    tree = _sql_tree(sql)
    if not isinstance(tree, exp.Query):
        return sql
    expected = {spec.table: spec for name, spec in SOURCES.items()
                if name != 'measurement' and re.search(spec.mention, question, re.I)}
    refs = []
    try:
        for scope in traverse_scope(tree):
            for _, source in scope.selected_sources.values():
                if isinstance(source, exp.Table) and source.db in ('', 'main') and source.name.lower() in expected:
                    refs.append(source)
    except OptimizeError:
        return sql
    if not refs or {t.name.lower() for t in refs} != set(expected):
        return sql
    if any(re.search(r'all_(?:time|years)|lifetime', col.alias, re.I) for col in tree.find_all(exp.Alias)):
        raise ValueError('The original question places every qualifying event and the denominator in the same reporting period. Remove all-years selections and compute the requested intersection in that period.')
    lo, hi = calendar_period(question)
    for table in refs:
        # The registry owns the table and clock. User/model text never supplies identifiers or a date.
        spec = expected[table.name.lower()]
        original = table.copy()
        original.set('alias', None)
        bounded = (exp.select('*').from_(original)
                   .where(exp.Between(this=exp.column(spec.clock), low=exp.Literal.string(lo), high=exp.Literal.string(hi))))
        table.replace(bounded.subquery(alias=table.alias_or_name))
    return tree.sql(dialect='sqlite')
