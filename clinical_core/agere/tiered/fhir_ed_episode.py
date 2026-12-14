"""Assemble one ED encounter from the received FHIR chart, with field-level citations."""
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import re
import sqlite3

from ..clinical import answer_release, ask_context, drug_classes, healthcare_learning, learning, patient_ids
from . import bound_evidence, note_sentences, original_chart_record, primary_findings, store

OPERATION = 'native_fhir_ed_episode'
METHOD = 'Read original FHIR records in one patient and ED encounter, using report availability and recorded event status.'
SOURCE_REF = """coalesce(json_extract(payload,'$.source_fhir_reference'),
                         json_extract(payload,'$.source_observation_id'),json_extract(payload,'$.source_document_id'))"""
ENCOUNTERS = f"""SELECT record_id,stream,event_date,payload FROM record
WHERE patient_id=:patient AND stream='encounters' AND json_extract(payload,'$.type')='emergency'
  AND json_extract(payload,'$.source_fhir_status') NOT IN ('entered-in-error','cancelled')
  AND {SOURCE_REF} LIKE 'Encounter/%' AND (:day IS NULL OR event_date=:day)"""
RECORDS = f"""SELECT record_id,stream,event_date,payload FROM record
WHERE patient_id=:patient AND json_extract(payload,'$.source_system')=:system
  AND json_extract(payload,'$.encounter_id')=:encounter AND {SOURCE_REF} IS NOT NULL
  AND stream IN ('notes','labs','diagnostic_test_reports','service_requests','medication_administrations','procedures')"""
FINAL = {'final', 'corrected', 'amended', 'appended'}
ACTIVE = {'active', 'on-hold'}
EXCLUDED = {'entered-in-error', 'cancelled', 'superseded'}
ED = r'\b(?:ed|er|emergency (?:department|room)|triag\w*|initial (?:provider |physician )?assessment)\b'
TIMELINE = r'\b(?:timeline|walk (?:me |us )?through|chronolog\w*|sequence of events)\b'
IMAGING = r'\b(?:doppler|cta|ct|mri|imaging|radiograph\w*|x[ -]?ray|ecg|ekg|ultrasound|aneurysm)\b'
ADMISSION = (r'\b(?:admissions?|admitt\w*|admit|disposition|placement|discharged|observation stay|under observation|'
             r'go home|end up|accepted (?:to|by|for)|(?:actual|completed|already) transfer|transferred to)\b')
CONSULT = r'\b(?:consult\w*|specialist\w*|review|which.{0,16}surgical services)\b'
PROCEDURE = r'\b(?:surgery itself|exploration|operation|procedures?)\b'
MEDICATION = r'\b(?:medications?|doses?|administ\w*|given)\b'
ANTIBIOTICS = r'\b(?:antibiotics?|antibacterials?)\b'
VITAL_MEASUREMENT = r'\b(?:blood pressure|heart rate|pulse|respiratory rate|oxygen saturation|spo2|temperature)\b'
ADMINISTRATION_STATUS = r'\b(?:infusion|running|in.progress|stopped|paused|completed)\b'
LAB = (r'\b(?:labs?|tests?|urinalysis|nitrite|white (?:blood )?cells?|wbc|lactate|cultures?|crystals?|'
       r'(?:joint|synovial) fluid|potassium|troponin|(?:venous|arterial) (?:ph|pco2|blood gas)|carbon dioxide pressure)\b')
NO_ROUTE = (r'\b(?:populations?|cohorts?|across (?:visits|patients|members)|readmissions?|risk adjust\w*|'
            r'how many patients|which patients|payer|claim\w*|predict\w*|recommend\w*|'
            r'what should|why (?:should|did)|compare|versus|past (?:day|week|month|year)|next (?:day|week|month|year))\b')
CLOCK = re.compile(r'\b(?:[01]?\d|2[0-3]):[0-5]\d\b')
KINDS = {
    'medications':'MedicationAdministration', 'imaging':'DiagnosticReport', 'labs':'Observation',
    'orders':'ServiceRequest', 'encounter':'Encounter', 'notes':'DocumentReference', 'procedure':'Procedure',
}
ARTIFACT_TYPES = frozenset(KINDS.values())
IGNORE = set(('the and or a of to for by in on after before over under only actually repeat test order '
              'requested was is were status active complete completed report result final initial '
              'emergency ed room department consult consultation admit admission recorded arranged '
              'show reported done intensive care procedure urgent').split())


def terms(value):
    plain = value.lower()
    for pattern, synonym in (
        (r'\bcta\b', 'ct angiogram'), (r'\bpicu\b', 'pediatric intensive care'),
        (r'\bwhite (?:blood )?cells?(?: count)?\b', 'wbc'), (r'\burinalysis\b', 'urine'),
        (r'\bjoint fluid\b', 'synovial fluid'),
        (r'\bscrotum\b', 'scrotal'), (r'\bsonogram\b', 'ultrasound'),
        (r'\bx[ -]?rays?\b', 'radiograph'), (r'\bekg\b', 'ecg'),
        (r'\bcarbon dioxide pressure\b', 'pco2'),
        (r'\b(?:growth[ -]+plates?|physeal|physis|physes)\b', 'physis'),
    ):
        plain = re.sub(pattern, synonym, plain)
    return set(re.findall(r'[a-z][a-z0-9]*', plain)) - IGNORE


def stamp(value):
    if not isinstance(value, str) or len(value) < 16:
        return None
    try:
        point = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    return point.astimezone(timezone.utc) if point.tzinfo else None


def clock(value):
    return value.strftime('%H:%M UTC') if value else 'time unavailable'


ROUTES = (
    (r'\b(?:intranasal|through (?:the )?nose|nasally)\b', 'intranasal'),
    (r'\b(?:intravenous|iv)\b', 'intravenous'),
    (r'\b(?:intramuscular|im)\b', 'intramuscular'),
    (r'\b(?:oral|orally|by mouth|po)\b', 'oral'),
    (r'\b(?:sublingual|under (?:the )?tongue)\b', 'sublingual'),
    (r'\b(?:subcutaneous|subcutaneously|under (?:the )?skin)\b', 'subcutaneous'),
)


def administration_route(text):
    matched = {route for pattern,route in ROUTES if re.search(pattern,text,re.I)}
    return next(iter(matched)) if len(matched)==1 else None


@dataclass
class Record:
    id: str
    stream: str
    day: str
    body: dict

    @classmethod
    def read(cls, row):
        return cls(*row[:3], json.loads(row[3]))

    @property
    def ref(self):
        return next((self.body[key] for key in
                     ('source_fhir_reference','source_observation_id','source_document_id') if self.body.get(key)), '')

    @property
    def heading(self):
        return (self.body.get('source_document_title') or self.body.get('medication_name') or self.body.get('name')
                or self.ref.split('/')[0])

    @property
    def status(self):
        return self.body.get('source_fhir_status') or self.body.get('result_status') or self.body.get('note_status')

    @property
    def event(self):
        return stamp(self.body.get('source_fhir_event_time') or self.body.get('signed_time') or self.body.get('event_time'))

    @property
    def available(self):
        return stamp(self.body.get('source_fhir_issued_time') or self.body.get('recorded_time'))

    def refs(self, link):
        return {'/'.join(ref.split('/_history/',1)[0].rstrip('/').split('/')[-2:]).casefold()
                for ref in (self.body.get('source_fhir_links') or {}).get(link, ()) if '/' in ref}


def section(record, headings):
    """Original paragraph text under the requested note section headings."""
    for paragraph in re.split(r'\n\s*\n', record.body.get('text') or ''):
        heading, sep, body = paragraph.partition('\n')
        if sep and re.fullmatch(headings, heading.strip(), re.I) and body.strip():
            return ' '.join(body.split())
    return None


def best(records, words):
    """Only pick a unique strongest name match. Never break a clinical tie by row order."""
    if not records:
        return None
    matches = [(len(terms(record.heading) & words), record) for record in records]
    score = max(size for size, _ in matches)
    chosen = [record for size, record in matches if size == score]
    return chosen[0] if len(chosen) == 1 else None


def order_kind(order):
    labels = ' '.join(order.body.get('source_fhir_categories') or []).lower()
    name = order.heading.lower()
    for kind, hint in (
        ('admission', r'\badmission\b|^admit\b'),
        ('observation',r'\bobservation\b'),
        ('consult', r'\bconsult\w*\b'),
        ('lab', r'\blaboratory\b|\bculture\b|^repeat (?!imaging)'),
        ('procedure', r'\bprocedure\b|\barrange\b'),
    ):
        if re.search(hint, labels) or re.search(hint, name):
            return kind
    return None


class Episode:
    def __init__(self, question, patient, anchor, records, references):
        self.question = question
        self.patient = patient
        self.anchor = anchor
        self.explicit = references
        text = original_chart_record.TYPED_REFERENCE.sub('', question).lower()
        self.q = re.split(r'(?<=[?.!])\s+(?=(?:please )?cite\b)',text, maxsplit=1)[0]
        self.words = terms(self.q)
        self.records = [row for row in records if row.status not in EXCLUDED]
        self.by_ref = {row.ref.casefold(): row for row in [anchor, *self.records]}
        self.notes = sorted((r for r in self.records if r.stream == 'notes' and r.event and r.status == 'signed'),
                            key=lambda row: row.event)
        self.checks = []
        self.citations = []
        self.findings = []
        self.lines = []
        self.missing = []
        self.event_times = []

    def named(self, kind):
        return [self.by_ref[ref] for ref in self.explicit
                if ref.startswith(kind.casefold()+'/') and ref in self.by_ref]

    def pending_reports(self, order):
        return [r for r in self.records if r.ref.startswith(('DiagnosticReport/', 'Observation/')) and
                r.status in FINAL and order.ref.casefold() in r.refs('basedOn')]

    def add(self, ident, text, *evidence, unresolved=False, event=None):
        numbers = []
        for r, key, val in evidence:
            if val is None:
                continue
            source = {'record_id':r.id, 'source_id':r.ref, 'title':r.heading,
                      'field':key, 'excerpt':str(val), 'date':r.day}
            if source not in self.citations:
                self.citations.append(source)
            numbers.append(self.citations.index(source)+1)
        numbers = list(dict.fromkeys(numbers))
        self.findings.append({'finding':text, 'citations':numbers})
        self.lines.append(text + ''.join(f' [{n}]' for n in numbers))
        self.event_times.append(event)
        if unresolved:
            self.missing.append(text)
        self.checks.append({'id':ident,'request':ident.replace('_',' '),
                            'status':'unresolved' if unresolved else 'resolved',
                            'evidence_ids':list(dict.fromkeys(self.citations[n-1]['record_id'] for n in numbers))})

    def unavailable(self, ident, text):
        self.add(ident, text, (self.anchor, 'source_fhir_status', self.anchor.status), unresolved=True)

    def initial(self):
        notes = [note for note in self.notes if re.search(r'\binitial\b', note.heading,re.I)]
        note = (notes or [r for r in self.notes if section(r, r'(?:Focused exam|Physical examination|Exam)')] or [None])[0]
        if note is None:
            self.unavailable('initial_assessment', 'No initial physician assessment could be identified in the received ED chart.')
            return
        exam = section(note,r'(?:Focused exam(?:ination)?|Physical examination|Exam)')
        mdm = section(note,r'(?:Initial )?(?:MDM(?: and orders planned)?|Medical decision.making|Assessment)')
        if not exam or not mdm:
            self.unavailable('initial_assessment', 'The initial ED note does not identify both the exam and medical decision-making.')
            return
        assessment = re.split(r'(?<=[.!?])\s+', mdm, maxsplit=1)[0]
        self.add('initial_assessment',f'Initial ED assessment at {clock(note.event)}: {assessment} Exam: {exam}',
                 (note,'text',exam), (note,'text',assessment), (note,'signed_time',note.body.get('signed_time')),event=note.event)
        if re.search(IMAGING,self.q) and not self.is_timeline():
            reports = [r for r in self.imaging_candidates() if r.available and r.available <= note.event]
            study = 'Doppler' if 'doppler' in self.words else 'imaging'
            self.add('imaging_at_initial_assessment',
                     f'At {clock(note.event)}, '+(f'a matching final {study} report was available.' if reports
                         else f'no matching final {study} result was available in the received ED chart.'),
                     (note,'signed_time',note.body.get('signed_time')),
                     *((r,'source_fhir_issued_time',r.body.get('source_fhir_issued_time')) for r in reports))

    def imaging_candidates(self):
        reports = [r for r in self.records if r.stream=='diagnostic_test_reports' and r.status in FINAL
                   and r.body.get('conclusion')]
        named = self.named('DiagnosticReport')
        if named:
            return [r for r in named if r in reports]
        matching = [r for r in reports if terms(r.heading) & self.words]
        return matching or (reports if self.is_timeline() else [])

    def imaging(self):
        candidates=self.imaging_candidates()
        report = best(candidates, self.words)
        if not report and re.search(r'\b(?:first|initial)\b',self.q):
            timed=sorted((r for r in candidates if r.event),key=lambda r:r.event)
            if timed and (len(timed)==1 or timed[0].event!=timed[1].event):
                report=timed[0]
        if report is None:
            self.unavailable('final_imaging', 'A unique final imaging report matching this ED request could not be verified.')
            return
        original = report.body['conclusion']
        match = re.search(r'(?:^|\n)Impression\s*\n(.+)', original, re.I|re.S)
        summary = ' '.join((match[1] if match else original).split())
        issued = report.body.get('source_fhir_issued_time')
        self.add('final_imaging',f'Final {report.heading}. Report available: {clock(stamp(issued))}. {summary}',
                 (report,'conclusion',match[1].strip() if match else original),
                 (report,'source_fhir_issued_time',issued),(report,'source_fhir_status',report.status),
                 event=stamp(issued),
                 unresolved=bool(not stamp(issued) and (self.is_timeline() or re.search(r'\b(?:when|time)\b',self.q))))
        if match:
            # The impression may omit a specific negative or measurement in the Findings section.
            requested = self.words - terms(summary) - terms(report.heading) - {
                'what','which','how','did','does','cited','about','any','patient','study','ref','describe','find','also','see',
            }
            details = [span for span in note_sentences.split(original[:match.start()])
                       if terms(span)&requested and re.search(r'[.!?]$',span)]
            for index,span in enumerate(details[:4],1):
                self.add(f'imaging_detail_{index}',span,(report,'conclusion',span),event=stamp(issued))
        if 'repeat' in self.q:
            orders=[r for r in self.records if r.stream=='service_requests'
                    and re.search(r'\brepeat\b',r.heading,re.I) and terms(r.heading)&terms(report.heading)]
            repeat=best(orders,self.words)
            if repeat is None:
                self.unavailable('repeat_study','A distinct repeat study order could not be verified.')
            else:
                results=self.pending_reports(repeat)
                status='A linked final report is recorded.' if results else 'No linked final report is documented.'
                self.add('repeat_study',f'{repeat.heading}: order {repeat.status}. {status}',
                         (repeat,'source_fhir_status',repeat.status),
                         *((r,'source_fhir_status',r.status) for r in results))

    def medication_records(self):
        named = self.named('MedicationAdministration')
        if named:
            return named
        administrations = [r for r in self.records if r.stream=='medication_administrations']
        by_name = [r for r in administrations if terms(r.heading)&self.words]
        route = administration_route(self.q)
        if by_name:
            return [r for r in by_name if administration_route(r.body.get('route') or '')==route] if route else by_name
        if re.search(ANTIBIOTICS,self.q):
            return [r for r in administrations if r.status=='completed'
                    and drug_classes.group_member(r.heading,'antibiotic')==1
                    and (not route or administration_route(r.body.get('route') or '')==route)]
        if route and re.search(r'\b(?:what|which) (?:medication|medicine|drug)\b',self.q):
            return [r for r in administrations if r.status=='completed' and administration_route(r.body.get('route') or '')==route]
        return []

    def medication(self):
        meds = self.medication_records()
        cutoff = CLOCK.search(self.q)
        if cutoff and re.search(r'\b(?:by|before|when|at the time)\b', self.q) and re.search(r'\b(?:note|filed|signed)\b', self.q):
            at = next((n for n in self.notes if n.event.strftime('%H:%M') == cutoff[0].zfill(5)),None)
            if at is None:
                self.unavailable('dose_at_note_time','No signed ED note matched the requested time.')
                return
            through = [r for r in meds if r.event and r.event <= at.event and r.status=='completed'
                       and (r.available is None or r.available <= at.event)]
            if not through:
                plan = section(at,r'(?:ED )?plan')
                note_text=at.body.get('text') or ''
                sentences=re.split(r'(?<=[.!?])\s+|\n+','\n'.join(filter(None,(plan,note_text))))
                excerpt = next((s.strip() for s in sentences if re.search(r'\b(?:no|not yet|none)\b',s,re.I)
                                and re.search(MEDICATION+r'|\b(?:analgesic|antiemetic)\b',s,re.I)),None)
                self.add('dose_at_note_time',f'By the {clock(at.event)} physician note, no completed administration of the requested drugs was documented in this ED encounter.'
                         + (f' The contemporaneous plan states: “{excerpt}”' if excerpt else ''),
                         (at,'signed_time',at.body.get('signed_time')),(at,'text',excerpt),
                         unresolved=any(r.status=='completed' and not r.event for r in meds))
                return
            meds = through
        if not meds:
            self.unavailable('medication_administration','The chart does not verify a matching administration for the requested medication.')
            return
        for index, r in enumerate(sorted(meds,key=lambda row:(row.event is None,row.event,row.heading)),1):
            dose, unit, route = (r.body.get(k) for k in ('dose','dose_unit','route'))
            quantity = f'{dose} {unit}'.strip() if dose is not None and unit else None
            label = 'was administered' if r.status=='completed' else f'had administration status {r.status}'
            self.add(f'medication_{index}',f'{r.heading} {label}'
                     +(f' at {clock(r.event)}' if r.event else '')
                     +(f', {quantity}' if quantity else '')+(f' via {route}' if route else '')+'.',
                     *((r,k,v) for k,v in (('source_fhir_status',r.status),('source_fhir_event_time',r.body.get('source_fhir_event_time')),
                                          ('dose',dose),('dose_unit',unit),('route',route)) if v is not None),
                     unresolved=bool((not quantity and re.search(r'\bdoses?\b',self.q))
                                    or (not route and 'route' in self.q) or (not r.event and 'time' in self.q)))

    def consult(self):
        options = self.orders('consult')
        ranking = [r for r in options if terms(r.heading) & self.words]
        if ranking:
            options = ranking
        if not options:
            self.unavailable('consultation','No matching consultation request was verified within this ED encounter.')
        for index,r in enumerate(options,1):
            linked = [n for n in self.notes if n.ref.casefold() in r.refs('supportingInfo')]
            # A linked note timestamp dates its documented statement, not the order itself.
            documenting = next((n for n in linked if re.search(r'\b(?:accepted|consulted|at bedside|reviewed)\b',n.body.get('text',''),re.I)),None)
            when = (f' at {clock(r.event)}' if r.event else
                    f', documented in the {clock(documenting.event)} signed ED note (order time unavailable)' if documenting and self.is_timeline()
                    else '')
            reason = r.body.get('source_fhir_reason')
            evidence = [(r,'source_fhir_status',r.status), (r,'source_fhir_reason',reason)]
            if documenting and self.is_timeline():
                evidence.append((documenting,'signed_time',documenting.body.get('signed_time')))
            self.add(f'consultation_{index}',f'{r.heading}: {r.status}{when}.'+(f' {reason}' if reason else ''),*evidence,
                     event=r.event or (documenting.event if documenting else None))

    def orders(self, kind):
        all_orders = self.named('ServiceRequest') or [r for r in self.records if r.stream=='service_requests']
        return [r for r in all_orders if order_kind(r)==kind]

    def labs(self):
        observations = self.named('Observation') or [r for r in self.records if r.stream=='labs'
                              and terms(r.heading) and (terms(r.heading)<=self.words
                                or ('troponin' in self.words and 'troponin' in terms(r.heading)))]
        if not re.search(r'\b(?:cbc|blood (?:count|wbc))\b',self.q):
            if 'urine' in self.words:
                observations = [r for r in observations if 'urine' in terms(r.heading)]
            if {'synovial','fluid'}<=self.words:
                observations = [r for r in observations if {'synovial','fluid'}<=terms(r.heading)]
        # Group by test concept before ordering by collection. Preserve the received reported value.
        groups = {}
        for r in observations:
            if r.status in FINAL and r.body.get('value') is not None:
                groups.setdefault(r.body.get('loinc') or r.heading.lower(),[]).append(r)
        trend = bool(re.search(r'\b(?:change\w*|trend\w*|fell|rose|from .* to)\b',self.q)
                     and re.search(r'\b(?:repeat|serial|initial|first)\b',self.q))
        for index,(_,rows) in enumerate(groups.items(),1):
            ordered = sorted(rows,key=lambda r:(r.event is None,r.event,r.available is None,r.available))
            if trend:
                by_collection = bool(re.search(r'\b(?:drawn|collected|collection time|sampling time)\b',self.q))
                timestamp = 'source_fhir_event_time' if by_collection else 'source_fhir_issued_time'
                timed = {}
                for record in ordered:
                    point = record.event if by_collection else record.available
                    if point and type(record.body['value']) in (int,float):
                        timed.setdefault(point,[]).append(record)
                clocks = sorted(timed)
                if len(clocks)<2:
                    self.unavailable(f'lab_{index}','The chart does not establish two ordered measurements on the requested clock.')
                    continue
                last_clock = clocks[1] if 'repeat' in self.q and 'latest' not in self.q else clocks[-1]
                start_rows,end_rows = timed[clocks[0]],timed[last_clock]
                if len(start_rows)!=1 or len(end_rows)!=1 or start_rows[0].body.get('unit')!=end_rows[0].body.get('unit'):
                    self.unavailable(f'lab_{index}','The requested endpoints are ambiguous or use different units.')
                    continue
                first,repeat = start_rows[0],end_rows[0]
                unit=first.body.get('unit') or ''
                start,end=first.body['value'],repeat.body['value']
                direction='fell' if end<start else 'rose' if end>start else 'stayed the same'
                self.add(f'lab_{index}',f'{first.heading} {direction} from {start} {unit} to {end} {unit}.',
                         (first,'value',start),(first,'unit',unit or None),(first,timestamp,first.body.get(timestamp)),
                         (repeat,'value',end),(repeat,'unit',unit or None),(repeat,timestamp,repeat.body.get(timestamp)))
                continue
            r = ordered[0] if re.search(r'\b(?:initial|first)\b', self.q) else ordered[-1]
            value, unit = r.body['value'], r.body.get('unit')
            display_unit = {'/[HPF]':'per high-power field'}.get(unit,unit or '')
            when = f' (reported at {clock(r.available)})' if r.available else ''
            self.add(f'lab_{index}',f'{r.heading}: {value} {display_unit}'.rstrip()+f'{when}.',
                     (r,'value',value),(r,'unit',unit),(r,'result_status',r.status))
        orders = self.orders('lab')
        if re.search(r'\b(?:which|what) (?:\w+ ){0,3}(?:labs|tests|orders)\b',self.q) and 'pending' in self.q:
            selected = [r for r in orders if r.status in ACTIVE and not self.pending_reports(r)]
        elif re.search(r'\b(?:repeat|pending|open|final)\b',self.q):
            selected = [r for r in orders if (terms(r.heading) and terms(r.heading)<=self.words)
                        and ('repeat' not in self.q or re.search(r'\brepeat\b',r.heading,re.I))]
            if re.search(r'\bcultures?\b',self.q):
                selected = [r for r in selected if re.search(r'\bculture\b',r.heading,re.I)]
            selected = self.named('ServiceRequest') or selected
        else:
            selected = []
        for index,r in enumerate(selected,1):
            linked = self.pending_reports(r)
            message = ('A linked final result is recorded.' if linked
                       else 'No final result linked to this order is documented in the received chart.')
            self.add(f'lab_order_{index}',f'{r.heading}: order {r.status}. {message}',
                     (r,'source_fhir_status',r.status),
                     *((report,'source_fhir_status' if report.stream!='labs' else 'result_status',report.status) for report in linked))
        if not (groups or selected):
            self.unavailable('labs','No matching lab value or pending order could be verified in the received ED encounter.')

    def admission(self):
        e = self.anchor
        disposition = e.body.get('source_fhir_disposition_text') or e.body.get('disposition')
        field = 'source_fhir_disposition_text' if e.body.get('source_fhir_disposition_text') else 'disposition'
        placement = f' ED disposition: {disposition.rstrip(".")}.' if disposition else ''
        self.add('ed_encounter_disposition',f'The ED encounter status is {e.status}.{placement}',
                 (e,'source_fhir_status',e.status),(e,field,disposition))
        observation=bool(re.search(r'\bobservation\b',self.q))
        options = self.orders('observation' if observation else 'admission')
        if observation and options:
            for order in options:
                self.add('observation_order',f'{order.heading}: order {order.status}.',
                         (order,'source_fhir_status',order.status))
            from . import fhir_visit_evidence
            fhir_visit_evidence.attach_note(self, 'observation_reason')
            return
        ranking = [r for r in options if terms(r.heading) & self.words]
        options = ranking or options
        if not options:
            if not disposition:
                self.unavailable('admission','No linked admission order or recorded disposition verifies the requested placement.')
            else:
                self.unavailable('admission','The ED disposition is documented. A linked admission order was not found in the received chart.')
            return
        for index,r in enumerate(options,1):
            reason = r.body.get('source_fhir_reason')
            status = ('The order is active. Completed placement is not documented in this ED encounter.'
                      if r.status in ACTIVE else f'The admission order is {r.status}.')
            self.add(f'admission_{index}',f'{r.heading}. {status}'+(f' {reason}' if reason else ''),
                     (r,'source_fhir_status',r.status),(r,'source_fhir_reason',reason))
        if re.search(r'\b(?:accept\w*|handoff)\b',self.question,re.I):
            handoffs = []
            for note in self.notes:
                text = note.body.get('text') or ''
                for span in note_sentences.split(text):
                    if re.search(r'\b(?:admission|transfer|admit)\b.*\baccepted\b|\baccepted\b.*\b(?:admission|transfer)\b',span,re.I):
                        handoffs.append((note,span))
            if handoffs:
                note,span = handoffs[-1]
                self.add('admission_acceptance',f'“{span}”',(note,'text',span),(note,'signed_time',note.body.get('signed_time')))
            elif re.search(r'\baccepted\b',self.q):
                self.unavailable('admission_acceptance','The received signed ED notes do not establish acceptance of the admission.')

    def procedure(self):
        orders = self.orders('procedure')
        actual = [r for r in self.records if r.ref.startswith('Procedure/')
                  and (terms(r.heading) & self.words or any(order.ref.casefold() in r.refs('basedOn') for order in orders))]
        if actual:
            for index,r in enumerate(actual,1):
                self.add(f'procedure_{index}',f'{r.heading}: procedure status {r.status}.',
                         (r,'source_fhir_status',r.status))
        elif orders:
            for index,r in enumerate(orders,1):
                self.add(f'procedure_{index}',f'{r.heading}: request {r.status}. The procedure is not documented as performed in the received ED chart.',
                         (r,'source_fhir_status',r.status))
        else:
            from . import fhir_visit_evidence
            fhir_visit_evidence.attach_note(self, 'procedure_plan')

    def reassessment(self):
        matches = [n for n in self.notes if re.search(r'\breassess\w*\b',n.heading,re.I)]
        if len(matches) != 1:
            self.unavailable('medication_reassessment','A distinct signed medication reassessment could not be verified.')
            return
        n = matches[0]
        excerpt = section(n,r'(?:Treatment since.*|Medications?|Reassessment(?: and handoff)?)')
        self.add('medication_reassessment',f'Signed medication reassessment at {clock(n.event)}.'
                 +(f' “{excerpt}”' if excerpt else ''),(n,'signed_time',n.body.get('signed_time')),(n,'text',excerpt),
                 unresolved=not excerpt,event=n.event)

    def signed_plan(self, kind):
        """Use the requested note role and its dated section before broader chart summarization."""
        sections = {
            'handoff': (r'(?:Receiving team and next actions|Plan and next steps)',r'ED.to.admitting physician handoff'),
            'reassessment': (r'(?:ED course and reassessment|Clinical course and reassessment|Reassessment)',),
            'discharge': (r'(?:ED plan|Disposition and handoff|Discharge plan)',),
        }
        anchor_clock = CLOCK.search(self.q)
        eligible = [n for n in self.notes if not anchor_clock or n.event.strftime('%H:%M')==anchor_clock[0].zfill(5)]
        if kind=='handoff':
            eligible = [n for n in eligible if re.search(r'\bhandoff\b',n.heading,re.I)]
        gathered = [(n,[text for pattern in sections[kind] if (text:=section(n,pattern))]) for n in eligible]
        gathered = [(n,excerpts) for n,excerpts in gathered if excerpts]
        if not gathered:
            self.unavailable(kind,'The requested signed ED note section could not be established within this encounter.')
            return
        note,excerpts = gathered[-1]
        if kind=='discharge':
            disposition=self.anchor.body.get('source_fhir_disposition_text')
            statement=f'The ED encounter is {self.anchor.status}.'
            if disposition:
                statement+=f' The recorded disposition is {disposition.rstrip(".")}.'
            elif self.anchor.status in ACTIVE|{'in-progress','triaged','arrived'}:
                statement+=' A completed discharge is not documented in this encounter.'
            self.add('ed_discharge_status',statement,(self.anchor,'source_fhir_status',self.anchor.status),
                     (self.anchor,'source_fhir_disposition_text',disposition))
        for index,excerpt in enumerate(excerpts,1):
            self.add(f'{kind}_{index}',f'“{excerpt}”',(note,'text',excerpt),
                     (note,'signed_time',note.body.get('signed_time')),event=note.event)

    def note_intent(self):
        evidence=self.question.lower()
        if (re.search(r'\bhandoff\b',self.q) and re.search(r'\b(?:planned|chart\w*|still|given|received|start\w*)\b',self.q)
                and not re.search(r'\b(?:dose|route)\b',self.q)):
            return 'handoff'
        if re.search(r'\b(?:ed )?reassessment\s+note\b',evidence) and re.search(r'\b(?:after|change\w*|improv\w*)\b',self.q):
            return 'reassessment'
        if (re.search(r'\b(?:reassess\w*|decid\w*|had to happen|conditional)\b',self.q)
                and re.search(r'\b(?:discharg\w*|go(?:ing)? home)\b',self.q)):
            return 'discharge'
        return None

    def triage(self):
        for note in self.notes:
            excerpt = section(note,r'(?:Initial MDM(?: and orders planned)?|Medical decision.making)')
            if excerpt:
                self.add('ed_triage',f'The ED encounter is {self.anchor.status}. A physician assessment was signed at {clock(note.event)}.',
                         (self.anchor,'source_fhir_status',self.anchor.status),(note,'signed_time',note.body.get('signed_time')),
                         (note,'text',excerpt))
                return
        text = f'The ED encounter is {self.anchor.status}. No signed ED physician assessment is documented.'
        self.add('ed_triage',text,(self.anchor,'source_fhir_status',self.anchor.status),
                 unresolved=self.anchor.status!='triaged')

    def is_timeline(self):
        return bool(re.search(TIMELINE,self.q))

    def compose(self):
        q = self.q
        note_intent = self.note_intent()
        if note_intent and not self.is_timeline() and not self.explicit:
            self.signed_plan(note_intent)
            return self.result()
        needs = []
        if self.is_timeline():
            needs.append(self.initial)
            if re.search(IMAGING,q):
                needs.append(self.imaging)
            if re.search(CONSULT+r'|\bdecision by\b',q):
                needs.append(self.consult)
            if re.search(r'\breassess\w*\b',q):
                needs.append(self.reassessment)
        elif re.search(r'\b(?:first|initial)\b.{0,36}\b(?:assessment|exam)\b',q):
            needs.append(self.initial)
        elif re.search(IMAGING,q) or self.named('DiagnosticReport'):
            needs.append(self.imaging)
        medication = re.search(MEDICATION+'|'+ANTIBIOTICS,q) or self.named('MedicationAdministration')
        medication = medication or re.search(ADMINISTRATION_STATUS,q) and self.medication_records()
        if not self.is_timeline() and medication and not re.search(r'\b(?:culture|urinalysis)\b',q):
            needs.append(self.medication)
        if (re.search(LAB,q) and not re.search(IMAGING,q)) or self.named('Observation'):
            needs.append(self.labs)
        if not self.is_timeline() and re.search(CONSULT,q) and (self.orders('consult') or not re.search(IMAGING,q)):
            needs.append(self.consult)
            if re.search(r'\b(?:performed|completion)\b',q) and re.search(r'\b(?:note|actually|already)\b',q):
                from . import fhir_visit_evidence
                needs.append(lambda: fhir_visit_evidence.attach_note(self,'procedure_completion'))
        if re.search(ADMISSION,q):
            needs.append(self.admission)
        if re.search(PROCEDURE,q) and (self.is_timeline() or not re.search(r'\b(?:first|initial)\b.{0,36}\b(?:assessment|exam)\b',q)):
            needs.append(self.procedure)
        if re.search(r'\b(?:triage|triaged)\b',q) and not needs and not re.search(VITAL_MEASUREMENT,q):
            needs.append(self.triage)
        for read in needs:
            read()
        for reference in self.explicit - {x['source_id'].casefold() for x in self.citations}:
            self.unavailable('named_source','A requested original FHIR record is missing from the verified answer.')
        return self.result() if needs else None

    def result(self):
        scope = {'patient':self.patient,'encounter':self.anchor.body['encounter_id'],
                 'start':self.anchor.day,'end':self.anchor.day}
        ask_context.evidence_checklist(OPERATION,scope,self.checks,cohort=[self.patient],
                                       required=[item['id'] for item in self.checks])
        sources = [{'number':n,**c} for n,c in enumerate(self.citations,1)]
        table = primary_findings.table('Original ED FHIR evidence',('Record ID','FHIR resource','Field','Value'),
                                       ((c['record_id'],c['source_id'],c['field'],c['excerpt']) for c in sources))
        lines = self.lines
        if self.is_timeline():
            order = sorted(range(len(lines)),key=lambda i:(self.event_times[i] is None,self.event_times[i]))
            lines = [lines[i] for i in order]
            self.findings = [self.findings[i] for i in order]
        out = primary_findings.deliver(self.question,[self.patient],OPERATION,{},None,'\n'.join(lines),[table],METHOD,
                                       unmet=self.missing)
        out['answer']['sources'] = list(dict.fromkeys(c['record_id'] for c in sources))
        out['record_citations'] = {'sources':sources,'findings':self.findings}
        local=getattr(self,'local_steps',[])
        out['planner_receipt']['steps'] = [{'component':'native_sql','operation':OPERATION,'outcome':'verified','usd':0},*local]
        if local:
            out['local_evidence_readers']=local
        if any(item['id'].startswith('lab_order_') for item in self.checks):
            healthcare_learning.record_application(out, 'research-fhir-service-request-result',
                'Checked for final reports and observations with an explicit link to the original order.')
            if not self.missing:
                answer_release.bind_computation(self.question,out,OPERATION,[self.patient])
        return out


def answer(question, patient=None, *, workspace_path=None):
    """A chart-bound reader. A warehouse-wide or ambiguous query stays with its normal planner."""
    refs = {ref.casefold() for ref in original_chart_record.TYPED_REFERENCE.findall(question)
            if ref.split('/')[0] in ARTIFACT_TYPES}
    text = original_chart_record.TYPED_REFERENCE.sub('',question)
    if store.foreign() or store.mapping() or re.search(NO_ROUTE,text,re.I):
        return None
    ed_request = bool(re.search(ED,text,re.I))
    if not refs and not ed_request and re.search(r'\b(?:latest|last|ever|past|previous|today|history)\b',text,re.I):
        return None
    if not refs and not re.search('|'.join((ED,TIMELINE,IMAGING,ADMISSION,CONSULT,LAB,MEDICATION)),text,re.I):
        return None
    days, years = bound_evidence.dates_in(text)
    if len(days) > 1 or years and not days:
        return None
    day = next(iter(days),None)
    try:
        with closing(store.connect(cohort=[patient] if patient else None)) as db:
            if patient is not None and patient_ids.NAMED_FORMAT.search(text):
                subjects = patient_ids.find(db,text)
                if len(subjects)!=1 or subjects[0].get('patient_id')!=patient:
                    message = 'The named patient does not match the selected chart.'
                    return primary_findings.deliver(question,[patient],OPERATION,{},None,message,[],METHOD,unmet=[message])
            if patient is None:
                subjects = patient_ids.find(db, text)
                if len(subjects)==1 and subjects[0]['status']=='found':
                    patient = subjects[0]['patient_id']
                elif not subjects:
                    only = db.execute('SELECT patient_id FROM patient LIMIT 2').fetchall()
                    if len(only)==1:
                        patient = only[0][0]
                if patient is None:
                    return None
            encounters = [Record.read(r) for r in primary_findings.read(db,ENCOUNTERS,{'patient':patient,'day':day},[patient])]
            if len(encounters)>1 and not day:
                active = [e for e in encounters if e.status in ('triaged','in-progress','arrived')]
                encounters = active if len(active)==1 else encounters
            if len(encounters)!=1:
                if not (encounters or re.search(ED,text,re.I) and day):
                    return None
                message = 'The received chart does not identify one ED encounter for this question. Please specify the visit date or encounter.'
                return primary_findings.deliver(question,[patient],OPERATION,{},None,message,[],METHOD,unmet=[message])
            anchor = encounters[0]
            scope = {'patient':patient,'start':anchor.day,'end':anchor.day,'encounter':anchor.body['encounter_id']}
            if ask_context.bind_execution_scope(OPERATION,**scope):
                return None
            params = {'patient':patient,'system':anchor.body['source_system'],'encounter':anchor.body['encounter_id']}
            rows = [Record.read(r) for r in primary_findings.read(db,RECORDS,params,[patient])]
    except (OverflowError,store.RecipeError,sqlite3.Error):
        return None
    # Preserve existing non-ED chart capabilities when generic words happen to occur
    # on a chart that also contains an emergency encounter.
    episode = Episode(question,patient,anchor,rows,refs)
    known = any(terms(r.heading) and terms(r.heading)<=episode.words for r in rows if r.stream in ('labs','medication_administrations'))
    if not (re.search('|'.join((ED,TIMELINE,IMAGING,ADMISSION)),text,re.I)
            or refs.intersection(episode.by_ref) or known
            or re.search(r'\b(?:consult\w*|pending (?:tests|orders)|tests? (?:were )?still pending)\b',text,re.I)):
        return None
    result = episode.compose()
    if result and workspace_path is not None:
        result['planner_receipt']['feedback_identity'] = learning.feedback_identity(workspace_path,question)
    return result
