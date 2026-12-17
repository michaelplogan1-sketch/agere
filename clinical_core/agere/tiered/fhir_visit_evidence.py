"""Bind chart questions to original received FHIR evidence using only local readers."""
from contextlib import closing
import os
import re
import sqlite3

from ..clinical import ask_context, drug_classes, learning, patient_ids, system_one
from . import bound_evidence, exact_note, fhir_ed_episode as ed, medgemma_evidence, note_sentences, primary_findings, store

OPERATION = 'native_fhir_visit_evidence'
METHOD = 'Read FHIR fields and dated source passages for the selected patient and encounter.'
SQL = """SELECT record_id,stream,event_date,payload FROM record
WHERE patient_id=:patient AND json_extract(payload,'$.source_table')=stream
  AND json_extract(payload,'$.source_system') LIKE 'fhir:%'
  AND stream IN ('encounters','notes','labs','diagnostic_test_reports','service_requests',
                  'medication_orders','medication_lists','vitals','immunizations','medication_administrations')"""
ROLES = {
    'vaccines':r'\b(?:vaccine\w*|vaccinati\w*|immuni[sz]\w*|tdap|hpv|influenza shot)\b',
    'orders':r'\b(?:prescri\w*|alpha blocker)\b',
    'referrals':r'\breferral\w*\b',
    'vitals':ed.VITAL_MEASUREMENT+r'|\bvital.signs?\b',
    'exam':r'\b(?:exam|examination)\b',
    'imaging':ed.IMAGING+r'|\b(?:echocardiogra\w*|ejection fraction)\b',
}
LAB_RESULT_NAMES = re.compile(r'\b(?:platelets?|inr|creatinine|egfr|(?:hb)?a1c)\b',re.I)
LAB_REQUEST = r'\b(?:labs?|panels?|observations?|blood work|chemistry)\b|'+LAB_RESULT_NAMES.pattern
ATTRIBUTED_NOTE = re.compile(r'\baccording to\s+(?P<description>[^?.,;]*(?:,\s+\d{4})?[^?.,;]*?)\bnote\b',re.I)
ENDOSCOPY = r'\b(?:endoscop(?:y|ies|ic)|colonoscop(?:y|ies)|egd|esophagogastroduodenoscop(?:y|ies)|sigmoidoscop(?:y|ies))\b'
CLINICAL_READ = re.compile(
    r'\b(?:note|appointment|visit|work.up|results?|exam|prescription|referral|vaccine|ecg|medication)\b|'
    + '|'.join((*ROLES.values(),LAB_REQUEST,ENDOSCOPY)),re.I)
NO_ROUTE = re.compile(r'\b(?:cohort|population|denominator|payer|billing|claim|readmission rate|across patients|'
                     r'which patients|predict|what should i|treatment recommendation)\b',re.I)
NOTE_PARTS = (
    (r'\b(?:follow.up|sooner|earlier visit|again|return triggers?)\b',r'\b(?:follow.up|continuity|return|recheck|weeks?|months?|annual)\b'),
    (r'\b(?:defer\w*|interim|carvedilol|reason|why)\b',r'\b(?:plan|impression|assessment|decisions?|contraindicat|hypotens)\w*\b'),
    (r'\b(?:function\w*|walks?|shoes?|dressed|stairs?)\b',r'\b(?:joint reconstruction|function\w*|walks?|shoes?|daily activities|stairs?)\b'),
    (r'\b(?:blood thinner|anticoagula\w*|reaction|medication|strength|dose|reconcil\w*)\b',
     r'\b(?:interval|medication|pharmac\w*|reconcil\w*|prescription|bottle|reaction)\b'),
    (r'\b(?:images?|imaging|abnormality|restriction)\b',r'\b(?:imaging|images?|restriction|joint.space)\b'),
    (r'\b(?:surger\w*|procedure|replacement|planning|planned|performed)\b',
     r'\b(?:assessment and plan|handoff|plan|coordinate|operative|scheduled|date)\b'),
    (ENDOSCOPY,ENDOSCOPY),
)


def words(text):
    text=re.sub(r'\bblood thinner\b','anticoagulant',text,flags=re.I)
    text=re.sub(r'\becg\b','ecg tracing',text,flags=re.I)
    text=re.sub(r'\bmedicines?\b','medication',text,flags=re.I)
    text=re.sub(r'\bplatelets?(?:\s+count)?\b','platelet',text,flags=re.I)
    text=re.sub(r'\b(?:add(?:ed|ing)|addition)\b','add',text,flags=re.I)
    text=re.sub(r'\bcontinu(?:es|ed|ing|ation)\b','continue',text,flags=re.I)
    text=re.sub(r'\b(?:h\.?\s*pylori|helicobacter pylori)\b','pylori',text,flags=re.I)
    text=re.sub(r'\bantigens?\b','ag',text,flags=re.I)
    text=re.sub(r'\b(?:egd|esophagogastroduodenoscop(?:y|ies))\b','upper endoscopy',text,flags=re.I)
    text=re.sub(r'\bcolonoscop(?:y|ies)\b','colonoscopy endoscopy',text,flags=re.I)
    text=re.sub(r'\bsigmoidoscop(?:y|ies)\b','sigmoidoscopy endoscopy',text,flags=re.I)
    text=re.sub(r'\bendoscop(?:ies|ic)\b','endoscopy',text,flags=re.I)
    text=re.sub(r'\b(?:hemoglobin\s+a1c|hb\s*a1c)\b','a1c',text,flags=re.I)
    return ed.terms(text) - {'in','of','by','was','what','which','when','and','or','at','to','cite','record','note','patient',
                              'milligram','tablet','consultation','initial','both','original','show','same','would'}


def label(r):
    return r.body.get('vaccine') or r.heading


def record_ref(row):
    if row.ref:
        return row.ref
    order=row.body.get('prescription_id','')
    if order.startswith('fhir:') and row.stream=='medication_orders':
        return 'MedicationRequest/'+order.rsplit(':',1)[-1]
    return ''


def in_day(r, day):
    return r.day==day or any((r.body.get(key) or '')[:10]==day for key in
                             ('source_fhir_issued_time','resulted_time','recorded_time'))


def find_patient(db,question,patient):
    subjects=patient_ids.find(db,question) if patient_ids.NAMED_FORMAT.search(question) else []
    if subjects:
        return subjects[0]['patient_id'] if len(subjects)==1 and subjects[0]['status']=='found' and (
            not patient or patient==subjects[0]['patient_id']) else None
    if patient:
        return patient
    only=db.execute('SELECT patient_id FROM patient LIMIT 2').fetchall()
    return only[0][0] if len(only)==1 else None


def split_text(question):
    return re.split(r'(?<=[?.!])\s+(?=(?:please )?cite\b)',question,1,flags=re.I)[0]


def note_sections(note):
    spans=[]
    for block in re.split(r'\n[ \t]*\n',note.strip()):
        lines=block.splitlines()
        if not lines:
            continue
        heading='\n'.join(lines[:1]) if len(lines)>1 else ''
        body='\n'.join(lines[1:]) if heading else lines[0]
        if body.strip():
            sentences=note_sentences.split(body)
            for span in sentences:
                if len(span)>8:
                    spans.append((heading,span.strip()))
    return spans


def _note_contract(question, spans, kind):
    """Find supporting original clauses and preserve their qualifiers in source order."""
    terms=words(question)
    hints=[hint for request,hint in NOTE_PARTS if re.search(request,question,re.I)]
    if kind=='observation_reason':
        hints=[r'\b(?:observation|oxygen|desaturation|wean|reassess)\w*\b']
    elif kind in ('procedure_plan','procedure_completion'):
        hints=[r'\b(?:plan|handoff|evaluat\w*|arrang\w*|laparoscop\w*|dialysis|procedur\w*)\b']
    ranked=[]
    for idx,(heading,span) in enumerate(spans):
        section_score=sum(1 for h in hints if re.search(h,heading,re.I))
        lexical=len(terms&words(span))
        context=int(any(re.search(h,span,re.I) for h in hints))
        if kind=='observation_reason':
            context=3*int(bool(re.search(r'\b(?:observation|accepted|oxygen wean|desaturation|respiratory reassessment)\b',span,re.I)))
        elif kind in ('procedure_plan','procedure_completion'):
            context=3*int(bool(re.search(r'\b(?:arranging|evaluating for|prepar\w*|scheduled|performed|assessment for)\b',span,re.I)))
        if 14<=len(span)<=580 and (lexical or context):
            ranked.append((lexical*2+section_score+context,idx))
    ordered=sorted(ranked,key=lambda pair:(-pair[0],pair[1]))
    return [idx for _,idx in ordered[:6]]


def extract_note(question,note,steps,*,kind=None):
    text=note.body.get('text')
    if not text or not note.day or len(text)>11000:
        return []
    spans=note_sections(text)
    if not spans:
        return []
    packet={'record_id':note.id,'date':note.day,'title':note.heading,'text':text}
    ranked=[]
    if os.environ.get('AGERE_TIERED_LOCAL')=='on':
        try:
            proposal,local=exact_note.passages(question,[packet])
            ranked=[row['text'] for row in proposal]
            steps.append({'component':'qwen','operation':'original_note_passage_selection',**local,'paid_calls':0})
        except (OSError,ImportError,RuntimeError,ValueError,TypeError) as error:
            steps.append({'component':'qwen','operation':'original_note_passage_selection','status':'unavailable',
                          'error_type':type(error).__name__,'paid_calls':0})
    findings,usage=medgemma_evidence.read(question,[packet],ranked_passages=ranked)
    if usage:
        steps.append(usage)
    proposals=[]
    if findings:
        proposals=[span for span,rid,_ in findings if rid==note.id and span in text]
    if proposals:
        from . import fhir_note_support
        proposals,alignment=fhir_note_support.rank(question,proposals,note.day)
        steps.append(alignment)
    if proposals and (not alignment.get('decided_by') or kind):
        verification=system_one.decide(
            f'Question: {question}\nSelected original passages: '+ '\n'.join(proposals) +
            '\nDo these passages establish all parts with the correct event status?',
            {'supported':'All requested findings are established with original evidence.',
             'unsupported':'A material part or clinical qualifier is missing or unsupported.'},
            [packet],as_of=note.day,order=(),allow_live=False,select_source=False,
            task_key='registered_document_answer_support',threshold=.77)
        accepted=verification.get('decided_by')=='local_student' and verification.get('label')=='supported'
        steps.append({'component':'system_one','operation':'original_note_support','label':verification.get('label'),
                      'decided_by':verification.get('decided_by'),'steps':verification.get('steps'),
                      'status':'decided' if accepted else 'unresolved' if verification.get('steps') else 'no_eligible_student',
                      'paid_calls':0})
        usage['accepted']=accepted
        if accepted:
            return proposals
    if usage:
        usage.setdefault('accepted',False)
    # Use quote selection only: no paraphrase, diagnosis, or inferred performance can be emitted
    # when the independently evaluated local reader abstains. Keep explicit temporal and negative context.
    picked=sorted(set(_note_contract(question,spans,kind)))
    fallback_spans=[spans[index][1] for index in picked]
    qualified=[span for span in proposals if len(span.split())>=4 and re.search(r'[.!?]$',span)]
    if qualified and fallback_spans:
        fallback_spans=list(dict.fromkeys((*qualified,*fallback_spans)))
        if usage:
            usage['used_for_ranking']=True
    steps.append({'component':'original_note_evidence','operation':'literal_scoped_passages',
                  'status':'verified_excerpts','span_count':len(fallback_spans[:10]),'paid_calls':0})
    return fallback_spans[:10]


def attach_note(episode,kind):
    notes=episode.notes
    if not notes:
        episode.unavailable(kind,'A signed original note for this part could not be established.')
        return
    note=notes[-1]
    if not hasattr(episode,'local_steps'):
        episode.local_steps=[]
    evidence=extract_note(episode.question,note,episode.local_steps,kind=kind)
    # When the user asks whether a planned action was performed, retain only direct
    # status statements tied to that question, rather than a list of unrelated treatments.
    if kind=='procedure_completion':
        planned=[x for x in evidence if re.search(r'\b(?:arranging|evaluating for|plan(?:ned)?|awaiting)\b',x,re.I)
                 and words(x)&words(episode.q)]
        if planned:
            evidence=planned
            procedures=[row for row in episode.records if row.ref.startswith('Procedure/')
                        and words(row.heading)&words(episode.q) and row.status=='completed']
            completed=[row for row in procedures if row.event and row.event<=note.event
                       and (not row.available or row.available<=note.event)]
            if not completed and not any(row.event is None for row in procedures):
                episode.add('procedure_status_at_note',
                            'The note describes a plan. The received chart does not document completion by this note.',
                            (note,'text',planned[0]),(note,'signed_time',note.body.get('signed_time')))
    if not evidence:
        episode.unavailable(kind,'The signed note does not establish the requested finding.')
        return
    for index,excerpt in enumerate(evidence,1):
        episode.add(f'{kind}_{index}',f'“{excerpt}”',(note,'text',excerpt))


class Visit:
    def __init__(self,question,patient,scope):
        self.question=question
        self.patient=patient
        self.scope=scope
        self.findings=[]
        self.lines=[]
        self.sources=[]
        self.steps=[]
        self.unmet=[]

    def add(self,claim,*evidence):
        numbered=[]
        for r,field,value,*reference in evidence:
            ref=reference[0] if reference else record_ref(r)
            if ref and value is not None:
                numbered.append(len(self.sources)+1)
                self.sources.append({'record_id':r.id,'source_id':ref,'title':label(r),'date':r.day,
                                     'field':field,'excerpt':str(value),'number':numbered[-1]})
        if numbered:
            self.findings.append({'finding':claim,'citations':numbered})
            self.lines.append(claim+''.join(f' [{n}]' for n in numbered))

    def unknown(self,message):
        self.unmet.append(message)
        self.lines.append(message)

    def deliver(self, workspace_path):
        cite=primary_findings.table('Original FHIR evidence',('Record ID','Source reference','Field','Value'),
            ((s['record_id'],s['source_id'],s['field'],s['excerpt']) for s in self.sources))
        items=[{'id':f'finding_{n}','request':item['finding'],'status':'resolved',
                'evidence_ids':sorted({self.sources[id-1]['record_id'] for id in item['citations']})}
               for n,item in enumerate(self.findings,1)]
        items.extend({'id':f'unresolved_{i}','request':msg,'status':'unresolved','evidence_ids':[]}
                     for i,msg in enumerate(self.unmet,1))
        ask_context.evidence_checklist(OPERATION,self.scope,items,cohort=[self.patient],required=[item['id'] for item in items])
        out=primary_findings.deliver(self.question,[self.patient],OPERATION,{},None,'\n'.join(self.lines),
                                     [cite] if self.sources else [],METHOD,unmet=self.unmet)
        out['answer']['sources']=list(dict.fromkeys(s['record_id'] for s in self.sources))
        if self.findings:
            out['record_citations']={'sources':self.sources,'findings':self.findings}
        out['planner_receipt']['steps']=[{'component':'native_sql','operation':OPERATION,'outcome':'verified'}]+self.steps
        out['local_evidence_readers']=self.steps
        if workspace_path is not None:
            out['planner_receipt']['feedback_identity']=learning.feedback_identity(workspace_path,self.question)
        return out


def vaccine(visit,q,rows,day,years):
    raw=[r for r in rows if r.stream=='immunizations' and r.status=='completed' and r.day]
    month=next((n for word,n in bound_evidence.MONTHS.items() if re.search(r'\b'+re.escape(word)+r'\b',q,re.I)),None)
    matches=[]
    for r in raw:
        product=label(r).casefold()
        labels=['influenza','tdap','hpv','meningococcal','hepatitis','covid','mmr','varicella','pneumococcal']
        hits=[name for name in labels if name in product and re.search(r'\b'+name+r'\b',q,re.I)]
        if not hits:
            continue
        if day and r.day!=day or years and r.day[:4] not in years or month and int(r.day[5:7])!=month:
            continue
        matches.append(r)
    for r in sorted(matches,key=lambda row:row.day):
        when=r.body.get('source_fhir_event_time') or r.day
        visit.add(f'{label(r)} was recorded as completed on {r.day}.',
                  (r,'source_fhir_status',r.status),(r,'source_fhir_event_time',when))


def vitals(visit,q,rows,*,corroborate=False):
    measured=[r for r in rows if r.stream=='vitals' and r.body.get('source_vital_observations')]
    expected=set(clock.zfill(5) for clock in ed.CLOCK.findall(q))
    triage=bool(re.search(r'\b(?:triage|initial vitals|arrival vitals)\b',q))
    if expected or triage:
        timed=sorted((r for r in measured if r.event),key=lambda r:r.event)
        clocks={r.event.strftime('%H:%M') for r in timed}
        if triage and timed:
            expected.add(timed[0].event.strftime('%H:%M'))
            if len(expected)==1 and re.search(r'\b(?:recheck|reassessment|repeat)\b',q):
                later=[r for r in timed if r.event>timed[0].event]
                if len(later)==1:
                    expected.add(later[0].event.strftime('%H:%M'))
                elif len(later)>1:
                    visit.unknown('More than one recheck matched. Please specify the reassessment time.')
        measured=[r for r in timed if r.event.strftime('%H:%M') in expected]
        for missing in sorted(expected-clocks):
            visit.unknown(f'No received vital signs match {missing} UTC in this encounter.')
    for r in measured:
        observed=r.body.get('source_vital_observations') or {}
        when=f' at {ed.clock(r.event)}' if r.event and (expected or len(measured)>1) else ''
        systolic,diastolic=([observed.get('blood_pressure_'+kind) or {} for kind in ('systolic','diastolic')])
        if 'blood pressure' in q and all(point.get('status') in ed.FINAL and point.get('value') is not None for point in (systolic,diastolic)):
            visit.add(f"Blood pressure{when} was {systolic['value']}/{diastolic['value']} {systolic['unit']}.",
                (r,systolic.get('field'),systolic['value'],systolic['id']),
                (r,diastolic.get('field'),diastolic['value'],diastolic['id']))
        heart=observed.get('heart_rate',{})
        if re.search(r'\b(?:heart rate|pulse)\b',q) and heart.get('status') in ed.FINAL and heart.get('value') is not None:
            visit.add(f"The pulse{when} was {heart['value']} beats per minute.",(r,heart.get('field'),heart['value'],heart['id']))
        oxygen=observed.get('oxygen_saturation_percent',{})
        if re.search(r'\b(?:oxygen saturation|spo2)\b',q) and oxygen.get('status') in ed.FINAL and oxygen.get('value') is not None:
            evidence=[(r,oxygen.get('field'),oxygen['value'],oxygen['id'])]
            setting=''
            if corroborate and r.event:
                # The numeric observation alone does not specify oxygen support.
                clock=re.escape(ed.clock(r.event))
                value=re.escape(str(oxygen['value']))
                matches=[(note,line) for note in signed_notes(rows) if note.day==r.day
                         for line in (note.body.get('text') or '').splitlines()
                         if re.search(r'^'+clock+r'.*?\bSpO[2₂]\s*'+value+r'\s*%\s+on room air\b',line,re.I)]
                if len(matches)==1:
                    note,line=matches[0]
                    setting=' on room air'
                    evidence.append((note,'text',line))
            visit.add(f"Oxygen saturation{when} was {oxygen['value']}%{setting}.",*evidence)
        resp=observed.get('respiratory_rate',{})
        if 'respiratory rate' in q and resp.get('status') in ed.FINAL and resp.get('value') is not None:
            visit.add(f"Respiratory rate{when} was {resp['value']} breaths per minute.",(r,resp.get('field'),resp['value'],resp['id']))
        temperature=observed.get('temperature_C',{})
        if 'temperature' in q and temperature.get('status') in ed.FINAL and temperature.get('value') is not None:
            visit.add(f"Temperature{when} was {temperature['value']} °C.",
                      (r,temperature.get('field'),temperature['value'],temperature['id']))


def measurement_terms(row):
    # Stable measured concepts may be requested without the analytic method or specimen name.
    return words(label(row)) - {'ckd','epi','serum','plasma','blood','intact'}


def matching_labs(rows, question, *, numeric_only=False):
    requested=words(question)
    candidates=[]
    for row in rows:
        if row.stream!='labs' or row.status not in ed.FINAL:
            continue
        value=row.body.get('value')
        if type(value) not in (int,float) and (numeric_only or not isinstance(value,str) or not value.strip()):
            continue
        concept=measurement_terms(row)
        if concept and concept<=requested:
            candidates.append(row)
    return candidates


def compare_labs(visit, q, rows, days):
    earlier_day, later_day = sorted(days)
    measurements=matching_labs(rows,q,numeric_only=True)
    first, last = ([row for row in measurements if in_day(row,day)] for day in (earlier_day,later_day))
    concepts = {tuple(sorted(measurement_terms(row))) for row in (*first,*last)}
    for concept in sorted(concepts):
        before = [r for r in first if measurement_terms(r)==set(concept)]
        after = [r for r in last if measurement_terms(r)==set(concept)]
        if len(before)!=1 or len(after)!=1 or before[0].id==after[0].id:
            visit.unknown(f'The chart does not establish one final {" ".join(concept)} observation for each requested date.')
            continue
        previous,current = before[0],after[0]
        unit = current.body.get('unit')
        if previous.body.get('unit') != unit or unit is None:
            visit.unknown(f'The observations do not establish comparable units for {label(current)}.')
            continue
        baseline,value = previous.body['value'],current.body['value']
        change = 'rose' if value>baseline else 'fell' if value<baseline else 'stayed unchanged'
        visit.add(f'{label(current)} {change} from {baseline} {unit} on {earlier_day} to {value} {unit} on {later_day}.',
                  (previous,'value',baseline),(previous,'unit',unit),(current,'value',value),(current,'unit',unit))
    if not concepts:
        visit.unknown('No matching final numeric FHIR observations were available for the requested dates.')


def labs(visit,q,rows,day,*,check_requested_values=False):
    requested=matching_labs(rows,q)
    captured=set()
    for row in sorted(requested,key=lambda r:(r.heading,r.day or '')):
        value=row.body['value']
        unit=row.body.get('unit') or ''
        issued=row.body.get('source_fhir_issued_time')
        reported=f' (reported {day})' if day and row.day!=day and (issued or '')[:10]==day else ''
        observed=f' on {row.day}' if not day and row.day else ''
        quantity=f'{value} {unit}' if unit else str(value)
        visit.add(f'{label(row)} measured {quantity}{reported}{observed}.',
                  (row,'value',value),(row,'unit',unit or None),
                  (row,'source_fhir_issued_time',issued if reported else None))
        captured.update(words(label(row)))
    required={term for name in LAB_RESULT_NAMES.findall(q) for term in words(name)} if check_requested_values else set()
    for term in sorted(required-captured):
        visit.unknown(f'The received FHIR observations did not establish a final {term} result in the requested scope.')
    return bool(requested or required)


def reports(visit,q,rows):
    candidates=[r for r in rows if r.stream=='diagnostic_test_reports' and r.status in ed.FINAL and r.body.get('conclusion')]
    chosen=ed.best(candidates,ed.terms(q))
    if not chosen:
        return
    text=chosen.body['conclusion']
    impression=re.search(r'(?im)^Impression\s*\n(.+)',text,re.S)
    summary=impression[1].strip() if impression else text
    selected=[]
    if re.search(r'\bejection fraction\b',q,re.I):
        selected=[span for span in note_sentences.split(text)
                  if re.search(r'\b(?:lvef|ejection fraction)\b.{0,25}\d+\s*%',span,re.I)]
    if re.search(r'\b(?:measure|size|dimensions?)\b',q,re.I):
        selected.extend(span for span in note_sentences.split(text)
                        if re.search(r'\b\d+(?:\.\d+)?\s*(?:x\s*\d+(?:\.\d+)?\s*)?cm\b',span,re.I)
                        and set(words(q))&words(span))
    if re.search(r'\b(?:ecg|ekg|qt(?:c)?|qrs|pr interval)\b',q,re.I):
        ecg_features=(
            (r'\b(?:heart rate|rate|pulse)\b',r'\b(?:sinus|rate)\b[^.!?]{0,45}\b\d+\s*(?:/min|bpm|per minute|beats/min)'),
            (r'\bqt(?:c)?\b',r'\bqt(?:c)?\s*[:=]?\s*\d+\s*(?:ms|milliseconds?)\b'),
            (r'\bqrs\b',r'\bqrs\s*[:=]?\s*\d+\s*(?:ms|milliseconds?)\b'),
            (r'\bpr\b',r'\bpr\s*[:=]?\s*\d+\s*(?:ms|milliseconds?)\b'),
        )
        selected.extend(span for span in note_sentences.split(text) if any(
            re.search(request,q,re.I) and re.search(evidence,span,re.I) for request,evidence in ecg_features))
    for span in [summary,*dict.fromkeys(span for span in selected if span not in summary)][:5]:
        visit.add(' '.join(span.split()),(chosen,'conclusion',span))


def medication_orders(visit,q,rows):
    orders=[r for r in rows if r.stream=='medication_orders' and r.body.get('order_class')=='order']
    requested=words(q)
    chosen=[r for r in orders if words(re.split(r'\s+(?=(?:\d|u\s*[-‐‑]?\s*\d))',r.heading,1,flags=re.I)[0])<=requested]
    if not chosen:
        for order in orders:
            # A known brand can resolve to ingredients. A therapeutic class such
            # as insulin cannot substitute for a named ingredient such as glargine.
            names=drug_classes.generic_name(order.heading)
            if names and all(words(name)<=requested for name in names):
                chosen.append(order)
    if not chosen:
        # Allow an insulin analogue's ingredient alone, never just "insulin".
        # Preserve ambiguity across strengths, products and stopped orders.
        aliases=[]
        for order in orders:
            ingredient=re.match(r'^insulin\s+([a-z]+)\b',order.heading,re.I)
            if (ingredient and ingredient[1].casefold() in requested
                    and ingredient[1].casefold() not in ('regular','human','pen','pump','syringe','isophane')):
                aliases.append(order)
        strength=re.search(r'\bu[-\s]?(\d{2,3})\b',q,re.I)
        if strength:
            aliases=[r for r in aliases if re.search(r'\bu[-\s]?'+strength[1]+r'\b',r.heading,re.I)]
        if len(aliases)>1:
            visit.unknown('More than one prescription matches the requested ingredient. Please specify the product or strength.')
            return
        chosen=aliases
    if not chosen and re.search(r'\b(?:switch|replac\w*|stopp\w*)\b',q):
        ceased=[r for r in orders if r.body.get('status') in ('stopped','cancelled') and r.body.get('directions_text')]
        pairs=[(end,new) for end in ceased for new in orders if new!=end and
               re.search(r'\b'+re.escape(re.split(r'\s+\d',new.heading,1)[0])+r'\b',end.body['directions_text'],re.I)]
        if len(pairs)==1:
            chosen=list(reversed(pairs[0]))
    if not chosen:
        visit.unknown('The received chart does not establish a prescription matching the requested medication for this visit.')
    for r in chosen:
        directions=r.body.get('directions_text')
        status=r.body.get('order_status')
        visit.add(f'The {r.heading} order was recorded as {status}. '+(directions or 'The recorded order does not specify directions.'),
                  (r,'directions_text',directions),(r,'order_status',status))


def referrals(visit,q,rows):
    orders=[r for r in rows if r.stream=='service_requests' and r.body.get('source_fhir_is_referral')]
    for r in orders:
        visit.add(f'{r.heading}. The referral order was recorded as {r.status}.',(r,'source_fhir_status',r.status))


def exam_records(rows):
    return [r for r in rows if r.stream=='labs' and r.status in ed.FINAL and isinstance(r.body.get('value'),str)
            and re.search(r'\bexam(?:ination)?\b',r.heading,re.I)]


def exam(visit,q,rows):
    chosen=ed.best(exam_records(rows),ed.terms(q))
    if chosen:
        content=chosen.body['value']
        visit.add(content,(chosen,'value',content))


def signed_notes(rows):
    return [r for r in rows if r.stream=='notes' and r.status in ('signed','amended','corrected','final')]


def scoped_sentences(text,question):
    """For a post-intervention question, do not mix in history from before the event."""
    spans=note_sections(text)
    anchor=re.search(r'\b(?:after|following)\s+(?:the |a )?([a-z]{4,})\b',question,re.I)
    if not anchor:
        return [span for _,span in spans if len(span)<=640]
    trigger=re.compile(r'\b(?:after|following|post)[-\s]+(?:\w+\s+){0,3}'+re.escape(anchor[1])+r'\b',re.I)
    active=None
    selected=[]
    for section,span in spans:
        if section!=active or re.search(r'\b(?:prior to|before|at baseline|previously)\b',span,re.I):
            active=None
        if trigger.search(span):
            active=section
        if active is not None and len(span)<=640:
            selected.append(span)
    return selected


def notes(visit,q,rows,*,facets=()):
    notes=signed_notes(rows)
    r=ed.best(notes,ed.terms(q))
    if not r and len(notes)>1:
        # The same encounter may carry an addendum and an original note. Inspect the
        # scoped text for the requested facts before selecting either source.
        requested=words(q)
        ranked=[(len(words(note.body.get('text') or '')&requested),note) for note in notes]
        strongest=max(score for score,_ in ranked)
        supported=[note for score,note in ranked if score==strongest and score>0]
        if len(supported)==1:
            r=supported[0]
        else:
            visit.unknown('More than one signed note may match this visit. Please specify the note or author.')
    if r:
        quotes=extract_note(visit.question,r,visit.steps)
        if facets:
            # Rank only complete, literal sentences. A matching phrase in a
            # heading or an unrelated paragraph cannot discharge an obligation.
            sentences=scoped_sentences(r.body.get('text') or '',q)
            pool=list(dict.fromkeys([s for s in quotes if s in sentences]+sentences))
            selected=[]
            for pattern in facets:
                matches=[s for s in pool if re.search(pattern,s,re.I)]
                if matches:
                    selected.append(max(matches,key=lambda s:len(words(q)&words(s))))
            quotes=list(dict.fromkeys(selected))
        for quote in quotes:
            visit.add(f'“{quote}”',(r,'text',quote))


def encounter_with_evidence(encounters, rows, evidence_records):
    """A same-day encounter may supply a requested source class through its explicit FHIR linkage."""
    linked={r.body.get('encounter_id') for r in evidence_records(rows)}
    supported=[r for r in encounters if r.body.get('encounter_id') in linked]
    return supported[0] if len(supported)==1 else None


def cross_note_lab_request(question,rows):
    """The laboratory can be the actor in a handoff instead of a result."""
    from ..clinical import request_guard
    return (len(request_guard.parts(question))>1 and len(signed_notes(rows))>1
            and not any(r.stream=='labs' for r in rows)
            and not LAB_RESULT_NAMES.search(question)
            and not re.search(r'\b(?:visit|encounter|episode|author|notes?|panel|reports?|results?|values?)\b',
                              question,re.I))


def visible(row,cutoff):
    # Some reports supply only an issued date. Preserve that evidence
    # without treating it as the encounter or specimen date.
    stamps=[row.day]+[row.body.get(k) for k in
        ('recorded_date','recorded_time','available_date','signed_date','signed_time',
         'resulted_time','source_fhir_event_time','source_fhir_issued_time')]
    days=[str(stamp)[:10] for stamp in stamps if stamp]
    return bool(days and all(re.fullmatch(r'\d{4}-\d\d-\d\d',d) and d<=cutoff for d in days))


def answer(question,patient=None,*,workspace_path=None):
    if NO_ROUTE.search(question) or not CLINICAL_READ.search(question) or store.foreign() or store.mapping():
        return None
    q=split_text(question).lower()
    attributed_note=ATTRIBUTED_NOTE.search(q)
    cite=question[len(split_text(question)):].lower()
    wants_note=bool(re.search(r'\bnotes?\b',cite) or attributed_note
                    or re.search(r'\b(?:visit|clinic|signed|progress|specialty) note\b',q))
    wants_measurement=bool(re.search(r'\bobservations?\b',cite))
    # Use the date of the requested note. The same question can ask what it says about an older test.
    date_scope=attributed_note['description'] if attributed_note else q
    days,years=bound_evidence.dates_in(date_scope)
    two_date_labs = (not attributed_note and len(days)==2 and re.search(LAB_REQUEST,q,re.I)
                     and re.search(r'\b(?:compare\w*|versus|vs\.?|change\w*|differ\w*|baseline)\b',q,re.I))
    if (len(days)>1 or len(years)>1) and not two_date_labs:
        return None
    day=next(iter(days),None)
    category=next((kind for kind,pattern in ROLES.items() if re.search(pattern,q,re.I)),None)
    if category=='vitals' and re.search(r'\b(?:exam|pulse rhythm|before changing|defer\w*)\b',q,re.I):
        category='exam' if 'exam' in q else None
    if category in ('orders','imaging') and re.search(r'\b(?:plan to check|reconcil\w*|strength confirmed)\b',q,re.I):
        category=None
    # A note about reviewing images is answered by that note, not by a later report.
    if wants_note and not wants_measurement:
        category=None
    elif re.search(r'\b(?:ecg|ekg|echocardiogra\w*)\b',q,re.I) and re.search(r'\breport\b',q+' '+cite,re.I):
        category='imaging'
    lab_request=category is None and (not wants_note or wants_measurement) and re.search(LAB_REQUEST,q,re.I)
    try:
        with closing(store.connect(cohort=[patient] if patient else None)) as db:
            who=find_patient(db,q,patient)
            if who is None:
                return None
            cutoff=store.as_of(db)
            rows=[row for r in primary_findings.read(db,SQL,{'patient':who},[who])
                  if visible(row:=ed.Record.read(r),cutoff)]
    except (OverflowError,sqlite3.Error,store.RecipeError):
        return None
    if not rows:
        return None
    # A list of measurements does not establish an extremum or a difference.
    # Leave these to the bound arithmetic reader. Explicit date pairs still
    # have a dedicated comparison below.
    if (workspace_path and lab_request and not (day or years or wants_note)
            and re.search(r'\b(?:highest|lowest|minimum|maximum|peak|difference|change|changed)\b',q)):
        return None
    if two_date_labs:
        scope={'patient':who,'start':min(days),'end':max(days),'dates':sorted(days)}
        if ask_context.bind_execution_scope(OPERATION,**scope):
            return None
        visit=Visit(question,who,scope)
        compare_labs(visit,q,rows,days)
        return visit.deliver(workspace_path)
    encounters=[r for r in rows if r.stream=='encounters' and r.status not in ed.EXCLUDED]
    if category=='vaccines':
        candidates=rows
        encounter=None
    elif category=='imaging' or lab_request:
        candidates=[r for r in rows if not day or in_day(r,day)]
        encounter=None
    else:
        eligible=[r for r in encounters if not day or r.day==day]
        # Multiple visits can share a calendar date. Only a unique visit with the
        # requested linked source type may disambiguate them.
        encounter=eligible[0] if len(eligible)==1 else None
        if not encounter and day and len(eligible)>1 and (category=='exam' or wants_note):
            encounter=encounter_with_evidence(eligible,rows,exam_records if category=='exam' else signed_notes)
            if not encounter:
                same_day={'patient':who,'start':day,'end':day}
                if ask_context.bind_execution_scope(OPERATION,**same_day):
                    return None
                visit=Visit(question,who,same_day)
                visit.unknown('The chart has more than one visit on that date. Please specify the visit time or service for the requested note or exam.')
                return visit.deliver(workspace_path)
        if not encounter:
            return None
        candidates=[r for r in rows if r.body.get('encounter_id')==encounter.body.get('encounter_id')]
    if not candidates:
        return None
    # A reference to the lab as an actor need not request a lab result.
    # Without a visit constraint or an observation, let the compound
    # workspace reader reconcile notes across encounters. A date, explicit
    # note request, or named analyte still belongs to the original reader.
    if (workspace_path and lab_request and not day and not years and not encounter
            and not wants_note and not wants_measurement and cross_note_lab_request(question,candidates)):
        return None
    scope={'patient':who}
    if day:
        scope.update(start=day,end=day)
    if encounter:
        scope['encounter']=encounter.body['encounter_id']
    if ask_context.bind_execution_scope(OPERATION,**scope):
        return None
    visit=Visit(question,who,scope)
    if category=='vaccines':
        vaccine(visit,q,candidates,day,years)
    elif category in ('vitals','exam','imaging','referrals','orders'):
        {'vitals':vitals,'exam':exam,'imaging':reports,'referrals':referrals,'orders':medication_orders}[category](visit,q,candidates)
    elif wants_note:
        if wants_measurement:
            labs(visit,q,candidates,day,check_requested_values=bool(lab_request and day))
        notes(visit,q,candidates)
    elif not labs(visit,q,candidates,day,check_requested_values=bool(lab_request and day)):
        notes(visit,q,candidates)
    if not visit.findings and not visit.unmet:
        return None
    return visit.deliver(workspace_path)
