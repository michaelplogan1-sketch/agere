"""Evidence projection for compound questions about one authorized FHIR encounter.

Selection operates on opaque row numbers. Only code renders the original fields.
The plan has one entry per user request even when sources overlap.
"""
from dataclasses import dataclass
import re

from ...contracts import digest
from ..clinical import ask_context, request_guard
from . import fhir_ed_episode as ed, fhir_visit_evidence as visit

OP='fhir_request_plan'
AUTHORITY={'lab':'Observation','exam':'Observation','vital':'Observation','report':'DiagnosticReport',
           'note':'DocumentReference','administration':'MedicationAdministration','service':'ServiceRequest',
           'prescription':'MedicationRequest','immunization':'Immunization','encounter':'Encounter'}
HINTS={
 'administration':r'\b(?:administrations?|mar|administered)\b',
 'prescription':r'\b(?:prescriptions?|discharge medication orders?)\b',
 'service':r'\b(?:orders?|referrals?)\b',
 'immunization':r'\b(?:vaccin\w*|immuni[sz]\w*)\b',
 'vital':r'\b(?:vitals?|blood pressure|bmi|weight|height|pulse|measurements?)\b',
 'lab':r'\b(?:labs?|results?|laboratory|tests?|pcr)\b',
 'report':r'\b(?:report|films?|imaging|radiology|scan|x.ray|radiographs?)\b',
 'exam':r'\b(?:examination|exam)\b',
 'note':r'\b(?:notes?|consult|plan|sheet|instructions?|narrative|summary)\b',
 'encounter':r'\bencounter\b',
}
# Earlier specialized workflows retain priority for multi-encounter and event lifecycles.
SPECIAL=re.compile(ed.TIMELINE+r'|\b(?:handoff|cohort|earliest|latest|previous visits?|across|last year|'
                   r'claims?|transfers?(?! of care| of \w+ care)|admissions?|admitted|disposition|replacement|as of|cutoff|denominator)\b',re.I)


def requests(question):
    items=request_guard.parts(question)
    if not items or len(items)>10 or visit.NO_ROUTE.search(question) or SPECIAL.search(question):
        return []
    if len(items)==1:
        from . import note_proof
        spec=note_proof.compile_parts(items,' '.join(citation_hint(question)))[0]
        if spec.relation=='reported_use' and spec.qualifier in ('current','prior'):
            return items
        if not spec.relation or not re.search(HINTS['note'],question,re.I):return []
    if not (visit.CLINICAL_READ.search(question) or re.search(r'\b(?:cite|chart|discharge|medications?|orders?)\b',question,re.I)):
        return []
    return items


def citation_hint(question):
    return request_guard.split_citations(question)[1]


# A DocumentReference can be a clinician assessment, instructions, or another
# note entirely. Count the requested roles independently of the document count.
NOTE_ROLES = {
    'provider note': r'\b(?:provider|clinician|physician|doctor)(?:[\x27’]s)?\s+(?:notes?|assessment)\b',
    'discharge instructions': r'\b(?:discharge (?:instructions?|sheet|paperwork)|after[ -]visit summary)\b',
    'procedure note': r'\bprocedure notes?\b',
    'triage': r'\btriage notes?\b',
    'consult': r'\bconsult(?:ation)?(?: note)?\b',
    'results review': r'\bresults? review (?:note|message)\b',
}


def missing_note_roles(hint, selected):
    labels=[c.label for c in selected if c.kind=='note']
    return ['requested '+role for role,pattern in NOTE_ROLES.items()
            if re.search(pattern,hint,re.I) and not any(label.lower()==role or re.search(pattern,label,re.I) for label in labels)]


@dataclass
class Candidate:
    kind:str
    row:object
    line:str
    evidence:list
    label:str
    focus:bool=False

    def reference(self):
        return self.evidence[0][-1]


def structured(rows):
    items=[]
    for row in rows:
        b=row.body
        ref=visit.record_ref(row)
        name=visit.label(row)
        time=ed.clock(row.event) if row.event else ''
        def add(kind,line,keys,label=name):
            if not ref.startswith(AUTHORITY[kind]+'/'):
                return
            evidence=[(row,key,b[key],ref) for key in keys if b.get(key) is not None and b.get(key)!='']
            if evidence:
                items.append(Candidate(kind,row,line,evidence,label))
        if row.stream=='vitals':
            for k,o in (b.get('source_vital_observations') or {}).items():
                if o.get('status') not in ed.FINAL or o.get('value') is None or not o.get('id','').startswith('Observation/') or not o.get('field'):
                    continue
                label=k.replace('_',' ')
                line=f"{label} {o['value']} {o.get('unit') or ''} at {time}"
                items.append(Candidate('vital',row,line,[(row,o['field'],o['value'],o['id'])],label))
        elif row.stream=='labs' and row.status in ed.FINAL and b.get('value') is not None:
            kind='exam' if re.search(r'\bexam(?:ination)?\b',name,re.I) else 'lab'
            add(kind,f"{name} at {time} — {b['value']} {b.get('unit') or ''}".strip(),['value','unit'])
        elif row.stream=='service_requests' and row.status:
            add('service',f'{name} — order status {row.status}', ['source_fhir_status'])
        elif row.stream=='diagnostic_test_reports' and row.status in ed.FINAL and b.get('conclusion'):
            add('report',f"{name} ({row.status}) — {b['conclusion']}", ['source_fhir_status','conclusion'])
        elif row.stream=='medication_administrations' and row.status=='completed':
            dose=' '.join(str(b[k]) for k in ('dose','dose_unit','route') if b.get(k) is not None)
            add('administration',f'{name} — administered {dose} at {time}',
                ['source_fhir_status','dose','dose_unit','route','source_fhir_event_time'])
        elif row.stream=='medication_orders' and b.get('order_status') not in ed.EXCLUDED:
            add('prescription',f"{name} — prescription ({b.get('order_status')}) {b.get('directions_text') or ''}",
                ['order_status','directions_text'])
        elif row.stream=='immunizations' and row.status:
            add('immunization',f'{name} — {row.status} on {row.day}', ['source_fhir_status','source_fhir_event_time'])
        elif row.stream=='encounters':
            add('encounter',f"Encounter {row.day} — {row.status} {b.get('source_fhir_disposition_text') or ''}",
                ['source_fhir_status','source_fhir_disposition_text'])
    return items


def note_role(row):
    text=row.body.get('text','')
    kind=str(row.body.get('note_type',''))
    if kind=='69730-0' or re.match(r'What (?:you|happened)|Your visit',text,re.I):return 'discharge instructions'
    if kind=='28570-0' or re.match(r'Procedure\b',text,re.I):return 'procedure note'
    if kind=='11488-4':return 'consult'
    if kind=='34746-8':return 'nursing discharge'
    if kind=='54094-8' or text.lower().startswith('triage'):return 'triage'
    if re.search('review',kind,re.I):return 'results review'
    if kind=='34111-5' or text.lower().startswith('chief complaint'):return 'provider note'
    return row.heading[:60]


def terms(text):
    return ed.terms(text)-set('what when how which who was where why their patient tests called given actually during clinic clinical much give shows had first last'.split())


def passages(result,rows,pending,hint):
    from . import local_evidence as local
    query='? '.join(pending)
    notes=visit.signed_notes(rows)
    def score(note):
        role=note_role(note)
        return (len(terms(role)&terms(hint+' '+query))*4+
                len(terms(note.heading)&terms(query))+
                int(role in ('consult','procedure note','discharge instructions','results review')))
    ranked=sorted(notes,key=score,reverse=True)
    out=[]
    for pos,note in enumerate(ranked[:4]):
        text=note.body.get('text') or ''
        if not note.ref.startswith('DocumentReference/') or not text or len(text)>20000:continue
        role=note_role(note)
        spans=[s.strip() for s in re.split(r'\n+|(?<=[.!?])\s+(?=[A-Z0-9])',text) if 8<=len(s.strip())<=700]
        preferred=visit.extract_note(query,note,result.steps) if pos==0 and not local.enabled() else []
        def relevant(span):
            val=3*len(terms(span)&terms(query))+2*int(any(span in s or s in span for s in preferred))
            if re.search(r'\b(when|how soon|return|how long|follow.up|due|what age)\b',query,re.I):
                val+=4*bool(re.search(r'\b(?:weeks?|months?|days?|hours?|tomorrow|next|tonight|before|within|minutes?|years?|sooner|return|follow.up)\b',span,re.I))
            if local.enabled():
                val+=max(local.relevance(part,span) for part in pending)
            return val
        pool=sorted(dict.fromkeys(spans),key=relevant,reverse=True)
        take=pool[:28 if pos==0 else 16]
        if role=='procedure note':take=pool[:16]
        for s in take:
            if s not in text:continue
            item=Candidate('note',note,f'“{s}”',[(note,'text',s,note.ref)],role,s in preferred)
            out.append((score(note)+relevant(s),item))
    return [c for _,c in sorted(out,key=lambda z:z[0],reverse=True)]


# The source vocabulary is discovered per encounter. Aliases normalize common short forms.
ALIASES={'ck':'creatine kinase','esr':'erythrocyte sedimentation rate','crp':'c-reactive protein',
         'hgb':'hemoglobin','wbc':'white blood','plt':'platelets','na':'sodium','k':'potassium',
         'covid':'sars-cov-2','flu':'influenza','chickenpox':'varicella','bp':'blood pressure',
         'spo2':'oxygen saturation','hr':'heart rate','hba1c':'a1c','tsh':'tsh','bmi':'bmi'}
def expanded(s):
    return re.sub(r'\b(?:'+ '|'.join(ALIASES)+r')\b',lambda m:ALIASES[m[0]],s.lower())


def definite(part,items,hint):
    """Only settle a local slot when every matching measurement is unambiguous."""
    q=expanded(part)
    words=terms(q)
    def hits(kind):
        return [i for i,c in enumerate(items) if c.kind==kind and
                (terms(expanded(c.label)) - {'tablet','injection','panel','body','level','oral','blood','test','mg','ml','sodiumchloride'}) & words]
    if re.search(r'\b(?:note|review|documented in|consult|plan|prescribed|explained|said|follow.up|at home|ordered|next dose|why|compared with)\b',q):
        return []
    if re.search(r'\b(?:administered|given|receive[d]?|get|give|dose|got)\b',q) and not re.search('vaccin|immuniz',q):
        ids=hits('administration')
        if len(ids)==1 and not re.search(r'\b(?:other|both|all|drip|infusion and|and how|and which)\b',q):
            b=items[ids[0]].row.body
            if all(b.get(k)!=None for k in ('dose','dose_unit','route','source_fhir_event_time')):
                return ids
        return []
    if re.search(r'\b(?:x.ray|films?|radiographs?|scan|ultrasound|radiology|imaging|mri|ct)\b',q):
        ids=[i for i,c in enumerate(items)if c.kind=='report']
        if len(ids)==1 and (terms(q)&terms(items[ids[0]].label)):
            return ids
        return []
    if re.search(r'\b(?:exam|examination)\b',q):
        ids=[i for i,c in enumerate(items)if c.kind=='exam']
        if len(ids)==1 and words & terms(items[ids[0]].line)-{'exam','examination','focused'}:
            return ids
    for kind in ('lab','vital','immunization'):
        if not re.search(HINTS[kind],hint,re.I) and not (kind=='vital' and 'observation' in hint):continue
        ids=hits(kind)
        if not ids:continue
        if re.search(r'\band\b|, [a-z0-9]+,',q) or re.search(r'\b(?:before|after|first|last|initial|repeat|change|trend|two|both|sequence|latest)\b',q):
            return []
        if kind=='vital' and 'blood pressure' in q and len(ids)==2 and all('pressure' in items[i].label for i in ids):
            return ids
        if len(ids)==1 and not re.search(r'\b(?:how soon|when|who|why|timing|where|return|which|or)\b',q):
            return ids
    return []


def expected(hint):
    """Absolute authority and multiplicity from explicit requests, independent of returned rows."""
    kinds=set()
    for kind,pattern in HINTS.items():
        if re.search(pattern,hint,re.I):kinds.add(kind)
    if ('lab' in kinds and re.search(r'(?:results? review|test orders?)',hint,re.I)
            and not re.search(r'\b(?:lab|result)\b.*\band\b',hint,re.I)):
        kinds.discard('lab')
    if 'prescription' in kinds:kinds.discard('service')
    return kinds


def display(item):
    return (item.label+' — ' if item.kind=='note' else '')+item.line


def packet(items,query,allowed):
    """Compact the input, keeping whole, original candidates and local row numbers."""
    keys=terms(expanded(query))
    scores=[]
    for n,c in enumerate(items):
        lexical=len(keys & terms(expanded(c.label+' '+c.line[:95])))
        weight=10*int(c.kind in allowed)+3*min(lexical,4)+int(c.focus)
        if c.kind=='note' and 'note' not in allowed and allowed:weight-=4
        if c.kind=='lab' and len(c.line)>240 and not lexical:continue
        scores.append((-weight,n))
    cost=0
    result={}
    for _,i in sorted(scores):
        c=items[i]
        row=c.kind+' '+display(c)
        size=len(row.encode())+20
        if cost+size>11600:continue
        result[str(i+1)]=row
        cost+=size
    return result


def obligations(part,selected):
    """Independent negative checks on lists, serial results and field qualifiers."""
    q=expanded(part)
    if not selected:return ['support']
    kinds={c.kind for c in selected}
    content=' '.join(expanded(c.line) for c in selected)
    gaps=[]
    from .note_proof import asks_dimension
    if not asks_dimension(q) and re.search(r'^(?:how soon|when(?! should i call)|at what age|how long|what time)\b|\bat what time\b',q) and not re.search(
            r'\b(?:\d{1,4}[-:/]\d+|tomorrow|tonight|today|until|while|once|as long as|immediate\w*|next|before|after|hours?|days?|weeks?|months?|years?|minutes?|annually|daily)\b',content):
        gaps.append('timing')
    if 'lab' in kinds:
        # Check named analytes even when the index itself is missing a row.
        from .fhir_request import ANALYTE
        names=set(ANALYTE.findall(q)) | {label for label in ALIASES.values() if len(label)>2 and
            re.search(r'\b'+re.escape(label)+r'\b',q)}
        for name in names:
            if name in ('blood pressure','heart rate','oxygen saturation','varicella','bmi'):continue
            if not any(name in expanded(c.label) for c in selected if c.kind=='lab'):
                gaps.append('missing '+name)
    if 'lab' in kinds and re.search(r'\b(?:repeat|recheck|change|both|sequence|serial|two)\b',q):
        lab=[c for c in selected if c.kind=='lab']
        if len({c.reference()for c in lab})<2:gaps.append('repeat measurement')
        if re.search(r'\b(?:change|sequence|repeat|serial)\b',q):
            if any(not c.row.event for c in lab) or len({c.row.event for c in lab})!=len(lab):
                gaps.append('distinct event times')
    if 'administration' in kinds:
        for c in selected:
            if c.kind!='administration':continue
            for name,rx in [('route',r'\broute\b'),('dose',r'\b(?:dose|how much)\b'),('dose_unit',r'\b(?:dose|how much)\b'),
                            ('source_fhir_event_time',r'\b(?:time|when|how soon)\b')]:
                if re.search(rx,q) and c.row.body.get(name) is None:gaps.append(name)
    if 'prescription' in kinds and re.search(r'\b(?:duration|days|how long|directions|dose)\b',q):
        if not any(c.kind=='prescription' and c.row.body.get('directions_text') for c in selected):gaps.append('prescription directions')
    return gaps


def compose(result,rows,parts,workspace_path,retrieval,allow_hosted):
    hint=' '.join(citation_hint(result.question)).lower()
    from . import note_proof
    specs=note_proof.compile_parts(parts,hint)
    # Independent of what the SQL and reader routes eventually return.
    ask_context.remember('requested_parts',dict(operation=OP,parts=parts,scope=result.scope,
                         note_requirements=note_proof.describe(specs)),cohort=[result.patient])
    required=expected(hint)
    if retrieval and retrieval.get('reviewed_projection'):
        result.steps.append(dict(component='source_projection',operation='compound_fhir',
                                 status='bound',kinds=retrieval['kinds'],paid_calls=0))
    items=structured(rows)
    picked={i:definite(p,items,hint) for i,p in enumerate(parts)}
    # A direct hit must support the whole requested set, not only the first
    # name or a secondary mention in a different source type.
    for i,ids in picked.items():
        if ids and ((required and any(items[j].kind not in required for j in ids))
                    or obligations(parts[i],[items[j] for j in ids])):
            picked[i]=[]
    # Resolve ordinary structured comparisons locally. Preserve every item in a list.
    for idx,p in enumerate(parts):
        q=expanded(p)
        if picked[idx] or 'lab' not in required or re.search(r'\b(?:administered|received|given|prescribed|ordered)\b',q):
            continue
        matches=[n for n,c in enumerate(items) if c.kind=='lab' and
                 re.search(r'\b'+re.escape(c.label.lower())+r'\b',q)]
        if len(matches)==2:
            first,last=(items[n] for n in matches)
            same=first.label==last.label
            if same and first.row.event and last.row.event and first.row.event!=last.row.event and re.search(
                    r'\b(?:initial|repeat|change|recheck|trend|two|serial)\b',q):
                picked[idx]=matches
            elif not same and q.count(' and ')==1 and not re.search(r'\b(?:three|repeat|other|all)\b',q):
                picked[idx]=matches
    from . import local_evidence as local
    if local.enabled():
        local.bind_structured(parts,items,required,picked,result.steps)
    def supported(i,ids):
        selected=[items[n] for n in ids]
        if not specs[i].active:return True
        if not selected or any(c.kind!='note' for c in selected):return False
        return not note_proof.issues(specs[i],[(c.row,c.evidence[0][2]) for c in selected])

    # Search the complete authorized note before truncation or row ranking.
    blocked={}
    bound=[]
    for i,spec in enumerate(specs):
        if not spec.active:continue
        if not supported(i,picked[i]):picked[i]=[]
        if not spec.relation:continue
        candidates=list(note_proof.witnesses(spec,rows))
        if not candidates:
            blocked[i]='no evidence for '+spec.relation
            continue
        if len(candidates)>1 and spec.relation in note_proof.SINGLE:
            blocked[i]='ambiguous '+spec.relation
            continue
        ids=[]
        for note,span in candidates:
            ids.append(len(items))
            items.append(Candidate('note',note,'“'+span+'”',[(note,'text',span,note.ref)],note_role(note)))
        if len(ids)==1 and not obligations(parts[i],[items[ids[0]]]):
            picked[i]=ids
            bound.append(i)
    if bound or blocked:
        result.steps.append(dict(component='note_proof',operation='source_constraints',
                                 status='checked',parts=bound,unresolved=sorted(blocked),paid_calls=0))
    pending={str(i):p for i,p in enumerate(parts) if not picked[i] and i not in blocked}
    if pending and 'note' in required and len(visit.signed_notes(rows))==1:
        note=visit.signed_notes(rows)[0]
        lines=[s.strip() for s in (note.body.get('text') or '').splitlines() if len(s.strip())>=10]
        if len(lines)==1 and len(lines[0])<350 and note.ref.startswith('DocumentReference/'):
            for k,p in list(pending.items()):
                if not specs[int(k)].active and terms(p)&terms(lines[0]) and not re.search(r'\b(?:test|result|ordered|given|level)\b',p,re.I):
                    result.steps.append(dict(component='original_note_evidence',status='verified_excerpt'))
                    picked[int(k)]=[len(items)]
                    items.append(Candidate('note',note,'“'+lines[0]+'”',[(note,'text',lines[0],note.ref)],note_role(note)))
                    del pending[k]
    unknown=set()
    local_rows={}
    if pending:
        if 'note' in required or not required or re.search(r'\b(?:follow.up|note|instructions|planned|consult|advice|advised)\b',result.question,re.I):
            items+=passages(result,rows,list(pending.values()),hint)
        proposals=local.choose(pending,items,hint,required,result.steps)
        local_rows={k:v for k,v in proposals.items() if supported(int(k),v)}
        # If the selected set would omit an explicit primary source, let
        # fallback resolve the affected part before the final contract check.
        if local_rows:
            local.enforce_roles(local_rows,picked,items,required,hint,parts)
        if local_rows:
            result.steps.append(dict(component='local_selection',operation='pre_escalation',
                                     status='retained',parts=sorted(local_rows),paid_calls=0))
        for key,ids in local_rows.items():
            picked[int(key)]=ids
            del pending[key]
    if pending:
        table=packet(items,' '.join(pending.values()),required)
        queries={k:v+'?' for k,v in pending.items()}
        # Source roles are constraints on this part, not global suggestions.
        for k in queries:
            spec=specs[int(k)]
            if spec.role:queries[k]+=' Use only the '+spec.role+'.'
        if local.enabled():
            queries=local.guidance(queries,hint,required)
            if len(pending)<len(parts):
                # Resolve pronouns and shared time anchors without asking the
                # provider to redo parts already discharged by local evidence.
                table['question context only']=result.question
        if hint:
            table['source preferences']=hint
        chosen,state=request_guard.select_missing(queries,table) if allow_hosted and table else ({},'not_permitted')
        result.steps.append(dict(component='evidence_selector',status=state,parts=list(pending),
                                 candidates=len(table)))
        for key,p in pending.items():
            values=chosen.get(key)
            if (not isinstance(values,list) or not values or len(values)>12 or
                    any(type(n)!=int or (n!=0 and str(n)not in table) for n in values)):
                values=[0]
            idx=int(key)
            if 0 in values:unknown.add(idx)
            picked[idx]=list(dict.fromkeys(n-1 for n in values if n))
            if not picked[idx]:
                picked[idx]=[i for i,c in enumerate(items) if c.kind=='lab' and
                             re.search(r'\b'+re.escape(c.label.lower())+r'\b',expanded(p))]
    if local.enabled():
        local.complete_links(parts,items,picked,required)
    # Refuse an apparently complete answer if it lost an independently requested
    # record or if a recognized lab in a list was silently omitted.
    # Recheck every route, including any nomination made by a hosted reader.
    # A wrong excerpt must not survive as a seemingly useful partial answer.
    for i,ids in picked.items():
        if i in blocked or not supported(i,ids):
            picked[i]=[]
            blocked.setdefault(i,'missing '+(specs[i].role or specs[i].relation))
    all_rows={i for ids in picked.values() for i in ids}
    gaps={k:[] for k in picked}
    for i,reason in blocked.items():gaps[i].append(reason)
    for missing in missing_note_roles(hint,[items[n] for n in all_rows]):
        target=next((i for i,s in enumerate(specs) if 'requested '+s.role==missing),0)
        gaps[target].append(missing)
    for kind in required:
        minimum=2 if re.search(r'\b(?:both|two)\s+(?:actual\s+)?(?:'+HINTS[kind]+')',hint,re.I) else 1
        if len({items[n].reference()for n in all_rows if items[n].kind==kind})<minimum:
            gaps[0].append('requested '+kind+' source')
    for idx,part in enumerate(parts):
        if idx in unknown:gaps[idx].append('unresolved evidence')
        selected=[items[i] for i in picked[idx]]
        gaps[idx].extend(obligations(part,selected))
        if 'lab' in required and re.search(r'\b(?:results?|labs?|levels?|and|tests?)\b',part,re.I):
            for c in items:
                if c.kind!='lab' or len(c.label)<2:continue
                if re.search(r'\b'+re.escape(expanded(c.label))+r'\b',expanded(part)) and not any(
                        a.kind=='lab' and a.label==c.label for a in selected):
                    gaps[idx].append('missing result for '+c.label)
    scope=result.scope
    requests=[]
    checklist=[]
    numbers={}
    for idx,part in enumerate(parts):
        selected=[items[i] for i in picked[idx]]
        if selected and specs[idx].relation=='listed_stage':
            values=set(re.findall(r'\bstage\s+([a-z0-9]+)',selected[0].line,re.I))
            if len(values)>1:
                result.lines.append('The diagnosis list contains multiple stages. It does not establish a single current stage.')
        if selected and all(c.kind in ('lab','administration','vital')and c.row.event for c in selected):
            selected.sort(key=lambda c:c.row.event)
        for kind in dict.fromkeys([c.kind for c in selected]or ['note']):
            subset=[c for c in selected if c.kind==kind]
            need=dict(id=kind+'_'+str(idx),part=idx,request=part,concept=kind,
                      resource_type=AUTHORITY[kind],minimum_sources=max(1,len({c.reference()for c in subset})))
            need['note_requirement']=specs[idx].describe()
            requests.append(need)
            sources=[]
            for candidate in subset:
                key=(candidate.reference(),candidate.line)
                if key not in numbers:
                    start=len(result.sources)
                    result.add(display(candidate),*candidate.evidence)
                    numbers[key]=result.sources[start:]
                sources.extend(numbers[key])
            nums=[s['number'] for s in sources]
            findings=[f for f in result.findings if set(f['citations'])&set(nums)]
            checklist.append(dict(**need,status='unresolved' if gaps[idx] else 'resolved',
                missing=gaps[idx],citation_numbers=nums,evidence_ids=sorted({s['record_id']for s in sources}),
                source_ids=sorted({s['source_id'] for s in sources}),citation_digest=digest(sources),
                finding_digest=digest(findings)))
        if gaps[idx]:
            result.unknown('Unresolved — '+part+' ('+', '.join(dict.fromkeys(gaps[idx]))+').')
    ask_context.remember('source_requirements',{'operation':OP,'scope':scope,'items':requests},cohort=[result.patient])
    ask_context.evidence_checklist(OP,scope,checklist,cohort=[result.patient],required=[n['id']for n in requests])
    out=result.deliver(workspace_path)
    out['planner_receipt']['request_plan']=checklist
    # A model decision cannot train the next request or become a native recipe.
    if not pending and not local_rows and not any(gaps.values()) and retrieval:
        out['planner_receipt']['fhir_retrieval']=retrieval
    if pending or local_rows:
        out['planner_receipt']['selection_requires_review']=True
    return out
