"""Reviewed, synthetic event examples for the offline transfer curriculum.

The two independently labeled registers have different event orders,
denominators and outcomes. Member indices are zero based. No held-out
questions, source identities or answers are needed for this exercise.
"""
from clinical_core.agere.tiered import care_path


def teach():
    first = [
        ['scheduled', 'completed'], ['ordered', 'completed'],
        ['scheduled', 'cancelled'], ['ordered', 'declined'], ['scheduled', 'missed'],
    ]
    second = [
        ['ordered', 'cancelled'], ['scheduled', 'cancelled'],
        ['scheduled', 'completed'], ['scheduled', 'completed'],
        ['ordered', 'completed'], ['scheduled', 'declined'],
    ]

    def lessons(a, b):
        return [dict(origin=origin, histories=rows, approved=True, eligible=eligible, matched=matched)
                for origin, rows, (eligible, matched) in [
                    ('synthetic-language-access', first, a), ('synthetic-records-review', second, b)]]

    done = lessons(([0, 2, 4], [0]), ([1, 2, 3, 5], [2, 3]))
    cancelled = lessons(([0, 2, 4], [2]), ([1, 2, 3, 5], [1]))
    fulfilled = lessons(([1, 3], [1]), ([0, 4], [4]))
    return [
        care_path.teach('Was the language assessment booked and did it go ahead?',
                        'language assessment', done),
        care_path.teach('Was the record review set up and was it called off?',
                        'record review', cancelled),
        care_path.teach('Was the records check ordered and did the patient get it done?',
                        'records check', fulfilled),
        care_path.teach('Was the record review ordered and did it happen?',
                        'record review', fulfilled),
        care_path.teach('Was the interpreter visit scheduled and was it completed?',
                        'interpreter visit', done),
    ]
