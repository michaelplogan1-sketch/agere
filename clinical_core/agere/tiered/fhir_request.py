"""Compile independent FHIR evidence obligations before choosing any answer.

Only a single authorized encounter can be handled here. Longitudinal analyses,
named records and saved cohorts keep their existing readers. A note can explain a
structured finding but must not silently replace its requested authority.
"""
from contextlib import closing
from dataclasses import dataclass
import re
import sqlite3

from ...contracts import digest
from ..clinical import ask_context
from . import fhir_relations as relations, fhir_workflow
from . import (bound_evidence, fhir_ed_episode as ed, fhir_visit_evidence as visit,
               original_chart_record, primary_findings, store)

OP = 'fhir_request_plan'
VITALS = {
    'blood pressure': r'blood pressure|bp',
    'pulse': r'pulse|heart rate',
    'oxygen saturation': r'oxygen (?:saturations?|levels?|sats?)|spo2|o2 sats?',
    'temperature': r'temperature',
    'respiratory rate': r'respiratory rate',
}
ANALYTE = re.compile(r'\b(?:anion gap|platelets?|creatinine|egfr|inr|potassium|sodium|lactate|glucose|'
                     r'troponin|bilirubin|albumin|hemoglobin(?: a1c)?|(?:hb)?a1c|wbc|hcg|calcium|magnesium)\b')
SOURCE = {'service':'ServiceRequest','immunization':'Immunization','consult':'DocumentReference',
          'unassigned':'Unresolved', 'lab':'Observation', 'vital':'Observation', 'exam':'Observation', 'report':'DiagnosticReport',
          'administration':'MedicationAdministration', 'prescription':'MedicationRequest',
          'referral':'ServiceRequest', 'note':'DocumentReference', 'handoff':'DocumentReference',
          'disposition':'Encounter', 'discharge':'DocumentReference'}
CLAUSE = re.compile(r'[?;]+\s*|,?\s+and\s+(?=(?:what|how|when|which|why|did|was|were|as of|does|where|who)\b)')


@dataclass(frozen=True)
class Need:
    kind: str
    request: str
    concept: str = ''
    count: int = 1
    # Field or passage checks compiled from the request before any reader runs.
    qualifiers: tuple = ()

    @property
    def authority(self):
        return SOURCE[self.kind]


# Rules map requested relationships to evidence, never to an expected value.
# Require separate coverage for each, even if a single sentence covers several.
# "Consult requested by ..." identifies the requester, not the records sought.
DOCUMENTS = (r'(?:records?|results?|reports?|charts?|studies|images?|imaging|films?|'
             r'summar(?:y|ies)|lists?|labs?|notes?|pathology|tracings?|transcripts?|documents?)')
DOCUMENT_REQUEST = (r'\b(?:obtain|request(?:ed|ing)?|collect|retrieve|send for|bring|fetch|gather)\b'
                    r'(?!\s+by\b)[^.!?\n]{1,160}\b'+DOCUMENTS+r'\b'
                    r'|\b'+DOCUMENTS+r'\b\s+(?:(?:were|was|have been|has been|are)\s+)?'
                    r'(?:requested|needed|sought)\b')
NOTE_FACETS = (
    (r'how much.{0,35}(?:drink|take|eat|formula|milk|fluid)|intake volume',
     'measured intake',r'\b(?:drank|took|fed|consumed|tolerated|intake)\b.{0,60}\d+\s*(?:m[lL]|oz|ounces?|cups?|liters?)\b'),
    (r'diapers?|urine output|voided','output',r'\b(?:wet diapers?|voided|urine output|urinated)\b'),
    (r'compare(?:d)? (?:it )?(?:with|to)|compared|previous (?:reading|value)',
     'comparison',r'\b(?:similar|prior|earlier|versus|vs|from|was|previous|compared|down|up)\b.{0,65}\d'),
    (r'call|warning signs?|red flags?', 'return instructions',r'\b(?:call|return|seek|contact|notify|report|urgent care)\b.{8,}'),
    (r'\b(?:hold|withhold|pause|stop taking)\b','medication instruction',r'\b(?:hold|withhold|pause|stop|skip|discontinue)\b.{4,}'),
    (r'sick days?|when ill','condition for holding',r'\b(?:sick days?|illness|dehydrat\w*|vomiting|unable to eat|when ill)\b'),
    (r'everyday|activities|daily tasks|functional limit','functional effects',
     r'\b(?:with|while|when|difficulty|unable|trouble)\b.{0,70}\b\w+ing\b'),
    (r'(?:what|which) (?:outside )?records|request\w* records','documents requested',DOCUMENT_REQUEST),
    (r'how soon|when.{0,35}(?:return|review|follow.up)','review interval',
     r'\b(?:in|after|within|return|follow.up)\b.{0,35}\b(?:\d+|one|two|three|four|six)\s*(?:days?|weeks?|months?|years?)\b'),
    (r'sooner|bring.{0,28}forward|earlier (?:review|visit)','early review triggers',
     r'\b(?:earlier|sooner|expedite\w*|urgent\w*)\b.{4,}'),
    (r'why.{0,60}(?:low|elevated|high|change|drop|rise)','reason for change',
     r'\b(?:because|secondary to|due to|attributed to|explained by|related to)\b.{4,}'),
    (r'respond|response|improv\w* after','response to intervention',
     r'\b(?:recovered|improved|responded|rose|increased|fell|decreased|unchanged|no change|back to)\b'),
)


def comparison_pattern(request,default):
    """Bind abbreviated comparisons, including parenthetical prior readings, to the requested month."""
    month=re.search(r'\b(?:compare(?:d)? (?:it )?(?:with|to)|versus|vs\.?)\s+(?:last |in )?'
                    r'(january|february|march|april|may|june|july|august|september|october|november|december)\b',request)
    if not month:
        return default
    target=r'\b(?:'+month[1]+'|'+month[1][:3]+r')\b'
    # Do not count the "1" in A1c or the decimals of a single value twice.
    number=r'(?<![\w.])\d+(?:\.\d+)?(?![\w]|\.\d)'
    return r'(?=.*'+target+r')(?=.*'+number+r'.+?'+number+r').+'


def qualifiers(kind, q):
    if kind=='consult':
        return tuple(relations.facets(q,relations.CONSULT))
    if kind in ('service','referral','immunization'):
        return (('source_fhir_status',None),)
    if kind=='disposition' and re.search(r'\b(?:admitted|admit)\b',q):
        return (('source_fhir_disposition_text',None),)
    if kind=='lab':
        return tuple((f,None) for f in (['value','source_fhir_issued_time'] if re.search(relations.ISSUE,q) else ['value']))
    if kind=='note':
        return tuple(relations.facets(q))+tuple((name,comparison_pattern(q,pattern) if name=='comparison' else pattern)
                     for request,name,pattern in NOTE_FACETS if re.search(request,q) and not (name=="reason for change" and re.search(r"misleading|unreliable",q)))
    if kind=='administration':
        fields=['source_fhir_status']
        if re.search(r'\b(?:doses?|how much|amount|rate|bolus|drip)\b',q):
            fields.extend(('dose','dose_unit'))
        if 'route' in q:
            fields.append('route')
        if re.search(r'\b(?:when|time)\b',q):
            fields.append('source_fhir_event_time')
        return tuple((name,None) for name in fields)
    if kind=='prescription':
        required=[('order_status',None)]
        if re.search(r'\b(?:dose|directions?|bedtime|skip\w*|how much|frequency)\b',q):
            required.append(('directions_text',None))
        if re.search(r'\b(?:skip\w*|missed dose|not eating)\b',q):
            required.append(('conditional directions',r'\b(?:skip\w*|omit|missed|hold|not eating|without food)\b'))
        return tuple(required)
    if kind=='exam':
        return tuple(relations.facets(q,relations.EXAM))
    if kind=='report':
        required=relations.facets(q,relations.IMAGING)
        if re.search(r'\b(?:how large|how big|size|diameter|dimension\w*)\b',q):
            required.append(('measurement',r'\d+(?:\.\d+)?\s*(?:mm|cm|millimeters?|centimeters?)\b'))
        return tuple(required)
    if kind=='handoff' and re.search(r'\b(?:planned|charted|given|started)\b',q):
        return (('documented treatment status',r'\b(?:given|administered|charted|documented|started|pending|planned|awaiting)\b'),)
    return ()


def assigned(clause, needs):
    """Reject extra clauses for which no specialist reader took responsibility."""
    kinds={n.kind for n in needs}
    if any(n.kind=='lab' and (n.request==clause or re.search(r'\b'+re.escape(n.concept)+r'\b',clause)
                               or re.search(relations.ISSUE+r'|\brecheck after\b',clause)) for n in needs):
        return True
    if any(n.kind=='vital' and re.search(r'\b(?:'+VITALS[n.concept]+r')\b',clause) for n in needs):
        return True
    signals={
        'service':r'\b(?:order\w*|active|complete\w*|blood work|tests?)\b',
        'consult':r'\b(?:consult\w*|specialist|restriction|target|plan|cardiology|orthop\w*|ent)\b',
        'immunization':visit.ROLES['vaccines'],
        'report':ed.IMAGING+r'|\b(?:hydronephrosis|cts|scans?|ruptur\w*|extent|extensive|displacement)\b'+r'|\b(?:how large|how big|size|diameter|dimension\w*|report)\b',
        'exam':r'\b(?:exam\w*|testing|strength|findings|test)\b',
        'prescription':visit.ROLES['orders']+r'|\b(?:skip\w*|order\w*|dose|why|directions?)\b',
        'administration':ed.MEDICATION+'|'+ed.ANTIBIOTICS+r'|\b(?:given|received|administered|receive\w*|start\w*|drip|bolus|infusion|mar|routes?|doses?|administrations?)\b|\bwhen$',
        'handoff':r'\b(?:handoff|planned|given|charted)\b',
        'disposition':ed.ADMISSION,
        'discharge':r'\b(?:home|discharg\w*)\b',
        'referral':visit.ROLES['referrals'],
        'note':r'\b(?:note|narrative|clinician|documented|wrote|plan|why|earlier|outside records)\b',
    }
    return (any(re.search(pattern,clause) for k,pattern in signals.items() if k in kinds)
            or ('note' in kinds and bool(qualifiers('note',clause))))


def plan(question):
    """Source requirements are independent of available records and reader output."""
    text = visit.split_text(question)
    cite = question[len(text):].lower()
    q = text.lower()
    routed=re.sub(r'\bwhat should i bring\b','what to bring',q) if 'note' in cite else q
    if (visit.NO_ROUTE.search(routed) or original_chart_record.TYPED_REFERENCE.search(question)
            or re.search(ed.TIMELINE, q) or re.search(r'\b(?:ever|previous visits?|across|last year|latest|earliest)\b',q)):
        return ()
    clauses = [c.strip(' .') for c in CLAUSE.split(q) if c.strip(' .')]
    if not clauses:
        return ()
    needs = []
    def add(kind, request=q, concept='', count=1):
        if not any((n.kind,n.concept)==(kind,concept) for n in needs):
            needs.append(Need(kind,request,concept,count,qualifiers(kind,request)))
    handoff = bool(re.search(r'\bhandoff\b', cite) or
                   re.search(r'\b(?:by|at|as of)\b.{0,22}\bhandoff\b',q))
    discharge = bool(re.search(r'\bdischarg\w*\b',q) and re.search(r'\b(?:plan|home|conditional)\b',q))
    # Citation hints constrain authority. A compound question without explicit
    # citation instructions still needs a plan before a single reader can win.
    compound=len(clauses)>1
    consult=bool(re.search(r'\bconsult(?:ation)?s?\b',cite) or
                 (re.search(r'\bconsult(?:ant|ation)?\b',q) and relations.facets(q,relations.CONSULT)))
    admission=bool(re.search(r'\b(?:admit|admitted|admitting|disposition)\b',q) and ('encounter' in cite or (compound and not cite)))
    service=bool((re.search(r'\borders?\b',cite) or (compound and not cite and
                  re.search(r'\b(?:test|lab|panel|blood work)\w*\b.{0,45}\border\w*\b',q))) and not re.search(r'prescription|referral',cite+' '+q)
                 and re.search(r'\b(?:ordered|orders?|tests?|panels?|blood work|status)\b',q))
    vaccines=bool(re.search(visit.ROLES['vaccines'],q+' '+cite))
    ask_note = bool(re.search(r'\b(?:notes?|narrative)\b',cite) or
                    (compound and not cite and re.search(r'\b(?:visit note|signed note|nursing note)\b',q)))
    asks_lab = bool(re.search(r'\b(?:lab(?:oratory)?s?|results?|blood work)\b',cite))
    asks_vital = bool(re.search(r'\b(?:vitals?|oxygen readings?)\b',cite))
    administration = re.search(r'\b(?:administrations?|mar)\b',cite) or (
        not handoff and re.search(r'\b(?:given|administered|received|did the patient get|bolus|infusion|drip)\b',q)
        and re.search(ed.MEDICATION+'|'+ed.ANTIBIOTICS+r'|\b(?:route|drug|medicine)\b',q))
    # A status question about planned treatment in a handoff is not a lab request.
    contextual = re.search(r'\b(?:sick days?|hold|activities|daily tasks|what changes|call|'
                           r'what records|how soon|why|earlier|drank|drink|feeding|diaper|symptoms?|compar\w*|(?:the|visit|signed) note)\b',q)
    note_only = bool(cite) and ask_note and not (consult or vaccines or service) and not re.search(r'\b(?:lab\w*|vital\w*|observations?|readings?|orders?|'
                                            r'exam\w*|reports?|administrations?|encounter|prescription)\b',cite)
    if not note_only:
        for c in clauses:
            if (not service or asks_lab) and (asks_lab or re.search(r'\b(?:results?|labs?|levels?|panel|measured|value|was|were)\b',c)) and not (
                    re.search(r'\b(?:replacement|infusion|doses?|administer\w*|given|prescribed)\b', c) and not re.search(r'\b(?:results?|levels?|testing|before and after)\b',c)):
                for name in ANALYTE.findall(c):
                    if 'glucose'==name and 'home' in c and not asks_lab:
                        continue
                    request=c
                    if re.search(relations.ISSUE,q) and len(set(ANALYTE.findall(q)))==1:
                        request+=' '+next((a for a in clauses if re.search(relations.ISSUE,a) and a!=c),'')
                    if len(set(ANALYTE.findall(q)))==1:
                        request+=' '+' '.join(a for a in clauses if 'recheck after' in a and a!=c)
                    series=bool(re.search(relations.SERIES,c) or re.search(r'\brecheck after\b',q))
                    add('lab',request.strip(),name,2 if series else 1)
            for name,pattern in VITALS.items():
                if re.search(r'\b(?:'+pattern+r')\b',c) and (asks_vital or not ask_note or not cite or 'vital' in cite or 'readings' in cite):
                    if re.search(r'\b(?:ecg|ekg)\b',c) and not asks_vital:
                        continue
                    multiple = (re.search(r'\b(?:arrival|triage|initial)\b',q)
                                and re.search(r'\b(?:repeat|recheck|reassessment)\b',q))
                    add('vital',q,name,2 if multiple else 1)
        if re.search(ed.IMAGING+r'|\b(?:cts|scans?)\b',q) and (not ask_note or not cite or 'report' in cite or consult):
            add('report',count=2 if re.search(r'\b(?:both|two) (?:scan |imaging |ct )?reports?\b',cite)
                or re.search(r'\b(?:first|initial) and repeat .{0,20}(?:cts|scans|reports)\b',q) else 1)
        if re.search(r'\b(?:exam|examination)\b',cite) or (not ask_note and re.search(visit.ROLES['exam'],q)):
            add('exam')
        if re.search(visit.ROLES['orders'],q) or 'prescription' in cite or re.search(r'\b(?:bedtime|ordered) dose\b',q):
            add('prescription')
        if re.search(visit.ROLES['referrals'],q) and ('order' in cite or not ask_note or 'status' in q):
            add('referral',count=2 if re.search(r'\b(?:both|two) (?:referral )?orders\b',cite) else 1)
        if service:
            add('service',q,count=2 if re.search(r'\b(?:both|two) orders\b',cite+' '+q) else 1)
        if vaccines:
            products=set(re.findall(r'\b(?:mmr|varicella|tdap|hpv|influenza|pneumococcal|covid|hepatitis [ab])\b',q.replace('chickenpox','varicella')))
            for product in sorted(products or {''}):
                add('immunization',q,product)
        if administration:
            add('administration',q,count=2 if ('bolus' in q and re.search(r'\b(?:drip|infusion)\b',q)) or re.search(r'\b(?:both|two) (?:actual )?administrations?\b',cite) else 1)
    if consult:
        add('consult','? '.join(c for c in clauses if re.search(r'consult\w*|cardiology|orthop\w*|\bent\b|restriction|target',c) or relations.facets(c,relations.CONSULT)) or q)
    if handoff:
        add('handoff')
    if admission or discharge:
        add('disposition')
    if discharge:
        add('discharge')
    elif not handoff and not consult and (ask_note or (needs and contextual and len(clauses)>1 and not cite)):
        # Give local narrative readers the unresolved portion only.
        pending=[c for c in clauses if not assigned(c,needs) or qualifiers('note',c)]
        add('note','? '.join(pending) or q)
    # Existing single-source readers remain authoritative for isolated lookups.
    # Multiple facts from a single narrative need independent coverage as well.
    if len({n.kind for n in needs})<2:
        # A recognized question followed by an unsupported request cannot
        # silently disappear behind a single-source answer.
        unknown=any(not assigned(c,needs) for c in clauses)
        if needs and compound and unknown and (not cite or re.search(r'\b(?:labs?|observations?|vitals?)\b',cite)):
            return tuple(needs+[Need('unassigned',c,c) for c in clauses if not assigned(c,needs)])
        if not (len(needs)==1 and needs[0].kind=='note' and len(clauses)>=2 and len(needs[0].qualifiers)>=2):
            return ()
    if {n.kind for n in needs}=={'disposition','discharge'}:
        return ()
    for clause in clauses:
        if not assigned(clause,needs):
            add('unassigned',clause,clause)
    return tuple(needs)


def _linked(rows, anchor):
    encounter = anchor.body['encounter_id']
    return [r for r in rows if r.body.get('encounter_id')==encounter
            and r.body.get('source_system')==anchor.body.get('source_system')
            and r.status not in ed.EXCLUDED]


def _ed_read(result, need, anchor, rows):
    episode=ed.Episode(result.question,result.patient,anchor,rows,set())
    if need.kind=='report':
        episode.imaging()
    elif need.kind=='administration':
        episode.medication()
    elif need.kind=='handoff':
        episode.signed_plan('handoff')
    elif need.kind=='disposition':
        if re.search(r'\b(?:admit|admitted)\b',result.question,re.I):
            episode.admission()
        else:
            episode.signed_plan('discharge')
    else:
        raise ValueError(need.kind)
    by_id={r.id:r for r in [anchor,*rows]}
    for finding in episode.findings:
        evidence=[episode.citations[i-1] for i in finding['citations']]
        if finding['finding'] in episode.missing:
            result.unknown(finding['finding'])
            continue
        text=finding['finding']
        if text.startswith('“'):
            text=('Signed handoff — ' if need.kind=='handoff' else 'Signed ED plan — ')+text
        result.add(text,*((by_id[c['record_id']],c['field'],c['excerpt'],c['source_id']) for c in evidence))


def _read(result, need, anchor, rows):
    q = need.request
    if need.kind=='unassigned':
        result.unknown('I could not establish the requested evidence for “'+q+'”.')
    elif need.kind=='report' and need.count>1:
        relations.scans(result,need,rows)
    elif need.kind=='report' and anchor.body.get('type')!='emergency':
        visit.reports(result,q,rows)
    elif need.kind in ('administration','handoff','disposition','report'):
        _ed_read(result,need,anchor,rows)
    elif need.kind=='vital':
        if re.search(r'\b(?:last|latest|final)\s+(?:ed |set of )?(?:recheck|reassessment|vitals?|reading|measurement)',q):
            choices=[r for r in rows if r.stream=='vitals' and r.event]
            if not choices:
                return
            last=max(r.event for r in choices)
            if sum(r.event==last for r in choices)!=1:
                return
            q+=' '+last.strftime('%H:%M')
        # One measurement per pass. BP and pulse often share the same imported row.
        times=' '.join(ed.CLOCK.findall(q))
        timing=' '.join(re.findall(r'\b(?:triage|recheck|reassessment|repeat)\b',q))
        if re.search(r'\b(?:arrival|initial)\b',q):
            timing+=' triage'
        visit.vitals(result,' '.join([need.concept,timing,times]),rows,corroborate=True)
    elif need.kind=='lab':
        relations.measurements(result,need,rows)
    elif need.kind=='service':
        relations.orders(result,need,rows)
    elif need.kind=='immunization':
        visit.vaccine(result,need.concept or q,rows,None,set())
    elif need.kind=='consult':
        relations.note(result,need,rows)
    elif need.kind=='exam':
        visit.exam(result,q,rows)
    elif need.kind=='prescription':
        visit.medication_orders(result,q,rows)
    elif need.kind=='referral':
        visit.referrals(result,q,rows)
    elif need.kind=='note':
        relations.note(result,need,rows)
    else:
        raise ValueError(need.kind)


def resolve(result,need,anchor,rows):
    """A retry is local to one failed requirement. It cannot erase other answers."""
    start=len(result.sources)
    before=len(result.unmet)
    line=len(result.lines)
    _read(result,need,anchor,rows)
    if len(result.sources)>start or need.kind not in ('report','referral'):
        return
    # Try a modality alias or a coded consultation order only when the primary
    # lookup yielded no evidence. Keep the abstention if the fallback also fails.
    retry=visit.Visit(need.request,result.patient,result.scope)
    if need.kind=='report':
        relations.scans(retry,need,rows)
    else:
        relations.orders(retry,need,rows)
    ok=(not retry.unmet and not uncovered(need,retry.sources)
        and len({s['source_id'] for s in retry.sources})>=need.count)
    result.steps.append(dict(component='evidence_review',operation='retry_'+need.kind,
                             requested=[need.kind],unresolved=[] if ok else [need.kind],paid_calls=0))
    if not ok:
        return
    del result.unmet[before:]
    del result.lines[line:]
    by_id={r.id:r for r in rows}
    for finding in retry.findings:
        sources=[retry.sources[i-1] for i in finding['citations']]
        result.add(finding['finding'],*((by_id[s['record_id']],s['field'],s['excerpt'],s['source_id'])
                                         for s in sources))


def requires_ed_visit(question):
    # A declined alternative is not an encounter anchor. Preserve any other
    # affirmative ED reference and the normal unique-encounter requirement.
    alternative=(r'\b(?:instead of|rather than|without)\s+'
                 r'(?:(?:going|returning|being sent|traveling|transferring|a transfer)\s+to\s+|visiting\s+)'
                 r'(?:the\s+|an?\s+)?(?:ed|er|emergency (?:department|room))\b')
    return bool(re.search(ed.ED,re.sub(alternative,' ',question,flags=re.I),re.I))


def specialist(question,parts,needs,day,*,allow_episode=True):
    """Prefer an episode reader only when it can own the entire request.

    Preserve proof-bearing note relations, explicit resource bindings and
    multi-authority projections. An ED reader still checks its actual anchor.
    """
    from . import encounter_parts, note_proof, fhir_workflow
    from ..clinical import request_guard
    if not (parts or needs) or original_chart_record.TYPED_REFERENCE.search(question):
        return None
    hint=' '.join(encounter_parts.citation_hint(question))
    specs=note_proof.compile_parts(parts or request_guard.parts(question),hint)
    if any(s.relation for s in specs):
        return None
    requested=encounter_parts.expected(hint)
    kinds={n.kind for n in needs if n.kind!='unassigned'}
    if tuple(sorted(requested)) in fhir_workflow.REVIEWED_PROJECTIONS:
        return None
    if allow_episode and (requires_ed_visit(question) or re.search(ed.IMAGING+'|'+ed.CONSULT,question,re.I)):
        if not (requested|kinds)-{'report','service','consult','lab','administration','note','encounter','disposition'}:
            return ed
    if not day or not requested:
        return None
    # Use the dated source resolver for one authoritative source class,
    # including comparison with a prior value narrated in the same note.
    if (requested in ({'report'},{'note'},{'prescription'}) and
            (not kinds-requested or (requested=={'note'} and kinds=={'note','lab'}
             and re.search(r'\bobservations?\b',hint,re.I)))):
        return visit
    return None


def chart_wide(question,day):
    """A latest value needs all encounters. A dated note can span shifts or visits."""
    from . import encounter_parts, exact_note
    if re.search(r'\b(?:most recent|latest|across visits|previous visit)\b',question,re.I):
        return True
    hint=' '.join(encounter_parts.citation_hint(question))
    return bool(day and encounter_parts.expected(hint)=={'note'}
                and exact_note.LOOKUP.search(question) and not requires_ed_visit(question))


def answer(question,patient=None,*,workspace_path=None):
    needs=plan(question)
    from . import encounter_parts
    slots=encounter_parts.requests(question)
    if original_chart_record.TYPED_REFERENCE.search(question):
        return None
    if (not needs and not slots) or store.foreign() or store.mapping():
        return None
    days,years=bound_evidence.dates_in(question)
    if len(days)>1 or len(years)>1 or (years and not days):
        return None
    day=next(iter(days),None)
    if patient and workspace_path is None and chart_wide(question,day):
        return None
    preferred=specialist(question,slots,needs,day)
    while preferred is not None:
        # A declined reader must not bind its tentative encounter or source
        # rows to another answer.
        from copy import deepcopy
        state=ask_context.current()
        before=deepcopy(state)
        response=preferred.answer(question,patient=patient,workspace_path=workspace_path)
        if response is not None:
            return response
        if state is not None:
            state.clear()
            state.update(before)
        if preferred is not ed or requires_ed_visit(question):
            break
        preferred=specialist(question,slots,needs,day,allow_episode=False)
    try:
        with closing(store.connect(cohort=[patient] if patient else None)) as db:
            who=visit.find_patient(db,question,patient)
            if not who:
                return None
            if slots:
                hint=' '.join(encounter_parts.citation_hint(question))
                from . import note_proof
                specs=note_proof.compile_parts(slots,hint)
                signature=fhir_workflow.projection(encounter_parts.expected(hint),workspace_path,specs)
                needs=tuple(Need(kind,question) for kind in signature)
                data,retrieval=fhir_workflow.retrieve(db,needs,who,workspace_path,projected=True)
                if retrieval and signature!=('compound',):
                    retrieval['reviewed_projection']=True
            else:
                data,retrieval=fhir_workflow.retrieve(db,needs,who,workspace_path)
            rows=[ed.Record.read(row) for row in data]
    except (store.RecipeError,sqlite3.Error,OverflowError):
        return None
    if not rows:
        return None
    anchors=[r for r in rows if r.stream=='encounters' and r.status not in ed.EXCLUDED
             and r.body.get('encounter_id') and (not day or r.day==day)]
    if requires_ed_visit(question):
        anchors=[r for r in anchors if r.body.get('type')=='emergency']
    if len(anchors)!=1:
        reason='A unique encounter could not be verified. Please specify the visit date or service.'
        return primary_findings.deliver(question,[who],OP,{},None,reason,[],visit.METHOD,unmet=[reason])
    anchor=anchors[0]
    scope={'patient':who,'encounter':anchor.body['encounter_id'],'start':anchor.day,'end':anchor.day}
    if ask_context.bind_execution_scope(OP,**scope):
        return None
    if slots:
        rows=_linked(rows,anchor)
        synthetic=(workspace_path is not None and anchor.body.get('synthetic') is True
                   and all(r.body.get('synthetic') is True for r in rows))
        return encounter_parts.compose(visit.Visit(question,who,scope),rows,slots,workspace_path,retrieval,synthetic)
    required=[{'id':f'{need.kind}_{i}', 'request':need.request, 'concept':need.concept,
               'resource_type':need.authority, 'minimum_sources':need.count,
               'qualifiers':[name for name,_ in need.qualifiers]} for i,need in enumerate(needs)]
    ask_context.remember('source_requirements',{'operation':OP, 'scope':scope, 'items':required},cohort=[who])
    selected=_linked(rows,anchor)
    result=visit.Visit(question,who,scope)
    if any(n.kind=='handoff' for n in needs):
        selected=_as_of_handoff(question,selected)
    checklist=[]
    disposition_start=0
    for item,need in zip(required,needs):
        first=len(result.sources)
        before=len(result.unmet)
        if need.kind=='discharge':
            # The disposition reader delivers the signed plan with the encounter.
            first=disposition_start
        else:
            if need.kind=='disposition':
                disposition_start=first
            resolve(result,need,anchor,selected)
        sources=[s for s in result.sources[first:] if s['source_id'].startswith(need.authority+'/')]
        missing=uncovered(need,sources)
        if len({s['source_id'] for s in sources})<need.count:
            missing.append(need.concept or need.kind)
        complete=not missing and len(result.unmet)==before
        if missing and len(result.unmet)==before:
            result.unknown(f"Could not verify {', '.join(missing)} from {need.authority} in this encounter.")
        findings=[f for f in result.findings if set(f['citations']) & {s['number'] for s in sources}]
        checklist.append({**item, 'finding_digest':digest(findings), 'status':'resolved' if complete else 'unresolved',
                          'missing':missing, 'citation_digest':digest(sources), 'citation_numbers':[s['number'] for s in sources],
                          'evidence_ids':sorted({s['record_id'] for s in sources}),
                          'source_ids':sorted({s['source_id'] for s in sources})})
    ask_context.evidence_checklist(OP,scope,checklist,cohort=[who],
                                   required=[item['id'] for item in required])
    out=result.deliver(workspace_path)
    out['planner_receipt']['request_plan']=checklist
    if retrieval:
        out['planner_receipt']['fhir_retrieval']=retrieval
    return out


def uncovered(need,sources):
    refs={s['source_id'] for s in sources}
    missing=[]
    for name,pattern in need.qualifiers:
        if pattern:
            if not any(re.search(pattern,s['excerpt'],re.I) for s in sources) or (
                    need.kind=='report' and need.count>1 and any(not any(
                        s['source_id']==ref and re.search(pattern,s['excerpt'],re.I) for s in sources) for ref in refs)):
                missing.append(name)
        elif not refs or refs!={s['source_id'] for s in sources if s['field']==name and s['excerpt']}:
            missing.append(name)
    return missing


def _as_of_handoff(question,rows):
    clock=ed.CLOCK.search(question)
    matches=[r for r in visit.signed_notes(rows) if r.event and re.search(r'\bhandoff\b',r.heading,re.I)
             and (not clock or r.event.strftime('%H:%M')==clock[0].zfill(5))]
    if len(matches)!=1:
        return []
    cutoff=matches[0].event
    return [r for r in rows if r.event and r.event<=cutoff and (not r.available or r.available<=cutoff)
            and (r.stream not in ('labs','diagnostic_test_reports') or r.available)]
