"""Prove small sets of documented events in homogeneous one-record case logs.

No prompt, case ID or patient value is kept here. A positive assertion needs a
subject and an action in the same clause. Missing documentation is not a
negative outcome. Unsupported scope, time, quantifiers or conflicts defer.
"""
from dataclasses import dataclass
import re

_ACTIONS = {
    'completed': ('completed','finished','attended','performed'),
    'signed': ('signed','signers','signer'),
    'issued': ('issued','received'),
    'declined': ('declined','refused'),
    'approved': ('approved','authorized'),
    'denied': ('denied','rejected'),
    'canceled': ('cancelled','canceled'),
    'returned': ('returned',),
    'submitted': ('submitted',),
    'filed': ('filed',),
    'delivered': ('delivered',),
    'scheduled': ('scheduled','booked'),
    'collected': ('collected',),
    'released': ('released',),
    'accepted': ('accepted',),
    'sent': ('sent',),
}
# Multiple lifecycle stages can be true of one object. Treat a different
# stage as neutral only for these pairs, never as proof of the requested one.
_COMPATIBLE = {frozenset((earlier,later)) for earlier, later in (
    ('issued','returned'),('filed','approved'),('filed','denied'),
    ('submitted','approved'),('submitted','denied'))}
_ACTION = {w:k for k,v in _ACTIONS.items() for w in v}
_AUX = set('a an the which who did were was are have has actually also had cases participants people members clients subjects recipients'.split())
_STOP = re.compile(r'\b(?:before|after|within|since|when|during|between|earlier|later|prior|last|first|next|'
                   r'never|except|exclude|excluding|without|not|no|every|or|each|other|only|all|at least|more than)\b|[0-9$%]')
_WITHDRAWAL = re.compile(r'\bwas withdrawn before (?:a |the )?decision(?=[.!?;]|$)')
_UNCERTAIN = re.compile(r'\b(?:if|would|might|could|may|possible|possibly|uncertain|unclear|unverified|reportedly|'
                        r'expected|anticipated|assuming|presumed|disputed|erroneous|error|mistake|corrected|retracted|'
                        r'voided|reversed|rescinded|superseded|withdrawn|amended|conflicting|believed|reported in error|reopened|retracted|instead of|rather than)\b')
_NEG = re.compile(r"\b(?:not|no|never|neither|nor|without|unsuccessful|unable|before|declined to|yet to|"
                  r"plan(?:ned)? to|scheduled to|asked to|intended to|to be|pending|awaiting|lack(?:s|ed)?|"
                  r"didn't|hasn't|wasn't|isn't|hadn't|weren't|won't)\b")
_SPLIT = re.compile(r'[.!?;\n]+|,?\s+\b(?:but|however|although|while|whereas|instead|then)\b\s*')
_TOTAL = re.compile(r'^(?:how many|what number of)\s+(?:were there|(?:actually )?(?:\w+ )?(?:it|them)|in total)$')


def _root(term):
    if term.endswith('ies') and len(term)>4:
        return term[:-3]+'y'
    if term.endswith('s') and len(term)>3 and not term.endswith(('ss','us','is')):
        return term[:-1]
    return term


def _terms(text):
    return [_root(t) for t in re.findall('[a-z]+',text.lower())]


@dataclass(frozen=True)
class Condition:
    action: str
    subject: tuple

    @classmethod
    def parse(cls,text):
        text=text.lower().strip(' ,.?')
        if _STOP.search(text) or ' and ' in text or re.search(r'[^a-z -]',text):
            return None
        if re.fullmatch(r'(?:which |who )?(?:still )?(?:lack|lacked|lack[s]) (?:confirmed|verified|documented) payment',text):
            return cls('unconfirmed',('payment',))
        words=[w for w in re.findall('[a-z]+',text) if w not in _AUX]
        verbs=[i for i,w in enumerate(words) if w in _ACTION]
        if len(verbs)!=1 or verbs[0] not in (0,len(words)-1):
            return None
        action=_ACTION[words.pop(verbs[0])]
        if not 1<=len(words)<=5:
            return None
        return cls(action,tuple(_root(t) for t in words))

    def check(self,record):
        """Return match, no documented match, or None for a contested classification."""
        # A pre-decision withdrawal does not erase the original filing.
        # An explicit conflicting adjudication or a retraction still defers.
        predecision=(self.action in ('filed','submitted','denied','approved')
                     and not re.search(r'\b(?:approved|denied|authorized|rejected)\b',record))
        if _UNCERTAIN.search(_WITHDRAWAL.sub('',record) if predecision else record):
            return None
        if self.action=='unconfirmed':
            pos=bool(re.search(r'\b(?:unpaid|unsettled|(?:payment|fare|invoice) (?:is |remains )?(?:still )?(?:pending|under review|unconfirmed|outstanding))\b',record))
            neg=bool(re.search(r'\b(?:settled|paid|payment (?:was |is )?confirmed)\b',record))
            return pos if pos!=neg else None
        result=set()
        mentioned=False
        independent_stage=False
        # Split separate events; keep "signed the form and the amendment"
        # when one action governs two explicit objects.
        for phrase in _SPLIT.split(record):
            if not phrase.strip():
                continue
            clauses=re.split(r'\band\b',phrase)
            if len(clauses)>1 and not any(set(_terms(p))&set(_ACTION) or _NEG.search(p)
                    or re.search(r'\b(?:unsigned|pending|unconfirmed|incomplete|remains?)\b',p)
                    for p in clauses[1:]):
                clauses=[phrase]
            for clause in clauses:
                words=_terms(clause)
                n=len(self.subject)
                if not any(tuple(words[i:i+n])==self.subject for i in range(len(words)-n+1)):
                    continue
                mentioned=True
                verbs=[_ACTION[t] for t in words if t in _ACTION]
                if predecision and _WITHDRAWAL.search(clause) and not verbs:
                    independent_stage=True
                    continue
                if self.action not in verbs:
                    if len(verbs)==1 and frozenset((self.action,verbs[0])) in _COMPATIBLE and not _NEG.search(clause):
                        independent_stage=True
                        continue
                    if verbs or re.search(r'\b(?:unsigned|incomplete|pending|outstanding|offered|requested|no.show)\b',clause):
                        result.add(False)
                    continue
                if len(verbs)!=1 or re.search(r'\b(?:unless|either|or|not only|no longer|whether)\b',clause):
                    return None
                if re.search(r'\b(?:planned|requested|proposed|tomorrow|will|intends?)\b',clause):
                    return None
                if _NEG.search(clause):
                    result.add(False)
                    continue
                # Only declarative verb/object or object/verb statements.
                # Avoid treating "signed consent requested" as a signature.
                vi=next(i for i,w in enumerate(words) if w in _ACTION)
                start=next(i for i in range(len(words)-n+1) if tuple(words[i:i+n])==self.subject)
                gap=words[start+n:vi] if start<vi else words[vi+1:start]
                if start<vi:
                    if any(t not in {'was','were','is','has','been','had','successfully','already','now','also','fully'} for t in gap):
                        return None
                elif gap and ('and' not in gap and any(t not in {'the','a','an','their','her','his','both'} for t in gap)):
                    return None
                result.add(True)
        if (mentioned and not result and not independent_stage) or len(result)>1:
            return None
        return True in result


def _plan(question,parts,nested):
    q=' '.join(question.lower().strip(' ?.').split())
    if len(parts)>2 or _STOP.search(q):
        return None
    if len(parts)==2 and re.fullmatch(r'which (?:cases|participants|people|ones) (?:were|are) they',parts[1].lower()) and parts[0].lower().startswith('how many '):
        return 'count',[parts[0].lower()[9:]]
    if nested and len(parts)==2:
        return 'subset',parts
    # Bind the omitted subject in a two-stage ratio to the denominator
    # only when both actions are explicit and apply to the same object.
    shared=re.fullmatch(r'(?:out of|of|among) (?:the )?([a-z ]+?) (?:that )?(?:were |have been )?([a-z]+),? how many (?:were |have been )?([a-z]+)',q)
    if shared and shared[2] in _ACTION and shared[3] in _ACTION:
        if frozenset((_ACTION[shared[2]],_ACTION[shared[3]])) not in _COMPATIBLE:
            return None
        return 'ratio',(shared[1]+' '+shared[2],shared[1]+' '+shared[3])
    ratio=re.fullmatch(r'among (.+?),\s*how many (?:resulted in |had |also )?(.+?) out of how many(?: (\w+))?',q)
    if ratio:
        if ratio[3] and ratio[3] not in ratio[1].split():
            return None
        return 'ratio',ratio.group(1,2)
    ratio=re.fullmatch(r'what (?:fraction|proportion) of (.+?) (?:also |went on to )(.+)',q)
    if ratio:
        return 'ratio',ratio.group(1,2)
    if len(parts)==2 and not _TOTAL.fullmatch(parts[1].lower()):
        return None
    core=re.sub(r'^(?:how many|list|count|show) ','',parts[0].lower())
    if ' versus ' in core:
        first,second=core.split(' versus ',1)
        verbs=[t for t in first.split() if t in _ACTION]
        if len(verbs)==1 and not any(t in _ACTION for t in second.split()):
            return 'breakdown',(first,verbs[0]+' '+second)
        return None
    return 'count',[core]


def verify(question,parts,facts,nested,steps):
    """Assess every row against every applicable predicate before counting."""
    if not 2<=len(facts)<=32 or len({f.reference for f in facts})!=len(facts):
        return None
    if (len({f.row.body['patient_id'] for f in facts})!=len(facts) or
            len({f.label for f in facts})!=1 or any(f.kind!='note' for f in facts)):
        return None
    plan=_plan(question,parts,nested)
    if not plan:
        return None
    kind,phrases=plan
    conditions=[Condition.parse(s) for s in phrases]
    if not all(conditions) or any(c.action=='unconfirmed' for c in conditions[:1]):
        return None
    if kind=='count' and len(parts)==2:
        if any(k in _ACTION and _ACTION[k]!=conditions[0].action for k in parts[1].lower().split()):
            return None
    groups=[]
    for c in conditions:
        eligible=groups[0] if groups and kind in ('ratio','subset') else range(len(facts))
        matches=[]
        for i in eligible:
            resolved=c.check(facts[i].value.lower())
            if resolved is None:
                return None
            if resolved:matches.append(i)
        if not matches:
            # An empty set needs a distinct absence-of-evidence proof.
            return None
        groups.append(matches)
    parent=groups[0]
    cited=sorted({i for g in groups for i in g})
    if kind=='subset':
        subset=groups[1]
        result=({'1':parent,'2':subset},[(f'Documented first condition — {len(parent)}',parent),
                     (f'Of those, second condition — {len(subset)}',subset)])
    elif kind=='ratio':
        subset=groups[1]
        result=({'1':parent},[(f'Documented matches — {len(subset)} of {len(parent)}',parent)])
    elif kind=='breakdown':
        if set(parent)&set(groups[1]):return None
        result=({'1':cited},[(' '.join(c.subject)+' — '+str(len(ids)),ids) for c,ids in zip(conditions,groups)])
    else:
        result=({str(i+1):parent for i in range(len(parts))},[(f'Documented matches — {len(parent)}',parent)])
    steps.append(dict(component='case_sets',operation=kind,status='verified',paid_calls=0,
                      examined=len(facts),set_sizes=list(map(len,groups)),cited=len(cited)))
    return result
