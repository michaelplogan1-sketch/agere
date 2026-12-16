"""Bind note requests to their evidence before selection, then verify at release.

The selector is a proposal mechanism. A record-level score cannot establish a
relationship between a problem, action and patient, even with unanimous votes.
An obligation has no patient identity, answer, source ID or model output.
"""
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
import re
import sqlite3

from . import fhir_ed_episode as ed, fhir_visit_evidence as visit, note_sentences


@dataclass(frozen=True)
class Requirement:
    role: str = ''
    relation: str = ''
    subject: str = ''
    qualifier: str = ''

    @property
    def active(self):
        return bool(self.role or self.relation)

    def describe(self):
        return asdict(self)


def describe(specs):
    return [s.describe() for s in specs]


def words(text):
    return set(re.findall(r"[a-z0-9]+",text.casefold())) - {
        'the','an','a','my','your','his','her','our','their','its','patient','for','of',
        'and','with','this','that','at','on','in','to','from','by','as','during','per',
        'note','plan','visit','problem','condition','chronic','acute','follow','up'}


def has(text,pattern):
    return re.search(pattern,text,re.I) is not None


def asks_dimension(q):
    return has(q,r'\bhow (?:long|wide|large|deep)\b') and has(q,
                r'\b(?:wound|laceration|incision|lesion|mass|tear|cut|defect|stone|nodule|scar)\b') and not has(
                q,r'\b(?:until|since|for|take|wear|last|healing|leave|return|wait|ago)\b')


def compile_parts(parts,hint):
    """Use only the original clauses and explicit source directives."""
    from .encounter_parts import NOTE_ROLES
    roles={k for k,v in NOTE_ROLES.items() if has(hint,v)}
    specs=[]
    for part in parts:
        q=part.casefold()
        explicit=[k for k,v in NOTE_ROLES.items() if has(q,v)]
        role=explicit[0] if len(explicit)==1 else ''
        relation=subject=qualifier=''
        if not role and 'provider note' in roles and has(q,r'\b(?:diagnos\w*|impression|assessment)\b'):
            role='provider note'
        if not role and 'discharge instructions' in roles and has(q,
                r'\b(?:supposed to|told to|instructed|sent home|when (?:should|do)|asked to|need to|at home|follow.up|return|home care)\b'):
            role='discharge instructions'
        if not role and 'procedure note' in roles and has(q,r'\b(?:procedure|technique|removed|repaired|incision|drained)\b'):
            role='procedure note'
        if role=='provider note' and has(q,r'\b(?:diagnos\w*|impression)\b'):
            relation='diagnosis'
            named=re.search(r'\b(?:diagnosis|impression) (?:for|of|regarding) (?:the |my )?([a-z -]+)$',q)
            if named and not has(named[1],r'\b(?:visit|patient|encounter|discharge|provider|note|ED)\b'):
                subject=named[1]
        if role=='discharge instructions' and has(q,r'\b(?:how long|how many (?:days|weeks)|duration)\b'):
            relation='duration'
            obj=re.search(r'\b(?:wear|keep|leave|use|apply)\s+(?:the |a |my )?([a-z -]+?)(?:,| in place| on\b| at\b|$)',q)
            if obj:subject=obj[1]
            if has(q,r'\b(?:night|overnight|bedtime)\b'):qualifier='night'
        # A patient's historical use is a different event from prescribing, dispensing or a MAR.
        from .reviewed_transfer import normalize
        use_q=normalize('reported_use',q)
        use=re.search(r'\b(?:us(?:e|ed|ing)|tak(?:e|ing)|took|appl(?:y|ied|ying)|inject(?:ing|ed)?)\s+(?:the |my |her |his |their )?([a-z][a-z0-9-]+)',use_q)
        if use and has(use_q,r'\b(?:how often|how frequently|how many times|frequency)\b') and not has(
                q,r'\b(?:should|can|may|supposed|prescri\w*|directions?|advis\w*|told|instructions?|ordered)\b'):
            relation,subject='reported_use',use[1]
            prior=has(use_q,PRIOR)
            current=has(use_q,CURRENT)
            if prior or current:
                qualifier='both' if prior and current else 'prior' if prior else 'current'
            if has(q,r'\b(?:before|since|after|until|during|compared|instead)\b|\d{4}'):
                qualifier='unbound_period'
        site=re.search(r'\bwhich (?:specific |exact )?([a-z]+)\b', re.sub(r'\bwhich (?:part|portion|edge|side|section) of ','',q))
        if site and site[1] not in ('instrument','tool','medication','method','technique','device','needle','procedure','dose','type','material','part','side','portion') and (has(q,r'\b(?:which|what) (?:part|portion|edge|side|section) of which\b') or
                     (role=='procedure note' and has(q,r'\b(?:removed|repaired|operated|excised|injected|amputated)\b'))):
            relation,subject='site',site[1]
            if has(q,r'\b(?:part|portion|edge|section)\b'):qualifier='portion'
        if asks_dimension(q) and (role or has(hint,r'\bnotes?\b')):
            relation='dimension'
            subject=re.search(r'\b(?:wound|laceration|incision|lesion|mass|tear|cut|defect|stone|nodule|scar)\b',q)[0]
        # Bind recommendations to the actual problem named in the request.
        target=re.search(r'\b(?:for|to manage|to address|to help with|regarding)\s+(.+)$',q)
        if target and not has(q,r'^(?:when|how soon)\b') and not has(q,r'\b(?:before|after) (?:changing|starting|stopping|considering)\b') and has(q,r'\b(?:activities|activity|exercises?|interventions?|management|treatments?|therap(?:y|ies)|recommendations?|measures|strategies)\b') and words(target[1]):
            relation,subject='problem_action',target[1]
        if has(q,r'\b(?:known diagnoses|problem list|listed diagnoses)\b') and has(q,r'\bstage\b'):
            relation='listed_stage'
            match=re.search(r'\b([a-z0-9-]+) stage\b',q)
            if match and match[1] not in ('what','which','the'):subject=match[1]
        # Bind a return instruction to a time and, when named, its recipient.
        # A preceding visit, return precaution or medication duration cannot prove it.
        if not relation and has(q,r'^(?:when|how soon|in how many (?:days|weeks))\b') and (
                role=='discharge instructions' or has(hint,r'\b(?:visit|office|clinic|follow.up) note\b')):
            named=re.search(r'\b(?:see|follow up with|return to) (?:the |my |our |a |an |your )?([\w -]+?)(?: for | about | if | again| after |$)',q)
            if named and words(named[1]):
                relation,subject='return_interval',named[1]
            elif has(q,r'\b(?:come back|want\w* (?:us|them|me|her|him) back|asked to return|return visit)\b'):
                relation='return_interval'
        if relation=='return_interval' and has(q,r'\b(?:if|unless|persistent|persists?|worsen\w*|conditional)\b'):
            qualifier='conditional'
        specs.append(Requirement(role,relation,subject,qualifier))
    return specs


def document_role(row):
    from .encounter_parts import NOTE_ROLES,note_role
    label=note_role(row)
    if label in NOTE_ROLES or label=='nursing discharge':return label
    for role,pattern in NOTE_ROLES.items():
        if has(label,pattern):return role
    return label


def sections(text):
    """Track headings at the line level. Never detach a numbered problem from its body."""
    current=''
    # An inline heading scopes the following clause, never previous sentences.
    for raw in re.split(r'\n|(?<=[.!?])\s+(?=(?:orders?|instructions?|medications?|plan|HPI|history|assessment|family history):)',text,flags=re.I):
        line=raw.strip()
        if not line:continue
        numbered=re.match(r'^(?:\d+[.)]|#\s*\d*[.:]?)\s+([A-Za-z].*)$',line)
        if numbered:
            current=numbered[1].split(':',1)[0]
            yield current,line
            continue
        if re.match(r'^(?:assessment(?: and plan)?|a/p|history|hpi|exam|allergies|medications?|meds|follow[- ]?up|f/u|return precautions|orders|disposition|instructions)\b(?:\s*:|$)',line,re.I):
            current=line.split(':',1)[0]
        elif ':' in line and len(line.split(':',1)[0])<100:
            key=line.split(':',1)[0]
            if not has(key,r'^(?:plan|treatment|management|recommendations?|monitoring|evaluation|counseling|therapy|activity)$'):
                current=key
        yield current,line


def destination_words(text):
    # Use the discharge reader's reviewed provider vocabulary. Preserve modifiers
    # such as pediatric and adult that narrow the requested service.
    from ..clinical import discharge_followup as follow
    text=re.sub(r'\b(?:ear,? nose (?:and|&) throat|otolaryngolog(?:y|ist))\b','ent',text,flags=re.I)
    return words(follow.ROLE.sub(lambda m:follow.ROLE_NAMES[m.lastgroup],text))


def return_interval(spec,span):
    if has(span,r'\b(?:was|ago|last|previous|not needed|as needed|cancel\w*|do not|no longer)\b'):return False
    conditional=has(span,r'\b(?:if|unless|should symptoms)\b')
    if conditional!=(spec.qualifier=='conditional'):return False
    target=destination_words(spec.subject)
    # A date next to a different service must never fill the requested service.
    for clause in re.split(r';|\band\s+(?=(?:see|follow|return)\b)',span,flags=re.I):
        if not target<=destination_words(clause):continue
        action=re.search(r'\b(?:see|follow.up|recheck|return|come back|f/u)\b',clause,re.I)
        if not action:continue
        interval=re.search(r'\b(?:in|within|after)\s+.{0,25}?\b(?:days?|weeks?|months?|years?|hours?|wk|wks)\b|\b(?:tomorrow|next (?:week|month|year))\b',clause,re.I)
        if not interval:continue
        if interval.start()<action.start() and not conditional:continue
        if target and not target<=destination_words(clause[action.start():]):continue
        return True
    return False


PRIOR=r'\b(?:previously|formerly|in the past|used to|prior to|at baseline|historically)\b'
CURRENT=r'\b(?:currently|at present|now|today|these days|as of today)\b'
NEGATIVE=r"\b(?:no longer|not (?:using|taking|on)|isn.t|is not|doesn.t|does not|denies|never|stopped|discontinued|quit|hasn.t|has not)\b"


def use_period(clause):
    prior,current=has(clause,PRIOR),has(clause,CURRENT)
    return 'ambiguous' if prior and current else 'prior' if prior else 'current' if current else ''


def use_conflict(spec,text):
    # A denial or stop in the same time frame invalidates positive evidence.
    # Do not drop a conflicting sentence just because it contains no frequency.
    for heading,line in sections(text):
        if has(heading,r'\b(?:family history|orders?|instructions?|plan)\b'):
            continue
        for clause in note_sentences.split(line,uppercase_start=True):
            if not words(spec.subject)<=words(clause):
                continue
            period=use_period(clause)
            if spec.qualifier and period in ('current','prior') and spec.qualifier!=period:
                continue
            if has(clause,NEGATIVE):
                return True
    return False


def matches(spec,text):
    """Yield only complete, original source spans for the requested relationship."""
    from ..clinical import system_one_source as terminology
    label=terminology.ABBR.get(spec.subject,spec.subject)
    if spec.relation=='listed_stage' and label=='ckd':label='chronic kidney disease'
    need=words(label)
    for heading,line in sections(text):
        if spec.relation=='problem_action':
            if not need or not need<=words(heading):continue
            if has(heading,r'\b(?:ruled out|resolved|remote|family history|denies|possible)\b'):continue
            value=line.split(':',1)[-1] if ':' in line else line
            if value==line and line.endswith(heading):continue
            if len(line)>700:continue
            if not has(value,r'\b(?:continue|start|add|trial|talked through|recommend\w*|advise\w*|plan\w*|increase|decrease|reduce|avoid|encourag\w*|exercis\w*|walk\w*|refer\w*|physical therapy|treat\w*)\b'):continue
            if has(value,r'\b(?:not recommended|discussed only|deferred|declined)\b'):continue
            # Include the whole instruction, preserving coordinated actions.
            yield line
            continue
        for span in note_sentences.split(line,uppercase_start=True):
            if not 3<=len(span)<=700:continue
            if spec.relation!='return_interval' and need and not (need<=words(span) or words(spec.subject)<=words(span)):continue
            relation=spec.relation
            if relation=='reported_use':
                if has(heading,r'\b(?:medications?|meds|instructions?|prescriptions?|plan|orders?|family history)\b'):continue
                for clause in re.split(r';|,\s*(?=but\b)|\band\s+(?=(?:takes?|uses?|injects?)\b)',span,flags=re.I):
                    if not need or not need<=words(clause):continue
                    if spec.qualifier and use_period(clause)!=spec.qualifier:continue
                    if has(clause,r'\b(?:mother|father|sister|brother|parent|spouse|wife|husband|daughter|son|caregiver)\s+(?:currently |now )?(?:uses|takes|used|took|is taking)\b'):continue
                    if has(clause,r'\b(?:and|but|while|whereas|instead of|rather than)\b'):continue
                    if has(clause,r'\b(?:prescribed|directions|instructed|should|ordered|recommend\w*|medications?|meds|plan|sig|may|will|refill|denies|not|no longer|didn.t|stopped|would|if|consider|advised)\b'):continue
                    # Require an actual-use predicate and a frequency referring to the
                    # same subject. Imperative use/take and a PRN order are insufficient.
                    if not has(clause,r'\b(?:uses|used|using|takes|taking|took|applies|applied|injects|injected|(?:i|they|patients?) (?:take|use))\b'):continue
                    if not has(clause,r'\b(?:times?|daily|weekly|nightly|monthly|every|once|twice|never|rarely|often|occasionally|sometimes|days?|hours?|weeks?|prn|as needed)\b'):continue
                    if has(clause,r'\b(?:no|without|skip\w*)\s+\w*\s*(?:use|dose)\b'):continue
                    yield clause.strip()
            elif relation=='return_interval':
                if return_interval(spec,span):yield span
            elif relation=='diagnosis':
                if has(heading,r'\b(?:family history|past medical history|differential|rule out)\b'):continue
                if has(span,r'\b(?:possible|ruled out|rule out|query|not confirmed|suspected|unlikely|family history|differential)\b'):continue
                if has(span,r'^(?:final |discharge |clinical )?(?:impression|diagnos(?:is|es)|assessment|dx)\s*[:–-]\s*\S'):
                    yield span
            elif relation=='duration':
                if has(span,r'\b(?:weeks?|days?|hours?|minutes?|months?|until|while|wk|wks|hrs)\b') and (
                        not spec.qualifier or has(span,r'\b(?:night|overnight|nightly|bedtime|sleep\w*)\b')):
                    yield span
            elif relation=='site':
                if not has(span,r'\b(?:left|right|bilateral|[LR])\b'):continue
                if spec.qualifier=='portion' and not has(span,r'\b(?:lateral|medial|distal|proximal|upper|lower|inner|outer|anterior|posterior|radial|ulnar|dorsal|ventral|edge|border|segment|pole)\b'):continue
                if has(span,r'\b(?:avulsion|excis\w*|remov\w*|inject\w*|repair\w*|resect\w*|amputat\w*|biops\w*|incis\w*|drain\w*)\b') and not has(span,r'\b(?:planned?|consent|may|consider|recommended|prior|no|not|without)\b'):
                    yield span
            elif relation=='dimension':
                if has(span,r'\d\s*(?:mm|cm|m|inches?|millimeters?|centimeters?)\b'):yield span
            elif relation=='listed_stage':
                if has(span,r'\b(?:known diagnoses|problem list|listed diagnoses)\b') and has(span,r'\bstage\s+[a-z0-9]+'):yield span


SINGLE=frozenset({'return_interval','reported_use','site','listed_stage','problem_action','diagnosis'})


def witnesses(spec,notes):
    scoped=[note for note in visit.signed_notes(notes) if note.ref.startswith('DocumentReference/')
            and (not spec.role or document_role(note)==spec.role)]
    if spec.relation in SINGLE and any(len(n.body.get('text') or '')>20000 for n in scoped):
        return
    if spec.relation=='reported_use' and any(use_conflict(spec,n.body.get('text') or '') for n in scoped):
        return
    for note in scoped:
        text=note.body.get('text') or ''
        if len(text)>20000:continue
        for span in dict.fromkeys(matches(spec,text)):
            if span in text:yield note,span


def issues(spec,selected):
    if not spec.role and not spec.relation:return []
    if not selected:return ['missing '+(spec.role or spec.relation)]
    if spec.relation in SINGLE and len({(n.ref,text) for n,text in selected})>1:
        return ['conflicting '+spec.relation]
    for note,excerpt in selected:
        if spec.role and document_role(note)!=spec.role:return ['requested '+spec.role]
        if spec.relation:
            text=note.body.get('text') or ''
            if spec.relation=='reported_use' and use_conflict(spec,text):
                return ['conflicting reported_use']
            matches_in_note=set(matches(spec,text))
            if excerpt not in matches_in_note:return ['unsupported '+spec.relation]
            if spec.relation in SINGLE and len(matches_in_note)!=1:
                return ['conflicting '+spec.relation]
    return []


def verify(database,scope,sources,spec):
    """Reopen the scoped record independently of the selector and its receipt."""
    if not database or not Path(database).is_file():return ['missing evidence store']
    selected=[]
    try:
        with closing(sqlite3.connect(Path(database).resolve().as_uri()+'?mode=ro',uri=True)) as db:
            for s in sources:
                row=db.execute("""SELECT record_id,stream,event_date,payload FROM record
                    WHERE record_id=? AND patient_id=? AND json_extract(payload,'$.source_table')=stream
                    AND json_extract(payload,'$.encounter_id')=?
                    AND json_extract(payload,'$.source_system') LIKE 'fhir:%'""",
                    (s.get('record_id'),scope.get('patient'),scope.get('encounter'))).fetchone()
                if not row:return ['missing scoped record']
                note=ed.Record.read(row)
                if note.stream!='notes':
                    if spec.active:return ['expected a signed note']
                    from .encounter_parts import structured
                    fields={(ref,key,str(value)) for candidate in structured([note])
                            for _,key,value,ref in candidate.evidence}
                    if (s.get('source_id'),s.get('field'),s.get('excerpt')) not in fields:
                        return ['unsupported structured field']
                    continue
                if s.get('field')!='text':return ['invalid note field']
                quote=s.get('excerpt')
                if (not quote or note.ref!=s.get('source_id') or not visit.signed_notes([note])
                        or quote not in (note.body.get('text') or '')):
                    return ['unsupported note excerpt']
                selected.append((note,quote))
            if spec.relation in SINGLE and selected:
                # The selector cannot erase a conflicting note by omitting its citation.
                systems={n.body.get('source_system') for n,_ in selected}
                if len(systems)!=1:
                    return ['mixed clinical sources']
                scoped=db.execute("""SELECT record_id,stream,event_date,payload FROM record
                    WHERE patient_id=? AND stream='notes'
                    AND json_extract(payload,'$.source_table')='notes'
                    AND json_extract(payload,'$.encounter_id')=?
                    AND json_extract(payload,'$.source_system')=? LIMIT 201""",
                    (scope.get('patient'),scope.get('encounter'),next(iter(systems)))).fetchall()
                if len(scoped)>200:
                    return ['incomplete conflict review']
                alternatives=list(witnesses(spec,[ed.Record.read(r) for r in scoped]))
                if (len(alternatives)!=1 or
                        {(n.id,s) for n,s in alternatives}!={(n.id,s) for n,s in selected}):
                    return ['missing or conflicting '+spec.relation]
    except (sqlite3.Error,ValueError,OSError,TypeError,KeyError,AttributeError):
        return ['unavailable note evidence']
    return issues(spec,selected)


def release(question,expectation,receipt,result,database):
    """Verify the user's original request independently of the route that answered."""
    from ..clinical import request_guard
    parts=request_guard.parts(question)
    hint=' '.join(request_guard.split_citations(question)[1])
    specs=compile_parts(parts,hint)
    if parts!=expectation['parts'] or describe(specs)!=expectation.get('note_requirements'):
        return ['The original note requirements changed.']
    items=receipt['source_findings'].get(expectation['operation'],{}).get('items',[])
    packet=result.get('record_citations') or {}
    citations={s['number']:s for s in packet.get('sources',[]) if isinstance(s,dict) and s.get('number')}
    gaps=[]
    for index,spec in enumerate(specs):
        group=[r for r in items if r.get('part')==index]
        if not group or any(r.get('note_requirement')!=spec.describe() for r in group):
            gaps.append('Missing original evidence requirement for '+parts[index])
            continue
        for item in group:
            numbers=item.get('citation_numbers',[])
            sources=[citations[n] for n in numbers if n in citations]
            if not sources or len(sources)!=len(numbers):
                gaps.append('Missing original excerpt for '+parts[index])
                continue
            gaps.extend(verify(database,expectation['scope'],sources,spec))
            # An excerpt cannot substantiate prose supplied by a reader.
            for source in sources:
                if source.get('field')!='text':continue
                quotes=[f.get('finding','') for f in packet.get('findings',[])
                        if source['number'] in f.get('citations',[])]
                if not quotes or any('“'+str(source.get('excerpt') or '')+'”' not in f for f in quotes):
                    gaps.append('The cited note passage differs from the displayed finding.')
    return list(dict.fromkeys(gaps))
