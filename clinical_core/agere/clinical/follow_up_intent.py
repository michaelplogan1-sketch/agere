"""Bind received-record follow-up requests to their evidence and two clocks."""
import re

from . import patient_ids

DAY = r'20\d{2}-\d{2}-\d{2}'
DATE = re.compile(rf'\b{DAY}\b')
CUTOFF = re.compile(
    rf'\b(?:(?:(?:using|with|from|limit to)\s+(?:only\s+)?(?:(?:the|our)\s+)?)?'
    rf'(?:only\s+)?(?:records?|data|evidence|claims?|information|what we (?:had|knew))\s+)??'
    rf'(?:(?:available|received|known|on file|on hand|in hand|in the feed)\s+)?'
    rf'(?:as of|through|by|on record on|cutoff(?: of| is|:)?|up to and including)\s+({DAY})\b', re.I)
RANGE = rf'({DAY})\s*(?:through|to|and|–|—|\.\.)\s*({DAY})\b'
FILL_WINDOW = re.compile(
    rf'\b(?:(?:using |use |with |for |on )?(?:fill|dispensing|service) dates?|(?:fills?|dispensings?) dated)'
    rf'\s+(?:(?:from|between)\s+)?{RANGE}', re.I)
SERVICE_WINDOW = re.compile(
    rf'\b(?:(?:using |use |for |with |on )?(?:dates? of service|service dates?|services? dated)\s+'
    rf'(?:(?:from|between)\s+)?|(?:for|between|from)\s+){RANGE}', re.I)

DRUG = r'[a-z][a-z0-9-]{1,48}'
MEDICATION = re.compile(
    rf'\b(?:medication follow[- ]up (?:for|on)|taking|takes|taken|using|use of|started on|started|'
    rf'first dose of|refills? of|(?:paid )?fills? for)\s+'
    rf'(?!(?:taking|using|it|them|that|the|a|an|on|any|this|medication|whether)\b)(?P<drug>{DRUG})\b', re.I)
REFERRAL = re.compile(
    r'\b(?:referral\s+to\s+(?P<destination>[a-z][a-z-]+)|(?P<kind>[a-z][a-z-]+)\s+referral(?!\s+to\b))'
    r'\b(?:\s+(?P<reference>ServiceRequest/[\w.-]+))?', re.I)
NON_SPECIALTY = frozenset(('a','an','did','his','her','the','their','this','that','complete','completed'))

PAID = re.compile(r'\b(?:(?:net\s+)?(?:paid (?:pharmacy )?fills?|(?:pharmacy )?fills? (?:were |are |still )?paid)'
                  r'|(?:paid|settled) (?:pharmacy )?dispensings?)\b',re.I)
REVERSALS = re.compile(r'\b(?:(?:once|when|after) (?:any |the )?reversals? (?:are |have been )?'
                       r'(?:applied|accounted for|removed)|(?:net of|after|less|minus|'
                       r'accounting for|including|and) (?:any |the |linked )?reversals?'
                       r'|reversals?)\b',re.I)
USE = re.compile(r'\b(?:started(?: taking| using)?|is taking|taking|takes|taken|using|use|first dose|'
                 r'use or barriers?|(?:access|adherence|refill|medication) barriers?|barriers?)\b', re.I)
# Detect clinical-note evidence independently of pharmacy payment language.
DOCUMENT = re.compile(r'\b(?:(?:clinical |original |follow[- ]up |phone |telephone )?'
                      r'(?:chart (?:note|notes)|notes?|chart)|clinician documentation)\b(?:[’\']s)?', re.I)
DOCUMENT_ACTION = re.compile(
    r'\b(?:what (?:does|did) (?:the )?|what (?:is|was) |does (?:the )?|did (?:the )?)?'
    r'(?:say|says|show|shows|document(?:s|ed|ation)?|recorded|record|written|recording|report(?:s|ed)?'
    r'|tell (?:me|us)|mention(?:s|ed)?|patient[- ]reported)\b', re.I)
ATTENDANCE = re.compile(
    r'\b(?:completed|complete|completion|finished|finish|attended|attendance|went to|'
    r'(?:visit|consult|appointment) (?:actually |ever )?(?:happened|(?:take|took) place|went ahead)|'
    r'(?:had|have) (?:a |the )?(?:completed|finished|kept) (?:visit|consult|appointment)|'
    r'(?:completed|finished|kept) (?:visit|consult|appointment))\b', re.I)
HEADERS = re.compile(r'\b(?:(?:received |payer |medical |billing |insurance )*claim headers?|'
                     r'(?:headers? (?:for|from) (?:received |payer |medical )*claims?))\b', re.I)
COUNT = re.compile(r'\b(?:how many|count(?: up| of)?|tally|number of|total(?: number of)?|'
                   r'reconcile|net)\b', re.I)
CITATIONS = re.compile(
    r'\b(?:cite|link to|include|show|give|name|provide|point to)\s+(?:(?:the|each|both|all)\s+)?'
    r'(?:(?:exact|original|received|source|supporting|underlying|specific|record|FHIR|chart|medication follow[- ]up)\s+)*'
    r'(?:records?|notes?|sources?|citations?|ids?|references?|claim headers?)'
    r'(?:\s+(?:ids?|links?|references?))?\b',re.I)
QUOTATION = re.compile(r'\b(?:quote|verbatim|(?:use|give|keep) (?:the )?exact wording)\b', re.I)

# These spans frame a finding or a scope. Unconsumed material (a metric,
# a negation, another drug, another source or another date) must stay unhandled.
FRAMING = re.compile(
    r'(?:\s|[?.,:;()/\-–—]|\b(?:please|can you|could you|would you|help me|for (?:each of )?'
    r'(?:the )?patients?|what do we know|what (?:does|did|is|was|are)|'
    r'what|only records|what did we have|what was known|what we had|what we knew|what we could see|'
    r'do we know|do we have|do we see|do you see|do you know|'
    r'review|medication follow[- ]up|fill dates?|dispensing dates?|service dates?|'
    r'(?:are|were|is|was) (?:there|on file)|we (?:had|received|have)|on file|on hand|'
    r'in the (?:feed|file|chart)|we (?:can|could) see|as shown|if documented|'
    r'(?:in|by) (?:the )?(?:medical|payer|pharmacy) (?:feed|file)|'
    r'use or barriers|whether|about|with|of|the|in|for|from|and|or|alongside|also|'
    r'(?:in a )?separate(?:ly| line)?|then|if|as|to|on|it|they|them|their|we|was|were|is|are|'
    r'has|had|have|did|does|get|each|patient|patients|compare|count|'
    r'remains?|were left|left|after|once|at this point|actually|'
    r'(?:those|these) (?:fills|claims)|paid|fills?|reversals?|report|'
    r'medication|source|records?|available|received|known)\b)+', re.I)


def _sole(matches):
    values = list(dict.fromkeys(matches))
    return values[0] if len(values) == 1 else None


def _scope(question, window, *, require_window):
    from .evidence_contract import valid_day

    people = list(dict.fromkeys(m.group().upper().replace('_','-')
                                for m in patient_ids.NAMED_FORMAT.finditer(question)))
    if not people:
        return None
    window_matches = list(window.finditer(question))
    period = _sole(match.groups() for match in window_matches)
    if not period and (window_matches or require_window):
        return None
    # Consume service/fill dates before looking for “through” or “by” cutoffs.
    rest = window.sub(' ', question)
    cutoff = _sole(CUTOFF.findall(rest))
    if not cutoff:
        return None
    dates = {cutoff, *(period or ())}
    if set(DATE.findall(question)) != dates or not all(valid_day(day) for day in dates):
        return None
    if period and not period[0] <= period[1] <= cutoff:
        return None
    rest = CUTOFF.sub(' ', patient_ids.NAMED_FORMAT.sub(' ', rest))
    return people, dict(cutoff=cutoff, **(dict(zip(('start','end'),period)) if period else {})), rest


def _covered(text, *evidence):
    for pattern in (*evidence,CITATIONS,QUOTATION):
        text = pattern.sub(' ',text)
    return not text.strip() or FRAMING.fullmatch(text) is not None


def medication(question):
    scope = _scope(question,FILL_WINDOW,require_window=False)
    if not scope:
        return None
    people, bindings, wording = scope
    names = [m.group('drug').casefold() for m in MEDICATION.finditer(wording)]
    # Only resolve a single medication. The executor must never discard a second drug.
    drug = _sole(names)
    if not drug or len(people) > 16:
        return None
    wording = re.sub(rf'\b{re.escape(drug)}\b',' ',wording,flags=re.I)
    if not DOCUMENT.search(CITATIONS.sub(' ',wording)) or not USE.search(wording):
        return None
    if 'start' in bindings:
        if not PAID.search(wording) or not REVERSALS.search(wording):
            return None
        evidence = (CITATIONS, PAID, REVERSALS, DOCUMENT, DOCUMENT_ACTION, USE, COUNT)
    else:
        if re.search(r'\b(?:fills?|claims?|payer|dispens\w+|reversals?)\b',wording,re.I):
            return None
        evidence = (CITATIONS, DOCUMENT, DOCUMENT_ACTION, USE)
    if not _covered(wording,*evidence):
        return None
    return people, {'drug':drug,**bindings}


def referral(question):
    scope = _scope(question,SERVICE_WINDOW,require_window=True)
    if not scope:
        return None
    people, bindings, wording = scope
    matches = [m for m in REFERRAL.finditer(wording)
               if (m.group('kind') or m.group('destination')).casefold() not in NON_SPECIALTY]
    if len(people)!=1 or len(matches)!=1:
        return None
    anchor = matches[0]
    specialty = (anchor.group('kind') or anchor.group('destination')).casefold()
    wording = wording[:anchor.start()]+' '+wording[anchor.end():]
    if not all(pattern.search(wording) for pattern in (ATTENDANCE, HEADERS, COUNT)):
        return None
    if not _covered(wording,CITATIONS, ATTENDANCE, HEADERS, COUNT):
        return None
    return dict(patient=people[0],specialty=specialty,reference=anchor.group('reference') or 'all',**bindings)
