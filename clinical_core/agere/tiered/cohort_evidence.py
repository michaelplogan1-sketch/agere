"""Handoff of complete scoped SQL relations to local operators and original-note readers."""
from collections import Counter
from itertools import product

from ..clinical import ask_context
from . import store


def materialize(db, sql, params, cohort=None):
    """Retain the entire executed relation for the next operator, independently of prompt previews."""
    columns, values = store.run(sql, params, db)
    ask_context.query_result(sql, params, columns, values, cohort)
    return [dict(zip(columns, row)) for row in values]


def reconcile(expected, delivered):
    wanted, actual = Counter(expected), Counter(delivered)
    return {'expected':sum(wanted.values()), 'delivered':sum(actual.values()),
            'missing':list((wanted-actual).elements()), 'unexpected':list((actual-wanted).elements()),
            'complete':wanted == actual and all(count == 1 for count in wanted.values())}


def matrix_coverage(subjects, dimensions, rows, subject_key, dimension_key):
    return reconcile(product(subjects, dimensions),
                     ((r[subject_key], r[dimension_key]) for r in rows))
