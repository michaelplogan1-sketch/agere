"""Corroborate local narrative selections without promoting model-generated facts.

A reader may omit a clause when another clause already chose its source.
An independent check can reuse that *same text* if it contains the requested
attribute. Release still renders source text, not the reader's interpretation.
"""
import re

_GENERIC = frozenset("""
the was did what which how where when who were why have has there they them that this
then did does getting got actually she her his had patient with about for more same
both any and from another first last after before one either there their still are
something someone been would could yet need next take place result know each told
""".split())
# Use compact groups only for lexical alignment. These are not clinical
# equivalences, and never decide the truth or polarity of a statement.
_FAMILIES = (
    'accept accepted agree agreed consent consented',
    'choose chose selected',
    'refused declined decline',
    'complete completed completion done finished',
    'occur occurred happened attendance attended',
    'book booked booking schedule scheduled scheduling appointment',
    'arrive arrived receive received receipt',
    'broken break breaks',
    'change changed fitted replaced adjusted',
    'use usable analyzable',
    'predominant predominated',
    'incorrect wrong incorrectly error',
    'order ordered requested',
    'resolve resolved stopped cessation',
    'continue continued persistent',
    'call called phone telephone',
    'padded padding',
    'leak leakage leaking',
)
_FAMILY={token:line.split()[0] for line in _FAMILIES for token in line.split()}
_NUMBER=r'(?:\d+(?:\.\d+)?|zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)'
_DURATION=re.compile(r'\b'+_NUMBER+r'\s+(?:full\s+)?(?:seconds?|minutes?|hours?|days?|nights?|weeks?|months?|years?)\b')
_EXCLUDED=re.compile(r'\b(?:vs|versus|all|every|list|each|compare|highest|lowest|maximum|minimum|'
                     r'how much (?:higher|lower)|mean|median|dose|dosage|frequency|as of|units?|'
                     r'author|physician|provider|instructions|according to|earliest|latest|most recent|'
                     r'which date|which day|what time|how soon|deadline|cite|quote|prior to|before)\b')
_CONTACT_ASK=re.compile(r'\bhow\b.*\b(?:informed|contacted|notified|communicated|reached|disclosed|relayed|'
                        r'told|hear|learn|news|find out|receive (?:the |my )?results?)\b')
_CHANNEL=re.compile(r'\b(?:phone|telephone|voicemail|portal|in person|letter|email|e-mail|video|text message)\b')
_CONTACT=re.compile(r'\b(?:informed|called|contacted|reached|notified|spoke|discussed|disclosed|'
                    r'communicated|relayed|told|received|delivered|reviewed with|shared with)\b')
_UNCERTAIN=re.compile(r'\b(?:tried|attempt\w*|planned|no|not|never|couldn.t|unable|pending|'
                      r'left a message|voicemail|unsuccessful|unconfirmed|didn.t|requested|will|to call)\b')


def _tokens(text):
    terms=set()
    for t in re.findall('[a-z]+',text.lower()):
        if len(t)<3 or t in _GENERIC:continue
        if t.endswith('s') and len(t)>4 and not t.endswith('ss'):t=t[:-1]
        if t.endswith('ing') and len(t)>6 and t not in _FAMILY:t=t[:-3]
        terms.add(_FAMILY.get(t,t))
    return terms


def _contact(facts,linked,offered):
    """Require an actual contact and channel in one sentence.

    An unrelated appointment reminder, attempted contact or notification before
    the result cannot establish a result communication. A temporal association
    is displayed as separate evidence, without claiming a disclosure.
    """
    reports=[facts[i] for i in linked if facts[i].kind in ('report','lab')]
    if len(reports)!=1:return None
    candidates=[]
    for i,f in enumerate(facts):
        if f.kind!='note' or f.row.day<reports[0].row.day:continue
        for sentence in re.split(r'[.!?;\n]+',f.value.lower()):
            if not (_CHANNEL.search(sentence) and _CONTACT.search(sentence)):continue
            if (_UNCERTAIN.search(sentence) or re.search(r'\b(?:billing|reminder|scheduling|appointment|'
                    r'prescription|insurer|relative|daughter|son|wife|husband|pharmacy|transportation)\b',sentence)):
                continue
            if not re.search(r'\b(?:patient|results?|findings?|report)\b',sentence):continue
            if re.search(r'\b(?:provider|clinician|referrer|other|prior|previous|unrelated)\b',sentence):continue
            candidates.append((i,bool(re.search(r'\b(?:results?|findings?|report)\b',sentence))))
    if len(candidates)!=1 or candidates[0][0] not in offered:return None
    return candidates[0]


def _supports(part,text):
    # Question type checks supplement lexical alignment. Use the original
    # content only, never the timestamp or a number from a record identifier.
    if re.search(r'\b(?:how long|how much)\b',part):
        if 'how long' in part and not _DURATION.search(text):return False
        if 'how much' in part and not re.search(r'\b'+_NUMBER+r'\b',text):return False
    if 'how many' in part:
        entity=re.search(r'how many ([a-z]+)',part)
        if not entity or not re.search(r'\b'+_NUMBER+r'(?: \w+){0,2} '+re.escape(entity[1].rstrip('s'))+r's?\b',text):
            return False
    if 'when' in part and not (
            re.search(r'\b(?:on|at|during|while|for|when|before|after)\b',text)
            or _DURATION.search(text)):return False
    if 'why' in part and not re.search(r'\b(?:because|due to|prompted|caused|traced to|since|reason|from)\b',text):
        return False
    if 'where' in part and not re.search(r'\b(?:at|on|there|in|over|under|near|beside|around)\b',text):return False
    if re.search(r'\b(?:incorrectly|wrong|mistake)\b',part) and not re.search(
            r'\b(?:incorrect\w*|wrong|too|missed|error|failed|rejected)\b',text):return False
    return True


def extend(pending,facts,selected,nominations,steps):
    """Only accept unique reader candidates, never assume a missing event."""
    if len(pending)>5 or not nominations:return []
    added=[]
    context=[]
    for key,part in pending.items():
        p=part.lower()
        if key not in nominations or _EXCLUDED.search(p):continue
        contact_part=bool(_CONTACT_ASK.search(p) and any(
            facts[i].kind in ('report','lab') for k,v in selected.items() if k!=key for i in v))
        if key in selected and not contact_part:continue
        if contact_part:selected.pop(key,None)
        left,right=(set(group) for group in nominations[key])
        offered=left|right
        if not offered or not offered<=set(range(len(facts))):continue
        linked={i for ids in selected.values() for i in ids}
        if contact_part:
            contact=_contact(facts,linked,offered)
            if contact is not None:
                idx,explicit=contact
                selected[key]=[idx]
                if not explicit:
                    context.append(('The note records contact. It does not explicitly say which result was discussed.',[idx]))
                added.append(key)
            continue
        if _CONTACT_ASK.search(p) or len(offered)!=1:continue
        idx,=offered
        f=facts[idx]
        if f.kind not in ('report','note') or len(f.value)>540:continue
        text=f.value.lower()
        if not _supports(p,text):continue
        overlap=_tokens(p)&_tokens(text)
        shared=bool(left and right)
        # A single vote may corroborate a previously established row only.
        # Refuse to import a new row on the sole basis of a model nomination.
        if not shared and (idx not in linked or not overlap):continue
        if not overlap:
            # A pronoun can inherit context, never the requested attribute.
            if not (shared and (idx in linked or any(
                    _tokens(text)&_tokens(facts[j].value) for j in linked))):continue
            if not (re.search(r'\b(?:incorrectly|wrong|why|how long)\b',p)
                    or ('how much' in p and _DURATION.search(text))):continue
        if re.search(r'\b(?:age|date|time|day|year|hours?)\b',p) and not _DURATION.search(text):
            continue
        if re.search(r'\b(?:and|or)\b',p) and len(overlap)<2:continue
        if not linked and len(overlap)<2 and not any(
                _tokens(text)&_tokens(other) for k,other in pending.items() if k!=key):
            continue
        selected[key]=[idx]
        added.append(key)
    if added:
        steps.append(dict(component='clause_support',operation='check_original_passages',
                          status='corroborated',parts=added,paid_calls=0))
    return context
