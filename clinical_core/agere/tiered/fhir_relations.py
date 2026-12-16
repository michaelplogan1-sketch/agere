"""Evidence relations for single-encounter questions.

Labels in a question are search hints. Only linked original fields and literal
statements can satisfy a relation. An ID, a plausible model output, or even a
complete-looking paragraph by itself is insufficient.
"""
import re

from . import fhir_ed_episode as ed, fhir_visit_evidence as visit, note_sentences


SERIES = r'\b(?:before and after|first and (?:second|last)|first to last|repeat(?:ed)?|recheck|serial|on each|trend|compared? with the recheck)\b'
ISSUE = r'\b(?:reported|released|issued|resulted)\b'
TIME = r'\b(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|twelve)\s+(?:working |business )?(?:minutes?|hours?|days?|weeks?|months?|years?)\b'
# Language that asks for a relation and the corresponding *source* predicate.
# More than one predicate may apply even inside a single clause.
RELATIONS = (
    (r'\b(?:who|which (?:team|service))\b.{0,75}\b(?:review|follow\w*|send|check|confirm|communicate|monitor)\b',
     'owner', r'\b(?:owns? review|reviews? the next|will (?:review|check|follow|contact|send|confirm)|responsible for)\b'),
    (r'\b(?:who (?:gets?|receives?)|copy to|copied to)\b',
     'recipient',r'\b(?:copied to|copy to|forwarded to|receives? (?:the|a) (?:results?|copy))\b'),
    (r'\b(?:by when|deadline|within how long)\b',
     'deadline',r'\b(?:within|by|no later than)\s+(?:'+TIME+r'|\d{4}-\d\d-\d\d)'),
    (r'\b(?:come back|want (?:me|us|them) back|return visit|my next visit|next well check)\b',
     'return interval',r'(?=.*\b(?:clinic|next well|return|follow.up|f/u|come back)\b).*'+TIME),
    (r'\b(?:lipids?|panel|tests?)\b.{0,48}\b(?:within|before|next visit|due)\b',
     'test window',r'\b(?:test|labs?|panel|profile|screen\w*)\b.{0,90}\b(?:within|before|in|next)\b'),
    (r'\bbefore (?:the |my )?next visit\b',
     'before next visit',r'\b(?:before|prior to)\b.{0,25}\bvisit\b'),
    (r'\b(?:bring|take)\b.{0,24}\b(?:next time|next visit|with me)\b|\bwhat should (?:i|we) bring\b',
     'bring to visit',r'\b(?:bring|return .{0,35}with|come .{0,35}with)\b'),
    (r'\b(?:records?|reports?)\b.{0,48}\b(?:delayed|late|not received)\b',
     'delay plan',r'\b(?:delayed|not received|overdue|unavailable)\b.{0,95}\b(?:call|contact|reach|request)\b'),
    (r'\b(?:control|controlled|severity)\b.{0,30}\b(?:described|assessed|rated|classified)\b',
     'assessment',r'\b(?:controlled|uncontrolled|mild|moderate|severe|stable|worsening)\b'),
    (r'\b(?:pain|score)\b.{0,30}\b(?:change|improve|after)\b',
     'response',r'\b(?:pain|score)\b.{0,35}\d+.{0,50}\b(?:to|after|at|then)\b.{0,30}\d+'),
    (r'\b(?:any more|further|another|additional)\b',
     'additional treatment',r'\b(?:additional|further|another|redosed?|repeat dose)\b'),
    (r'\b(?:immediate|stat)\b.{0,45}\bordered\b','urgency',r'\b(?:immediately|stat|right away|before leaving)\b'),
    (r'\b(?:misleading|unreliable|interpret\w*|falsely)\b',
     'interpretation limits',r'\b(?:cannot establish|unreliable|misleading|caution|limited by|falsely)\b'),
    (r'\b(?:already a result|result available|was it measured|any result)\b',
     'result availability',r'\b(?:no measured|no result|no .{1,30} available|measured at|resulted at|result pending)\b'),
    (r'\b(?:earlier contact|contact sooner|earlier call|call sooner)\b',
     'early contact',r'\b(?:call|earlier|sooner|immediately)\b.{0,30}\b(?:if|for|with|when)\b'),
    (r'\b(?:task|activity|maneuver)\b.{0,50}\b(?:brought|provoked|triggered|caused|reproduced)\b',
     'provoking activity',r'\b(?:reproduces?|provokes?|causes?|triggers?|brings on|hurts?|painful)\b'),
)
# Required report/exam attributes are checked separately. A valid report
# reference is insufficient if it lacks one of the requested relationships.
IMAGING = (
    (r'\bruptur\w*','rupture status',r'\b(?:ruptur\w*|intact)\b'),
    (r'\b(?:side|laterality)\b','laterality',r'\b(?:left|right|bilateral)\b'),
    (r'\bhow extensive\b','extent',r'\b(?:diffuse|focal|extensive|mild|moderate|severe|limited)\b|\d+\s*(?:%|percent)'),
    (r'\b(?:qt[c]?|corrected qt)\b','QT interval',r'\bqt[c]?\s*[:=]?\s*\d+'),
    (r'\b(?:blood flow|perfusion)\b','flow',r'\b(?:flow|perfusion|patent|vascularity)\b'),
    (r'\bhydronephrosis\b','hydronephrosis',r'\bhydronephrosis\b'),
    (r'\bdisplacement\b','displacement',r'\b(?:displac\w*|offset)\b'),
    (r'\bdepression\b','depression',r'\bdepress\w*\b'),
)
EXAM = (
    (r'\b(?:grip|grasp)\b','grip',r'\b(?:grip|grasp)\b'),
    (r'\bpinch\b','pinch',r'\bpinch\b'),
    (r'\brange of motion\b','motion',r'\b(?:range of motion|rom|degrees)\b'),
    (r'\b(?:tremor|shaking)\b','tremor',r'\b(?:tremor|shaking)\b'),
    (r'\b(?:sweating|diaphoresis)\b','sweating',r'\b(?:sweating|diaphoresis|diaphoretic)\b'),
    (r'\bcrackles\b','crackles',r'\b(?:crackles|rales)\b'),
    (r'\bedema\b','edema',r'\b(?:edema|swelling)\b'),
    (r'\baccessory muscle','effort',r'\baccessory muscle'),
    (r'\bspeaking\b','speech',r'\b(?:speak\w*|sentences?)\b'),
)
CONSULT = (
    (r'\b(?:immediate\w*|urgent\w*|emergent\w*|move .{1,25} up)\b','escalation trigger',
     r'\b(?:prompt|if|for|with|trigger)\b.{0,70}\b(?:urgent|immediate|emergent)\w*\b'),
    (r'\b(?:target|goal|upper limit|ceiling)\b','goal',r'\b(?:target|goal|aim)\b.{0,65}\d'),
    (r'\b(?:upper limit|maximum|ceiling|not exceed)\b','limit',r'\b(?:never above|do not exceed|maximum|limit|ceiling|no more than)\b.{0,30}\d'),
    (r'\b(?:weight[ -]?bearing|activity restriction)\b','restriction',r'\b(?:weight[ -]?bearing|nwb|wbat|no weight)\b'),
    (r'\b(?:when|how soon|how long)\b.{0,65}\b(?:remove|removal|recheck|return)\b',
     'planned timing',r'(?=.*\b(?:remov\w*|recheck|return)\b).*'+TIME),
)


def facets(q, definitions=RELATIONS):
    return [(label,pattern) for intent,label,pattern in definitions if re.search(intent,q)]


def note(result, need, rows):
    """Ask local readers only about the narrative portion. Re-read unresolved
    predicates against the original document, never a generated summary."""
    notes=visit.signed_notes(rows)
    q=need.request
    if need.kind=='consult':
        notes=[n for n in notes if n.body.get('note_type')=='11488-4'
               or re.search(r'\bconsult(?:ation)?\b',n.heading,re.I)]
    if not notes:
        return
    best=ed.best(notes,ed.terms(q))
    if not best:
        scores=[(len(visit.words(n.body.get('text') or '') & visit.words(q)),n) for n in notes]
        top=max(score for score,_ in scores)
        matches=[n for score,n in scores if score==top and score>0]
        if len(matches)!=1:
            result.unknown('Please specify which signed note or consultant to use.')
            return
        best=matches[0]
    text=best.body.get('text') or ''
    if len(text)>11000:
        return
    quoted=visit.extract_note(q,best,result.steps)
    if not need.qualifiers:
        for span in quoted:
            if span in text:
                result.add(f'“{span}”',(best,'text',span))
        return
    # Preserve post-intervention scope even on the second pass.
    if re.search(r'\b(?:after|following)\s+(?:the |a )?[a-z]{4,}',q) and not re.search(
            r'\b(?:any more|further|additional|pain score|following the result)\b',q):
        pool=visit.scoped_sentences(text,q)
    else:
        pool=[s for s in note_sentences.split(text) if 8<len(s)<=640]
    wanted=dict(need.qualifiers)
    chosen=[]
    for stage,candidates in [('ranked_passages',[s for s in quoted if s in pool]),('original_sentences',pool)]:
        if not wanted:
            break
        pending=list(wanted)
        for label in pending:
            hits=[s for s in candidates if re.search(wanted[label],s,re.I)]
            if hits:
                span=max(hits,key=lambda s:(len(visit.words(q)&visit.words(s)),-len(s)))
                if label=='provoking activity':
                    i=pool.index(span)
                    if i and len(visit.words(q)&visit.words(pool[i-1]))>=1:
                        chosen.append(pool[i-1])
                chosen.append(span)
                del wanted[label]
        result.steps.append(dict(component='evidence_review',operation=stage,requested=pending,
                                 unresolved=list(wanted),paid_calls=0))
    for span in dict.fromkeys(chosen):
        if span in text:
            result.add(f'“{span}”',(best,'text',span))


def orders(result,need,rows):
    """Bind current status to the request itself. No inference from a note."""
    q=need.request
    options=[r for r in rows if r.stream=='service_requests' and r.ref.startswith('ServiceRequest/') and r.status]
    if need.kind=='referral':
        options=[r for r in options if ed.order_kind(r)=='consult' or re.search(r'referral|consult',r.heading,re.I)]
    else:
        options=[r for r in options if not ed.order_kind(r) or ed.order_kind(r)=='lab']
    terms=visit.words(q)-{'visit','blood','referral','order','orders','evaluation','test','tests','assessment','active','complete','follow'}
    relevant=[r for r in options if terms & visit.words(r.heading)]
    if relevant and need.count==1 and not re.search(r'\b(?:which|what) (?:blood |lab )?(?:tests|orders)\b',q):
        options=relevant
    elif not relevant and not re.search(r'\b(?:blood work|blood tests|laboratory tests|lab orders|labs|all orders)\b',q):
        return
    if len(options)>1 and need.count==1 and not re.search(r'\b(?:tests|orders|panels|labs|referrals|blood work)\b',q):
        result.unknown('Multiple service requests match. Please specify which order.')
        return
    for row in sorted(options,key=lambda r:(r.day,r.heading)):
        result.add(f'{row.heading} — order status {row.status}.',(row,'source_fhir_status',row.status))


def measurements(result,need,rows):
    q=need.request
    concept=visit.words(need.concept)
    def matches(row):
        terms=visit.measurement_terms(row)
        if 'troponin' in concept:
            terms=terms-{'high','sensitivity','i','t','hs'}
        if 'point' in terms and 'point' not in visit.words(q):
            return False
        return terms==concept or (concept<=terms and terms<=visit.words(q))
    opts=[r for r in rows if r.stream=='labs' and r.status in ed.FINAL
          and r.body.get('value') is not None and matches(r)]
    if len(opts)>1 and (not all(r.event for r in opts) or len(set(r.event for r in opts))<len(opts)):
        result.unknown('The measurement sequence is ambiguous. Please specify a time or specimen.')
        return
    opts.sort(key=lambda r:r.event)
    boundary=None
    if re.search(r'\b(?:after|before)\b.{0,24}\b(?:replacement|transfusion)\b',q) and need.count>1:
        meds=[r for r in rows if r.stream=='medication_administrations' and r.status=='completed' and r.event]
        if 'transfusion' in q:
            meds=[m for m in meds if re.search(r'\b(?:red blood cells|prbc|packed cells|plasma|platelets)\b',m.heading,re.I)]
        else:
            meds=[m for m in meds if concept<=visit.words(m.heading)]
            route=ed.administration_route(result.question.lower())
            if route:
                meds=[m for m in meds if ed.administration_route(m.body.get('route') or '')==route]
        if len(meds)!=1 or not any(o.event and o.event<meds[0].event for o in opts) or not any(o.event and o.event>meds[0].event for o in opts):
            result.unknown('A unique treatment between the requested measurements was not established.')
            return
        boundary=meds[0]
    if re.search(r'\b(?:first|initial)\b',q) and need.count==1:
        opts=opts[:1]
    if 'first and second' in q:
        opts=opts[:2]
    for i,row in enumerate(opts):
        unit=row.body.get('unit')
        value=row.body['value']
        observed=row.body.get('source_fhir_event_time') or row.body.get('event_time')
        time=ed.clock(row.event) if row.event else row.day
        when=' at '+time if time and (len(opts)>1 or 'first' in q) else ''
        prefix=''
        evidence=[(row,'value',value),(row,'unit',unit)]
        if when and row.event:
            evidence.append((row,'source_fhir_event_time',observed))
        if boundary:
            prefix='Before treatment — ' if row.event<boundary.event else 'After treatment — '
            evidence.append((boundary,'source_fhir_event_time',boundary.body.get('source_fhir_event_time')))
        elif len(opts)>1:
            prefix='Initial — ' if not i else 'Repeat — '
        issued=row.body.get('source_fhir_issued_time') or row.body.get('recorded_time')
        if re.search(ISSUE,q) and issued:
            when+=f' (reported {issued[:10]})'
            evidence.append((row,'source_fhir_issued_time',issued))
        result.add(f'{prefix}{row.heading} measured {value} {unit or ""}{when}.',*evidence)


def scans(result,need,rows):
    q=need.request
    candidates=[r for r in rows if r.stream=='diagnostic_test_reports' and r.status in ed.FINAL and r.body.get('conclusion')]
    def tokens(text):
        return ed.terms(re.sub(r'\bUS\b','ultrasound',text,flags=re.I))
    modalities={'ct','mri','ultrasound','radiograph','ecg'}
    requested=tokens(q)
    narrowed=[r for r in candidates if (tokens(r.heading)&requested&modalities)]
    if requested&modalities:
        candidates=narrowed
    if not candidates:
        return
    if need.count>1:
        scored=[(len(tokens(r.heading)&requested),r)for r in candidates]
        peak=max(k for k,_ in scored)
        chosen=[r for k,r in scored if k==peak and k]
        if len(chosen)!=need.count or not all(r.event for r in chosen) or len({r.event for r in chosen})!=len(chosen):
            result.unknown('Could not establish an unambiguous sequence of matching reports.')
            return
        for i,r in enumerate(sorted(chosen,key=lambda r:r.event)):
            conclusion=r.body['conclusion']
            text=re.split(r'(?im)^impression\s*\n',conclusion)[-1].strip()
            result.add(f'{"Repeat" if i else "Initial"} {r.heading} at {ed.clock(r.event)} — {text}',
                       (r,'conclusion',text),(r,'source_fhir_event_time',r.body.get('source_fhir_event_time') or r.body.get('event_time')))
    else:
        visit.reports(result,q,candidates)
