"""Claim and verify ordinary chart questions against their original patient records."""
from calendar import month_abbr, month_name
from contextlib import closing
from datetime import date
import json
from os import environ
import re
import sqlite3

from ..clinical import answer_release, ask_context, clarification
from . import bound_evidence, exact_note, latest_observations, original_chart_record, primary_findings, store
from . import note_sentences

DATE_WORDS = {form.casefold(): n for n in range(1,13) for form in (month_name[n],month_abbr[n])}
DATE_TEXT = re.compile(r'\b('+'|'.join(DATE_WORDS)+r')\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b', re.I)
KIDNEY_PORTAL_FRAME = re.compile(r"^\s*(?:my|the) (?:portal|chart) shows (?:two|2) ("
                                 + '|'.join(DATE_WORDS)
                                 + r") (?:kidney filtration|egfr) (?:readings|results)\.\s*",re.I)
# The natural-language support phrases are projections of existing citation
# fields. A new analytical request still needs a distinct binding.
SOURCE_TAIL = re.compile(r'''(?:[,?.;]\s*(?:and\s+)?|\s+and\s+)
    (?:where\s+(?:can\s+i\s+see\s+(?:them|it)|is\s+(?:it|that)\s+documented)
    |(?:please\s+)?(?:show|point|link)\s+me\s+(?:(?:to|where)\s+)?
      (?:(?:the|both)\s+)?(?:original\s+)?(?:source|results?|note|record|where\s+it.s\s+documented)
    |take\s+me\s+to\s+both\s+(?:original\s+)?results?
    |show\s+both\s+(?:original\s+)?results?)\s*[?!.,]*$''',re.I|re.X)
UNSUPPORTED = re.compile(r'\b(?:prescribe|new dose|dose change|recommend (?:a|me)|predict\w*|diagnose|'
                         r'clinical cause|compare notes|another patient|other patients|all visits|never happened)\b',re.I)

# The scope terms describe what the question asks about. The title and
# evidence gates each have to bind independently to one original note.
NOTE_INTENTS = (
    ('home_oxygen_assessment',
      r'(?=.*\b(?:home |ambulatory )oxygen assessment\b)(?=.*\brest(?:ing)?\b)(?=.*\bwalk\w*\b)(?=.*\broom air\b)',
      r'\b(?:home |ambulatory )oxygen assessment\b', ()),
    ('procedure_hold_call',
      r'(?=.*\bendoscopy\b)(?=.*\bhold instruction\b)(?=.*\b(?:information|details|date)\b)',
      r'\b(?:endoscopy clearance|peri[- ]procedural anticoagulation)\b.*\b(?:call|telephone|phone)\b', ()),
    ('demonstrated_teaching', r'(?=.*\b(?:teaching|teach back|education)\b)(?=.*\b(?:show|demonstrat\w*)\b)(?=.*\b(?:still|fail\w*|could not|need\w*)\b)',
      r'\b(?:teaching|education)\b',
      (r'\b(?:patient|they)\s+(?:correctly\s+)?demonstrated\b',
       r'\b(?:could not|did not|was unable to)\s+(?:teach back|demonstrate)\b')),
    ('physical_therapy', r'\b(?:physical therapy|pt)\b', r'\bphysical therap',
      (r'\b(?:walk\w*|ambulat\w*)\b',r'\b(?:feet|meters?|ft|m)\b',r'\b(?:assist\w*|contact guard|independent\w*|walker)\b')),
    ('occupational_therapy', r'\b(?:occupational therapy|ot|toilet transfer\w*)\b', r'\boccupational therap',
      (r'\b(?:toilet|commode) transfer\w*\b',r'\b(?:toilet|commode) transfer\w*\b[^.!?]{0,100}\b(?:assist\w*|independent\w*)\b',
       r'\b(?:recommend\w*|advised|suggest\w*)\b')),
    ('respiratory_therapy', r'\b(?:respiratory therapy|peep|plateau pressure)\b', r'\brespiratory therap',
      (r'\bpeep\b[^.\n]{0,45}\d',r'\bplateau pressure\b[^.\n]{0,45}\d')),
    ('nursing_handoff', r'\boxygen saturation\b', r'\bnurs\w*\b',
      (r'\boxygen saturation\b',r'\b(?:room air|liters?|l/min)\b',r'\b(?:from|rose|fell|up|down|changed|increas\w*|decreas\w*)\b')),
    ('transport_follow_through', r'\b(?:ride|transportation|transport)\b', r'\b(?:social work|transport|care management)\b',
      (r'\b(?:ride|transport|pickup)\b',r'\b(?:booked|arranged|scheduled)\b',r'\b(?:complet\w*|confirm\w*)\b')),
    ('referral_follow_through', r'\b(?:nephrology|specialty)\b.{0,100}\b(?:went|booked|visit|attended|completed)\b',
      r'\b(?:referral|care coordination)\b',
      (r'\b(?:nephrology|specialty)\b',r'\b(?:booked|scheduled)\b',
       r'\b(?:complet\w*|attended|went|kept)\b')),
    ('discharge_plan', r'\bdischarge\b.*\b(?:follow[- ]?up|booked)\b', r'\bdischarge (?:instructions|summary)\b',
      (r'\bprimary care\b',r'\b(?:within|in) \d+ days?\b',r'\b(?:cardiology|specialty)\b')),
    ('discharge_medications', r'\bdischarge medication list\b', r'\b(?:pharm\w*.*discharge|discharge.*pharm\w*)\b',
      (r'\b(?:as[- ]needed|prn|removed|taken off|discontinued|stopped)\b',)),
    ('reconciliation', r'\b(?:reconcil\w*|home (?:medication|meds) list)\b', r'\breconcil\w*\b',
      (r'\b(?:home|current)\b[^.\n]{0,55}\b(?:medication|meds|list)\b',r'\b(?:held|withheld|not given|stopped)\b')),
)
NOTE_WORDS = re.compile(r"\b(?:note|record|document\w*|source|instructions|chart|handoff)\b",re.I)
NOTE_TARGET = re.compile(r'\b(?:note|handoff|instructions|assessment|cite the call)\b',re.I)
DRUG_EVENT = re.compile(r'\b(?:given|administered|held|not done)\b',re.I)
MEDICATION_REASON = re.compile(r'\b(?:why|reason)\b',re.I)
REST_SATURATION = re.compile(r'^Resting (?:oxygen saturation|SpO2) (?:was|is|measured) (\d{1,3})\s*% on room air[.!]?$',re.I)
WALKING_AIR = re.compile(
    r'^(?:During (?:the |a )?(?:supervised )?walk (?:the )?|Walking )(?:oxygen )?(?:saturation|SpO2) '
    r'(?:was|measured|fell to|dropped to|rose to) (\d{1,3})\s*% on room air[.!]?$',re.I)
WALKING_OXYGEN = re.compile(
    r'^Walking (?:oxygen )?(?:saturation|SpO2) (?:was|measured|rose to|improved to|fell to) (\d{1,3})\s*% '
    r'(?:with|on) (?:supplemental oxygen\b[^.!?]*|(?:\w+|\d+(?:\.\d+)?) '
    r'(?:liters? per minute|L/min|L per minute)\b[^.!?]*)[.!]?$',re.I)
HOLD_CALL_FINDING = re.compile(
    r'^(?:the )?(?:anticoagulation )?(?:clinician|team|pharmacist) (?:did not give|did not provide|gave no) '
    r'(?:a )?hold instruction(?: during (?:this|the) call)? (?:and )?'
    r'(?:asked for|requested) (?:the )?(?:proposed |planned |scheduled )?(?:procedure|endoscopy) date(?: first)?[.!]?$',re.I)
REPORT_MODALITY = r'(?:mammogram|mammography|chest (?:x[- ]ray|radiograph)|(?:breast |abdominal )?ultrasound)'
DIAGNOSTIC_REPORT = re.compile(r'\b(?:(preliminary|final|corrected|amended) )?'
                               r'(?:(screening|diagnostic) )?('+REPORT_MODALITY+r')\b',re.I)
REPORT_STATUSES = ('preliminary','final','corrected','amended','appended')


class ChartSourceChoice:
    """Turn a source-backed ambiguity into a saved, chart-bound intent choice."""

    def __init__(self, question, patient, selections=None):
        self.question=question
        self.patient=patient
        self.selections=selections or {}
        self.pending=None

    def unresolved(self, message):
        return primary_findings.deliver(self.question,[self.patient],'chart_source_clarification',{},None,
            message,[],'Use current original records from the selected chart.',unmet=[message])

    def choose(self, key, prompt, reason, options, *, truncated=False):
        chosen=self.selections.get(key)
        if chosen is not None and any(value==chosen for _,value in options) and not truncated:
            return chosen
        if chosen is not None or truncated or len(options)>6:
            message='Specify the full date and time or the exact source record ID to narrow this question.'
            self.pending=self.unresolved(message)
            return None
        bindings, public = {}, []
        for index,(label,value) in enumerate(options,1):
            option=f'choice-{index}'
            bindings[option]={**self.selections,key:value}
            public.append({'id':option,'label':label,'meaning':'Use this source for the original question.'})
        self.pending=self.unresolved(reason)
        self.pending['answer']['status']='clarify'
        request=clarification.validate({'slot':'chart_source_choice','kind':'period' if key.startswith('date:') else 'goal',
                                        'question':prompt,'reason':reason,'options':public})
        self.pending['clarification_checkpoint']={'calls':[],'pause':{'request':request},
            'options_only':True,'chart_choices':bindings}
        return None


def date_filter(question):
    days, years = bound_evidence.dates_in(question)
    if len(days)>1 or len(years)>1:
        return None
    if days:
        try:
            return (date.fromisoformat(next(iter(days))).isoformat(), None)
        except ValueError:
            return None
    ref=DATE_TEXT.search(question)
    if ref:
        if years or len(DATE_TEXT.findall(question))!=1:
            return None
        month,day=DATE_WORDS[ref[1].casefold()],int(ref[2])
        try:
            date(2000,month,day)
        except ValueError:
            return None
        return (None,f'{month:02}-{day:02}')
    return (None,None)


def _contains(text, words):
    return all(re.search(word,text,re.I|re.S) for word in words)


def _drug_from_rows(question, rows):
    matches = [(ref, stamp) for ref,drug,stamp in rows
               if drug and re.search(r'(?<!\w)'+re.escape(drug)+r'(?!\w)',question,re.I)]
    if len(matches)!=1:
        return None
    ref, stamp = matches[0]
    # The original time is reported alongside the status. An explicitly
    # qualified dose also needs a clock value compatible with its wording.
    if re.search(r'\bmorning\b',question,re.I) and not (stamp and '00' <= stamp[11:13] < '12'):
        return None
    if re.search(r'\bevening\b',question,re.I) and not (stamp and '17' <= stamp[11:13] <= '23'):
        return None
    return ref


def administration(question, patient, trace):
    if (not re.search(r'\b(?:dose|administration|mar)\b',question,re.I) or not DRUG_EVENT.search(question)
            or re.search(r'\b(?:what|which)\b.{0,30}\b(?:order|prescription|intervention)\b',question,re.I)):
        return None
    window=date_filter(question)
    if not window or not any(window):
        return None
    day,monthday=window
    try:
        with closing(store.connect(cohort=[patient])) as db:
            if ask_context.bind_execution_scope('ordinary_medication_administration',patient=patient,
                                                administration_date=day,calendar_month_day=monthday):
                return None
            sql="""SELECT json_extract(payload,'$.source_fhir_reference'),
                          json_extract(payload,'$.medication_name'),json_extract(payload,'$.source_fhir_event_time')
                   FROM record WHERE patient_id=:patient AND stream='medication_administrations'
                   AND (:day IS NULL OR event_date=:day) AND (:monthday IS NULL OR substr(event_date,6)=:monthday)
                   AND json_extract(payload,'$.source_fhir_reference') LIKE 'MedicationAdministration/%'
                   ORDER BY record_id LIMIT 33"""
            rows=primary_findings.read(db,sql,{'patient':patient,'day':day,'monthday':monthday},[patient])
    except sqlite3.OperationalError:
        return None
    reference=_drug_from_rows(question,rows) if len(rows)<33 else None
    if not reference:
        return None
    drug=next(drug for ref,drug,_ in rows if ref==reference)
    wording=re.sub(r'(?<!\w)'+re.escape(drug)+r'(?!\w)','',question,flags=re.I)
    if not primary_findings.covers(wording,'dose medication administration administered actually given '
            'held not done evening morning only orders order linked if chart says why include reason point mar '
            'exact cite original source record recorded time date status'):
        return None
    reason = ' and recorded status reason' if MEDICATION_REASON.search(question) else ''
    return original_chart_record.received_fhir_resource(
        f'Cite original {reference} administration status and recorded time{reason}.',patient,trace,named=True,
        linked_order=bool(re.search(r'\b(?:only on (?:the )?orders?|linked order)\b',question,re.I)))


def lab(question, patient, label, choice=None):
    query=SOURCE_TAIL.sub('',question)
    if query==question and choice is None:
        return None
    query=re.sub(r'\bcome (up|down)\b',r'go \1',query,flags=re.I)
    query=re.sub(r'\b(?:and )?what were (?:my|the) two (?:recorded )?(?:readings|results|values)\b',
                 ' with values',query,flags=re.I)
    query=re.sub(r'\b(?:also )?give (?:the )?value,\s*units and (?:the )?date\b',
                 'Give the value, units and date',query,flags=re.I)
    framing=KIDNEY_PORTAL_FRAME.match(query)
    if framing:
        rest=query[framing.end():]
        if (not re.search(r'\begfr\b',rest,re.I) or
                {DATE_WORDS[m[1].casefold()] for m in DATE_TEXT.finditer(rest)}!={DATE_WORDS[framing[1].casefold()]}):
            return None
        query=rest
    choose=choice.choose if choice else None
    scoped=latest_observations.resolve_paired_dates(query,patient,label,choose=choose) or query
    if choice and choice.pending:
        return choice.pending
    result=latest_observations.dated_lab_answer(scoped,patient,label,allow_recorded_clock=True,choose=choose)
    if not result:
        if choice and (choice.pending or choice.selections):
            return choice.pending
        result=(latest_observations.recorded_comparison(query,patient,label)
                or latest_observations.answer(query,patient))
    if result and question!=scoped and result['answer']['status']=='answered':
        result['question']=question
        answer_release.bind_computation(question,result,result['planner_receipt']['final_tier'],[patient])
    return result


def diagnostic_report(question, patient, trace, choice=None):
    matches=list(DIAGNOSTIC_REPORT.finditer(question))
    if len(matches)!=1 or original_chart_record.FHIR_REFERENCE.search(question):
        return None
    request=matches[0]
    status,role,modality=(part.casefold() if part else None for part in request.groups())
    if not re.search(r'\b(?:assessment|result|impression|conclusion|status|findings?)\b',question,re.I):
        return None
    wording=DIAGNOSTIC_REPORT.sub('',question)
    if not primary_findings.covers(wording,'already include includes included final assessment result impression conclusion status radiologist '
            'want wanted done next recommended recommend recommendation report point link cite exact original source '
            'say read findings found documented recorded current version'):
        return None
    window=date_filter(question)
    if window is None:
        return None
    day,monthday=window
    if not status and not day and not monthday:
        return None
    sql="""SELECT json_extract(payload,'$.source_fhir_reference') AS source,
                  json_extract(payload,'$.name') AS name,json_extract(payload,'$.conclusion') AS conclusion,
                  coalesce(json_extract(payload,'$.source_fhir_event_time'),event_date) AS report_time,
                  json_extract(payload,'$.source_fhir_status') AS report_status
           FROM record WHERE patient_id=:patient AND stream='diagnostic_test_reports'
             AND json_extract(payload,'$.source_fhir_reference') LIKE 'DiagnosticReport/%'
             AND lower(json_extract(payload,'$.source_fhir_status')) IN (SELECT value FROM json_each(:statuses))
             AND (:day IS NULL OR event_date=:day) AND (:monthday IS NULL OR substr(event_date,6)=:monthday)
           ORDER BY event_date,record_id LIMIT 65"""
    args={'patient':patient,'day':day,'monthday':monthday,'statuses':json.dumps((status,) if status else REPORT_STATUSES)}
    try:
        with closing(store.connect(cohort=[patient])) as db:
            rows=primary_findings.read(db,sql,args,[patient])
    except sqlite3.OperationalError:
        return None
    modality=modality.replace('x-ray','x ray')
    aliases=('mammogram','mammography') if modality in ('mammogram','mammography') else (modality,)
    if modality in ('chest x ray','chest radiograph'):
        aliases=('chest x ray','chest radiograph')
    candidates=[row for row in rows if row[1]
                and any(re.search(r'\b'+re.escape(alias)+r'\b',row[1].casefold().replace('x-ray','x ray')) for alias in aliases)
                and (not role or role in row[1].casefold().split())]
    if len(rows)==65:
        return choice.unresolved('Specify the full report date or the exact report ID to narrow this question.') if choice else None
    if len(candidates)>1 and choice:
        chosen=choice.choose(f'report:{modality}', f'Which {request[0]} report did you mean?',
            'More than one current report matches the chart details in your question.',
            [(f'{name} · {stamp} · {recorded_status} · {ref}',ref)
             for ref,name,_,stamp,recorded_status in candidates])
        if chosen is None:
            return choice.pending
        candidates=[row for row in candidates if row[0]==chosen]
    if len(candidates)!=1:
        return None
    ref,_,conclusion,_,_=candidates[0]
    if re.search(r'\b(?:next|recommend\w*)\b',question,re.I) and not re.search(
            r'\b(?:recommend\w*|advise\w*|suggest\w*)\b',conclusion or '',re.I):
        return None
    if not conclusion and not choice:
        return None
    if ask_context.bind_execution_scope('diagnostic_report',patient=patient,source_reference=ref,report_date=day,
                                        calendar_month_day=monthday):
        return None
    return original_chart_record.received_fhir_resource(
        f'Cite the recorded status and conclusion in {ref}.',patient,trace,named=True,
        report_version=bool(re.search(r'\bversion\b',wording,re.I)))


def bounded_assessment(question, note, name):
    lines=note_sentences.split(note['text'],uppercase_start=True)
    if name=='procedure_hold_call':
        if not primary_findings.covers(question,'before tell patient hold apixaban rivaroxaban warfarin dabigatran '
                'edoxaban anticoagulation anticoagulant endoscopy chart actually hold instruction information info '
                'details procedure date team ask request requested us send first cite call exact source note'):
            return None
        matched=[line for line in lines if HOLD_CALL_FINDING.fullmatch(line)]
        if any(line not in matched and re.search(r'\b(?:hold|stop|pause|interrupt|withhold)\b',line,re.I) for line in lines):
            return None
        return exact_note.quoted_sentence(note,matched[0])['findings'] if len(matched)==1 else None
    if not primary_findings.covers(question,'home ambulatory oxygen assessment saturation spo2 rest resting '
            'versus vs walk walking room air change changed much reading oxygen with on compared original cite'):
        return None
    measurements=[]
    for pattern in (REST_SATURATION,WALKING_AIR,WALKING_OXYGEN):
        matches=[(line,int(found[1])) for line in lines if (found:=pattern.fullmatch(line))]
        if len(matches)!=1 or not 0<=matches[0][1]<=100:
            return None
        measurements.append(matches[0])
    chosen={line for line,_ in measurements}
    if any(line not in chosen and '%' in line and re.search(r'\b(?:saturation|SpO2)\b',line,re.I) for line in lines):
        return None
    findings=[finding for quote,_ in measurements for finding in exact_note.quoted_sentence(note,quote)['findings']]
    if re.search(r'\b(?:change|changed)\b',question,re.I):
        before,after=measurements[1:]
        findings.append({'finding':f'Walking saturation changed by {after[1]-before[1]:+d} percentage points with oxygen.',
                         'sources':[{'record_id':note['record_id'],'field':'text','quote':span} for span,_ in (before,after)]})
    return findings


def narrative(question, patient, chart, trace):
    if not (NOTE_WORDS.search(question) or NOTE_TARGET.search(question)) or exact_note.DIRECT_NOTE_ID.search(question):
        return None
    matching=[row for row in NOTE_INTENTS if re.search(row[1],question,re.I|re.S)]
    if len(matching)!=1:
        return None
    name,_,title,required=matching[0]
    window=date_filter(question)
    if window is None:
        return None
    day,monthday=window
    if (re.search(r'\b(?:prior|previous|earlier|latest|last|yesterday|today)\b',question,re.I) and not any(window)
            or (name!='home_oxygen_assessment' and exact_note.compares_notes(question))):
        return None
    sql="""SELECT record_id,event_date,coalesce(json_extract(payload,'$.source_document_title'),
              json_extract(payload,'$.title'),json_extract(payload,'$.note_type'),''),
              json_extract(payload,'$.text'),
              coalesce(json_extract(payload,'$.source_document_id'),json_extract(payload,'$.note_id'),record_id)
           FROM record WHERE patient_id=:patient AND stream='notes'
              AND (:day IS NULL OR event_date=:day) AND (:monthday IS NULL OR substr(event_date,6)=:monthday)
              AND json_type(payload,'$.text')='text' ORDER BY event_date,record_id LIMIT 81"""
    args={'patient':patient,'day':day,'monthday':monthday}
    if ask_context.bind_execution_scope('ordinary_chart_note',patient=patient,note_date=day,calendar_month_day=monthday):
        return None
    with closing(sqlite3.connect(chart.resolve().as_uri()+'?mode=ro',uri=True)) as db:
        rows=db.execute(sql,args).fetchall()
    if len(rows)>=81:
        return None
    selected=[r for r in rows if re.search(title,r[2],re.I)]
    if len(selected)!=1:
        return None
    columns=['record_id','date','title','text','source_id']
    note=dict(zip(columns,selected[0]))
    reads=[{'id':1,'sql':sql,'columns':columns,'rows':selected}]
    ask_context.query_result(sql,args,columns,selected,[patient])
    trace.append({'component':'scoped_sql','candidate_notes':len(rows),'selected_note':note['record_id'],'task':name})
    if len(note['text'])>3500 or not _contains(note['text'],required):
        return None

    if name in ('home_oxygen_assessment','procedure_hold_call'):
        findings=bounded_assessment(question,note,name)
        if findings is None:
            return None
        result=exact_note.deliver(question+' Cite the original note.',patient,chart,reads,
                                 {'findings':findings,'missing':[]},trace,False)
        if result is not None:
            result['planner_receipt']['final_tier']='ordinary_chart_note'
        return result

    # For a short narrative with a status boundary, let the local specialist
    # identify the exact clauses. System One must agree before a model-selected
    # subset may replace the complete original short note.
    spans=note_sentences.split(note['text'],uppercase_start=True)
    spans=[line for line in spans if line.endswith(('.', '?', '!'))
           and any(re.search(pattern,line,re.I) for pattern in required)]
    if name=='nursing_handoff':
        spans=[line for line in spans if re.search(r'\b(?:oxygen|room air|liters?|l/min)\b',line,re.I)]
    if name=='discharge_plan':
        spans.extend(line for line in note_sentences.split(note['text'])
                     if re.search(r'\b(?:at discharge|as of discharge)\b.{0,100}\b(?:neither|not yet|pending)\b',line,re.I)
                     and line.endswith(('.', '?', '!')) and line not in spans)
    if not spans or len(spans)>8 or any(len(line)>500 for line in spans):
        return None
    if name=='demonstrated_teaching' and (
            not any(re.search(required[0],line,re.I) and not re.search(required[1],line,re.I) for line in spans)
            or not any(re.search(required[1],line,re.I) for line in spans)):
        return None
    if name=='reconciliation' and re.search(r'\bwhy\b',question,re.I):
        if not re.search(r'\b(?:held|withheld|not given)\b[^.!?]{0,100}\b(?:while|because|due to|for)\b',note['text'],re.I):
            return None
    if name in ('transport_follow_through','referral_follow_through','reconciliation'):
        from . import medgemma_evidence
        ranked=[]
        if environ.get('AGERE_TIERED_LOCAL')=='on':
            try:
                ranks, trace_note=exact_note.passages(question,[note])
                ranked=[item['text'] for item in ranks]
                trace.append({'component':'local_qwen',**trace_note})
            except (ImportError,OSError,RuntimeError,ValueError,TypeError) as error:
                trace.append({'component':'local_qwen','status':'unavailable','reason':type(error).__name__})
        proposal=medgemma_evidence.checked(question,[note],note['date'],trace,ranked_passages=ranked)
        proposed=[quote for _,_,quote in (proposal or ())]
        if proposed and _contains(' '.join(proposed),required):
            # A local reviewer should not turn a booked-but-unconfirmed event
            # into a completion simply by omitting its documented qualifier.
            qualifiers=[line for line in spans if re.search(r'\b(?:no|not|never|unconfirmed)\b',line,re.I)]
            spans=list(dict.fromkeys([*proposed,*qualifiers]))
    if not _contains(' '.join(spans),required):
        return None
    findings=[finding for line in spans for finding in exact_note.quoted_sentence(note,line)['findings']]
    result=exact_note.deliver(question+' Cite the original note.',patient,chart,reads,
                              {'findings':findings,'missing':[]},trace,False)
    if result is not None:
        result['planner_receipt']['final_tier']='ordinary_chart_note'
    return result


def answer(question, patient, chart, trace, choice=None):
    if UNSUPPORTED.search(question):
        return None
    result = (administration(question,patient,trace) or diagnostic_report(question,patient,trace,choice)
              or narrative(question,patient,chart,trace))
    if result is None and NOTE_TARGET.search(question) and not exact_note.compares_notes(question):
        result = exact_note.answer(question,patient,chart,trace,local_only=True,ordinary=True)
    if result and result['answer']['status']=='answered':
        result['question']=question
        operation=result['planner_receipt']['final_tier']
        answer_release.bind_computation(question,result,operation,[patient])
        if not any(row.get('component') in ('scoped_sql','original_fhir_record') for row in trace):
            trace.append({'component':'scoped_sql','task':operation,'outcome':'verified'})
    return result
