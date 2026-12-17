"""Rebind a reviewed two-event question to dated, signed narrative evidence.

A lesson identifies operations from reference memberships. Source nouns,
people, dates, and answers never enter the program store. The same events
can support an individual timeline or a distinct-person denominator.
"""
from collections import defaultdict
from contextlib import closing
from itertools import product
from pathlib import Path
import re
import sqlite3

from ..clinical import transfer

START = ('ordered', 'scheduled')
END = ('completed', 'cancelled', 'missed', 'declined')
EVENTS = START + END
# Keep morphologic normalization separate from learned intent.
_INFLECTIONS = {'went ahead with it': 'go ahead', 'got it done': 'get it done',
                'had it called off': 'called off', 'had it completed': 'completed',
                'had it cancelled': 'cancelled'}
_NOUN = dict(completed='completion', cancelled='cancellation', missed='a missed visit', declined='a refusal')
_SLOT = r'[a-z-]+(?: [a-z-]+){0,5}'


def first_person(question):
    """An in-turn subject can own 'they' only inside a bounded event pair."""
    q = ' '.join(question.casefold().split()).removesuffix('?')
    if re.search(r'\b(?:earlier|previous|saved|prior|cohort|those|them|group|list)\b', q):
        return False
    return bool(re.fullmatch(
        r'(?:was my [a-z -]{1,95},? and (?:did (?:i|it)|was it) [a-z -]{1,40}'
        r'|did my [a-z -]{1,75} (?:ever )?(?:happen|go ahead) after (?:they|the team) '
        r'(?:ordered|booked|scheduled) it)', q))


def _parse(question, topic, population):
    q = ' '.join(question.casefold().split()).removesuffix('?')
    name = re.escape(topic)
    if not population and first_person(q):
        inverse = re.fullmatch(
            rf'did my {name} ((?:ever )?(?:happen|go ahead)) after (?:they|the team) '
            r'(ordered|booked|scheduled) it', q)
        if inverse:
            return inverse[2]+' and '+inverse[1].removeprefix('ever ')
    patterns = ([
        rf'(?:of|among) (?:the )?(?:patients|members|people) ({_SLOT}) for (?:an? |the )?{name},? how many ({_SLOT})',
        rf'(?:of|among) (?:the )?(?:patients|members|people) who had (?:an? |the )?{name} ({_SLOT}),? how many ({_SLOT})',
    ] if population else [
        rf'was (?:my|the|this) {name} ({_SLOT}),? and (?:did (?:i|it|the patient)|was it) ({_SLOT})',
    ])
    for pattern in patterns:
        m = re.fullmatch(pattern, q)
        if m:
            a, b = m.groups()
            if re.search(r'\b(?:not|never|no|except|and|or|without|before|after|since|only)\b', a+' '+b):
                return None
            return a+' and '+_INFLECTIONS.get(b, b)


def _membership(histories, ops):
    first, last = ops
    eligible = {i for i, seq in enumerate(histories) if first in seq}
    matched = {i for i in eligible if last in histories[i][histories[i].index(first)+1:]}
    return eligible, matched


def teach(question, topic, examples, *, population=False):
    """Offline only. Require unique, independently labeled membership solutions."""
    text = _parse(question, topic.casefold(), population)
    if (not text or transfer.evaluation.active() or not transfer._path() or len(examples) < 2
            or any(x.get('approved') is not True or not x.get('origin') for x in examples)
            or len({x['origin'] for x in examples}) < 2
            or len({transfer.fingerprint(x['histories']) for x in examples}) < 2):
        raise ValueError('Two distinct reviewed demonstrations are required.')
    candidates = set(product(START, END))
    for demo in examples:
        rows = demo['histories']
        if not rows or any(not seq or any(v not in EVENTS for v in seq)
                           or any(seq.count(v) > 1 for v in START) for seq in rows):
            raise ValueError('Expected unambiguous event histories.')
        expected = set(demo['eligible']), set(demo['matched'])
        if not expected[1] or not expected[1] < expected[0]:
            raise ValueError('Include both a matching and nonmatching eligible member.')
        candidates = {ops for ops in candidates if _membership(rows, ops) == expected}
    if len(candidates) != 1:
        raise ValueError('No unique program agrees with the reference memberships.')
    ops = candidates.pop()
    lesson = transfer.Binding('care_path', text, ops, 'reviewed')
    for demo in examples:
        transfer.remember(lesson, demo['origin'])
    return ops


# Accept simple affirmative documentation. Never infer completion from plans.
_EVENT = r'ordered|scheduled|booked|completed|cancell?ed|missed|declined'
_NAME = r'[a-z][a-z -]{1,75}?'
_PATTERNS = (
    re.compile(rf'(?:the|an?) (?P<name>{_NAME}) was (?P<event>{_EVENT})'),
    re.compile(rf'(?:the patient|i|we) (?P<event>{_EVENT}) (?:the|an?) (?P<name>{_NAME})'
               r'(?: following the (?:visit|appointment|consult))?'),
    re.compile(rf'(?:the patient )?(?P<event>attended|did not attend|cancell?ed|missed|completed|declined) '
               rf'(?:the|an?) (?P<name>{_NAME})(?: by (?:phone|telephone))?'),
    re.compile(rf'(?P<name>{_NAME}) (?P<event>done|completed|cancell?ed) today'),
)


def _events(facts, question, population):
    if any(f.kind != 'note' for f in facts) or len({f.reference for f in facts}) != len(facts):
        return
    parsed = defaultdict(list)
    sentences = []
    for i, f in enumerate(facts):
        for s in re.split(r'\.\s+|\.$', f.value.casefold()):
            s = ' '.join(s.split())
            if not s:
                continue
            sentences.append(s)
            for pattern in _PATTERNS:
                m = pattern.fullmatch(s)
                if m:
                    name, event = m['name'], m['event']
                    if _parse(question, name, population):
                        event = {'booked': 'scheduled', 'canceled': 'cancelled', 'done': 'completed',
                                 'attended': 'completed', 'did not attend': 'missed'}.get(event, event)
                        # Attending a visit is evidence of attendance, never evidence
                        # that a procedure or intervention occurred at that visit.
                        if m['event'] == 'attended' and not name.endswith(('visit', 'appointment', 'session', 'class')):
                            return
                        parsed[name].append((i, event, s))
                    break
    if len(parsed) != 1:
        return
    name, rows = next(iter(parsed.items()))
    # Any unmatched mention can qualify an apparent event. Defer to the
    # broader reader on corrections, uncertainty, references or same-day ties.
    mentions = re.compile(r'\b'+re.escape(name)+r'\b')
    if ([s for s in sentences if mentions.search(s)] != [r[2] for r in rows]
            or any(re.search(r'\b(?:if|unless|hypothetical|example|entered in error|correction|retract\w*|disregard|'
                             r'not (?:actually )?(?:completed|done|scheduled|ordered|cancelled)|'
                             r'(?:it|this) was (?:not |never )?('+_EVENT+r'))\b', s) for s in sentences)):
        return
    histories = defaultdict(list)
    for i, event, _ in rows:
        row = facts[i].row
        histories[row.body['patient_id']].append((row.day, event, i))
    for seq in histories.values():
        seq.sort()
        if (len({t for t, _, _ in seq}) != len(seq)
                or any(sum(e == v for _, e, _ in seq) > 1 for v in START)):
            return
    return name, dict(sorted(histories.items()))


def _bind(question, topic, population):
    text = _parse(question, topic, population)
    if not text:
        return
    binding = transfer.bind('care_path', text)
    if not binding:
        binding = transfer.Binding('care_path', text, tuple(text.split(' and ')), 'native')
    if binding.operators in product(START, END):
        return binding


def _summary(topic, ops, eligible, matches, history=None):
    if history is not None:
        timeline = ', then '.join(f'{event} on {day}' for day, event, _ in history)
        missing = '' if matches else f' No subsequent {_NOUN[ops[1]]} is documented.'
        return f'{topic.capitalize()} was {timeline}.' + missing
    condition = f'scheduled for the {topic}' if ops[0] == 'scheduled' else f'with an order for the {topic}'
    return (f'{len(matches)} of {len(eligible)} patients {condition} '
            f'had subsequent documentation of {_NOUN[ops[1]]}.')


def choose(question, facts, people):
    population = len(people) > 1
    found = _events(facts, question, population)
    if not found:
        return
    topic, histories = found
    if set(histories) != set(people):
        return
    binding = _bind(question, topic, population)
    if not binding:
        return
    rows = list(histories.values())
    eligible, matches = _membership([[e for _, e, _ in row] for row in rows], binding.operators)
    if not eligible or any(rows[n][0][1] != binding.operators[0]
                           and not (binding.operators[0] == 'scheduled'
                                    and [e for _, e, _ in rows[n][:2]] == ['ordered', 'scheduled'])
                           for n in eligible):
        # Multiple episodes without an explicit link are not one timeline.
        return
    ids = [i for n in sorted(eligible) for _, _, i in rows[n]]
    line = _summary(topic, binding.operators, eligible, matches, None if population else rows[0])
    proof = dict(scope=transfer.fingerprint(sorted(people)), eligible=sorted(eligible),
                 matched=sorted(matches), ops=list(binding.operators), topic=topic,
                 ids=[facts[i].row.id for i in ids], sentence=line,
                 question=transfer.fingerprint(question))
    return binding, ids, line, proof


def verify(proof, result, database, question):
    """Re-read the entire source scope, including excluded members.

    Use a temporal join independent of the production membership reduction.
    Check every cited record, the displayed claim and all intermediate events.
    """
    if isinstance(proof,dict) and proof.get('version')=='population/1':
        from . import population_followup
        return population_followup.verify(proof,result,database,question)
    from . import evidence_first as ef, fhir_ed_episode
    if not database or not Path(database).is_file():
        return False
    try:
        if proof['question'] != transfer.fingerprint(question):
            return False
        population = bool(re.match(r'^(?:of|among)\b', question.strip(), re.I))
        with closing(sqlite3.connect(Path(database).resolve().as_uri()+'?mode=ro', uri=True)) as db:
            cutoff = db.execute("SELECT value FROM meta WHERE key='as_of'").fetchone()[0][:10]
            if population:
                people = [r[0] for r in db.execute('SELECT patient_id FROM patient ORDER BY patient_id LIMIT 33')]
            else:
                people = [db.execute('SELECT patient_id FROM record WHERE record_id=?',
                                     (proof['ids'][0],)).fetchone()[0]]
            if not 1 <= len(people) <= ef.MAX_PEOPLE or transfer.fingerprint(people) != proof['scope']:
                return False
            facts = []
            for person in people:
                for raw in db.execute(ef.PROJECTION, dict(patient=person)):
                    row = fhir_ed_episode.Record.read(raw)
                    fact = ef._fact(row, cutoff)
                    if not fact or row.body['patient_id'] != person or len(facts) >= ef.MAX_ROWS:
                        return False
                    facts.append(fact)
        topic, histories = _events(facts, question, population)
        binding = _bind(question, topic, population)
        if (not binding or proof['topic'] != topic or proof['ops'] != list(binding.operators)
                or sorted(histories) != people):
            return False
        start, end = binding.operators
        denominator, numerator, selected = [], [], []
        for n, person in enumerate(people):
            events = histories[person]
            starts = [day for day, kind, _ in events if kind == start]
            if not starts:
                continue
            denominator.append(n)
            if any(kind == end and day > starts[0] for day, kind, _ in events):
                numerator.append(n)
            selected.extend(facts[i] for _, _, i in events)
        if not denominator or numerator != proof['matched'] or denominator != proof['eligible']:
            return False
        sentence = _summary(topic, binding.operators, denominator, numerator,
                            None if population else histories[people[0]])
        expected = [dict(number=n, record_id=f.row.id, source_id=f.reference, title=f.label,
                         date=f.row.day, field=f.field, excerpt=f.value)
                    for n, f in enumerate(selected, 1)]
        citations = result['record_citations']
        claim = dict(finding=sentence, citations=list(range(1, len(expected)+1)))
        first = sentence + ''.join(f' [{n}]' for n in claim['citations'])
        return (proof['ids'] == [x['record_id'] for x in expected] == result['answer']['sources']
                and proof['sentence'] == sentence and citations['sources'] == expected
                and citations['findings'][0] == claim
                and result['answer']['headline'].splitlines()[0] == first)
    except (KeyError, TypeError, ValueError, IndexError, AttributeError, OSError, sqlite3.Error):
        return False
