"""Compute the requested contrast on its native event, then render the lead from its result row."""
import json
import re
import sqlite3
from contextlib import closing
from datetime import date

from ..clinical import answer_release, ask_context
from . import population_query, scoped_analytics, store, warehouse_gpt


def table(title, columns, rows):
    return dict(title=title, columns=columns, rows=[list(row) for row in rows])


def deliver(question, people, operation, finding, wording, explanation, tables, method, *, rows=(), unmet=()):
    """The visible lead and first evidence row consume the identical named values."""
    trace = dict(selected=operation, method=method, outcome='unverified' if unmet else 'executed')
    ask_context.remember('capability_dispatch', trace, cohort=people)
    result = dict(question=question, route='tiered_core', workflow=[], results=[], new_paid_api_calls=0,
        answer=dict(status='answered', answer_type='table', headline=explanation,
                    table=list(rows), evidence_tables=tables, show_evidence_with_answer=True,
                    facts={}, sources=[], grounding=[method], limitations=[]),
        graph=dict(interpretation=question, coverage='supported_observation', unmet_requirements=[], nodes=[]),
        planner_receipt=dict(route='tiered_core', final_tier=operation, tool_selection=trace, steps=[],
                             new_paid_api_calls=0, known_api_estimate_usd=0),
        planning_economics=dict(new_api_estimate_usd=0, known_api_estimate_usd=0, total_cost_known=True),
        tiered_core=dict(final_tier=operation, escalations=[]))
    if unmet:
        missing=list(unmet)
        result['answer'].update(status='partial',missing=missing)
        result['graph'].update(coverage='partial',unmet_requirements=missing)
    elif wording is None:
        answer_release.bind_computation(question, result, operation, people)
    else:
        answer_release.bind_primary_finding(question, result, operation, finding, wording, people)
    return result


def covers(question, concepts):
    # Leave added clinical requests, qualifiers and unbound named entities to the planner.
    grammar = """a an the my me i them it their that those this they were was is are did do does had have has
        what which who how many when any all each for from after before prior last earlier during on of
        in to with between as and or at by then through end per up but also if there be so these
        actually instead rather than about one something being ever never number give show say
        please some separately first new its into until get got may where person people patient patients s
        january february march april may june july august september october november december"""
    return set(re.findall(r'[a-z]+', question.lower())) <= set((grammar+' '+concepts).lower().split())


def read(db, sql, params, people=None):
    cursor = db.execute(sql, params)
    rows = cursor.fetchmany(2001)
    if len(rows) > 2000:
        raise OverflowError('Complete result exceeds synchronous evidence limit')
    ask_context.query_result(sql, params, [col[0] for col in cursor.description], rows, people)
    return rows


def visit_diagnoses(question, db):
    q = question.lower()
    if not re.search(r'after (?:their |the |each patient.s )?last kept',q) or not re.search(r'before (?:that |the )?(?:clinic|appointment)',q):return
    period = population_query.schedule_period(question)
    identifiers = re.findall(r'(?<![\w-])[\w]+(?:-[\w]+){2,}(?![\w-])', question)
    identifiers = [s for s in identifiers if not re.fullmatch(r'[\d-]+',s)]
    if len(identifiers)!=1 or not period or period[0]!=period[1]:
        return
    if not (re.search(r'last kept (?:visit|appointment)',q) and 'before' in q and
            re.search(r'(?:not .*cancelled|non[- ]cancelled|excluding cancel)',q)):
        return
    if not covers(question, 'clinic clinician appointments appointment that did not end cancelled non excluding scheduled schedule visits visit kept diagnoses diagnosis reached chart code label clinical date day became available no went recorded '+ ' '.join(re.findall('[a-z]+',identifiers[0].lower()))):
        return
    day = period[0]
    found = db.execute('SELECT DISTINCT clinician_id FROM clinician WHERE lower(clinician_id)=lower(?)', identifiers).fetchall()
    if len(found)!=1:
        return
    sql = """WITH scheduled AS (SELECT DISTINCT patient_id FROM appointment
               WHERE clinician_id=:clinician AND scheduled_date=:day AND final_status <> 'cancelled'),
             visit AS (SELECT s.patient_id, max(a.scheduled_date) AS last_kept FROM scheduled s
               LEFT JOIN appointment a ON a.patient_id=s.patient_id AND a.clinician_id=:clinician
                 AND a.kept=1 AND a.scheduled_date<:day GROUP BY s.patient_id),
             diagnosis AS (SELECT c.patient_id,coalesce(c.icd10,c.snomed,c.concept) code,c.label,c.diagnosis_date,
                  c.event_date,c.available_date,c.record_id,row_number() OVER
                  (PARTITION BY c.patient_id,coalesce(c.icd10,c.snomed,c.concept)
                   ORDER BY c.available_date,c.event_date,c.record_id) seq
               FROM condition c JOIN scheduled s ON s.patient_id=c.patient_id
               WHERE c.is_diagnosis=1 AND c.available_date<:day)
             SELECT v.patient_id,v.last_kept,d.code,d.label,d.diagnosis_date,d.event_date,d.available_date,d.record_id
             FROM visit v LEFT JOIN diagnosis d ON d.patient_id=v.patient_id AND d.seq=1
               AND (v.last_kept IS NULL OR d.available_date>v.last_kept)
             ORDER BY v.patient_id,d.available_date,d.code"""
    rows = read(db,sql,dict(day=day,clinician=found[0][0]))
    prior = [r for r in rows if r[1]]
    other = [r for r in rows if not r[1]]
    people = sorted({r[0] for r in other})
    findings = dict(scheduled=len({r[0] for r in rows}), without_prior=len(people),
                    with_prior=len({r[0] for r in prior}), new_diagnoses=sum(bool(r[-1]) for r in prior))
    label = ' ({patients})' if 0<len(people)<=10 else ''
    findings['patients'] = ', '.join(people) if len(people)<=10 else 'See patient table'
    wording = '{without_prior} of {scheduled} scheduled patients'+label+' had no earlier kept appointment with you. Among the {with_prior} with a prior kept appointment, {new_diagnoses} diagnoses first reached the chart before clinic day.'
    columns = ['Patient','Last kept appointment','Code','Label','Clinical date as documented','Event date','First available','Source record']
    return deliver(question,None,'first_available_after_kept_appointment',findings,wording,
        f'The schedule uses appointments on {day} with {found[0][0]} whose final status was not cancelled. '
        'For patients without an earlier kept appointment, the second patient table shows diagnoses already on file. '
        'A blank diagnosis means no qualifying dated record was found.',
        [table('Patients with an earlier kept appointment',columns,prior), table('Patients without an earlier kept appointment',columns,other)],
        'Noncancelled schedule, kept appointments with the same clinician, and first available dated diagnosis by patient and code.')


# Literal fragments are intentionally independent of inferred needs, polarity or screening labels.
ACCESS_WORDS = {'transport': ('transport',' ride'), 'housing': ('housing','homeless'),
                'food': ('food',), 'afford': ('afford',)}


def original_mentions(question, db):
    q = question.lower()
    period = scoped_analytics.calendar_period(question)
    if not period or not ('month' in q and 'attribut' in q and 'note' in q and 'mention' in q and 'no-show' in q):
        return
    payers = [r[0] for r in db.execute('SELECT DISTINCT payer_id FROM member_month WHERE payer_id IS NOT NULL')
              if any(re.search(r'(?<![\w-])'+re.escape(n)+r'(?![\w-])',q) for n in (r[0].lower(),r[0].lower().split('-')[-1]))]
    if len(payers)!=1:
        return
    if not covers(question,'notes note flag access problems line missed visits among attributed month mention transportation transport housing food unable afford appointment appointments no record recorded quote short original passages word search screening result means without keywords people two three four five one '+ ' '.join(re.findall('[a-z]+',payers[0].lower()))):
        return
    terms = [word for topic,words in ACCESS_WORDS.items() if topic in q for word in words]
    if not terms or re.search(r'\b(?:only|except|not|without mentioning)\b',q):
        return
    count = re.search(r'quote (?:up to )?(\d+|one|two|three|four|five)\b',q)
    take = 0
    if 'quote' in q:
        if not count: return
        number=count[1]
        take=int(number) if number.isdigit() else ['one','two','three','four','five'].index(number)+1
        if take>20:return
    sql = """WITH attributed AS (SELECT DISTINCT patient_id,month FROM member_month WHERE payer_id=?),
          original AS (SELECT r.record_id,r.patient_id,r.event_date,json_extract(r.payload,'$.text') body
            FROM record r JOIN attributed a ON a.patient_id=r.patient_id AND a.month=substr(r.event_date,1,7)
            WHERE r.stream='notes' AND r.event_date BETWEEN ? AND ? AND json_type(r.payload,'$.text')='text'),
          attendance AS (SELECT patient_id,max(ever_no_show) missed,count(*) appointments FROM appointment
            WHERE scheduled_date BETWEEN ? AND ? GROUP BY patient_id)
          SELECT o.record_id,o.patient_id,o.event_date,o.body,a.missed,a.appointments FROM original o
          LEFT JOIN attendance a ON a.patient_id=o.patient_id WHERE """+' OR '.join('instr(lower(body),?)>0' for _ in terms)+' ORDER BY o.event_date,o.record_id'
    params = (payers[0],*period,*period,*terms)
    raw=db.execute(sql, params).fetchmany(2001)
    if len(raw)>2000: raise OverflowError('Matched documents exceed synchronous evidence limit')
    # Retain document IDs and verbatim excerpts around the first match; never pass full notes to a model.
    examples=[]
    matched=[]
    attendance={}
    for rid,person,day,body,missed,appointments in raw:
        if appointments and missed is None:
            return
        attendance[person]=missed
        positions=[body.lower().find(t) for t in terms]
        start=min(p for p in positions if p>=0)
        matched.append([rid,person,day,missed])
        if len(examples)<take:
            examples.append([person,day,rid,body[max(0,start-50):start+90]])
    ask_context.remember('original_note_matches', dict(sql=sql, parameters=params, matched_records=[row[0] for row in matched]))
    findings=dict(notes=len(raw),people=len(attendance),ever_no_show=sum(v==1 for v in attendance.values()),
                  appointments_without_no_show=sum(v==0 for v in attendance.values()),no_appointment=sum(v is None for v in attendance.values()))
    method=f"Original text, {payers[0]} attribution in each note’s month, {period[0]} through {period[1]}. Case-insensitive fragments: "+', '.join(repr(k) for k in terms)+'.'
    return deliver(question,None,'attributed_original_word_search',findings,
        '{notes} notes from {people} people matched. Of those people, {ever_no_show} had a recorded no-show, {appointments_without_no_show} had appointments without a no-show, and {no_appointment} had no appointment record.',
        method+' A word can appear in a denial or in someone else’s history, and a different phrase can be missed. A match does not establish a positive screen or explain a missed visit.',
        [table('Original passages',['Patient','Note date','Record','Original passage'],examples),
         table('Matched source records',['Record','Patient','Note date','Ever recorded no-show in period'],matched)],method)


LITERAL_NOTE_PHRASE = re.compile(
    r'\b(?:contain(?:s|ed|ing)?|with) (?:the )?(?:exact )?(?:case[- ]sensitive )?(?:exact )?'
    r'(?:phrase|wording)\s+(?:"([^"\n]{3,140})"|“([^”\n]{3,140})”)', re.I)


def literal_note_counts(question, db):
    """Scan the received notes in the requested period for an explicitly literal phrase."""
    from .structured_workflows import period as reporting_period

    phrase = LITERAL_NOTE_PHRASE.search(question)
    if phrase is None or not re.search(r'\bcase[- ]sensitive\b', question, re.I):
        return None
    wording = LITERAL_NOTE_PHRASE.sub('contain the exact phrase',question,count=1)
    q = wording.casefold()
    if (not re.search(r'\b(?:how many|count|count of) (?:warehouse )?(?:received )?(?:clinical )?notes\b',q)
            or not re.search(r'\b(?:distinct|unique|count of) (?:patients|people)\b',q)
            or not covers(wording,'warehouse received clinical notes dated contain exact phrase distinct unique patients '
                          'match matched matching use case sensitive search original date dates event calendar year count counts '
                          'represented include cite sample examples cover')):
        return None
    period = reporting_period(q)
    if not period or period[1]>store.as_of(db):
        return None
    term = phrase[1] or phrase[2]
    params = dict(start=period[0],end=period[1],phrase=term)
    bound = """WITH notes AS (
        SELECT record_id,patient_id,event_date,
               CASE WHEN json_type(payload,'$.text')='text' THEN json_extract(payload,'$.text') END AS body
        FROM record WHERE stream='notes' AND event_date BETWEEN :start AND :end
    ), located AS (
        SELECT *,instr(body,:phrase) AS position FROM notes
    ) """
    totals = bound+"""SELECT count(*) AS received_notes,
                      count(CASE WHEN length(trim(body))>0 THEN 1 END) AS notes_with_received_text,
                      count(CASE WHEN position>0 THEN 1 END) AS matching_notes,
                      count(DISTINCT CASE WHEN position>0 THEN patient_id END) AS matching_people
                      FROM located"""
    (received, readable, matches, people), = read(db,totals,params)
    examples = read(db,bound+"""SELECT record_id,event_date,
                            substr(body,max(position-35,1),length(:phrase)+70) AS exact_source_span
                            FROM located WHERE position>0 ORDER BY event_date,record_id LIMIT 5""",params)
    method = (f'Case-sensitive literal search over all received note text by recorded event date, '
              f'{period[0]} through {period[1]}. Counts describe text occurrences.')
    unavailable = [f'{received-readable:,} notes had no received text to search.'] if readable<received else []
    return deliver(question,None,'complete_literal_note_search',
        {},None,
        f'{matches:,} notes from {people:,} distinct patients contain the exact phrase. '
        f'Text was present for {readable:,} of {received:,} received notes.',
        [table('Received note search',['Received notes','Notes with text','Matching notes','Distinct patients'],
               [(received,readable,matches,people)]),
         table('Exact original passages',['Source record','Event date','Verbatim passage'],examples)],
        method,unmet=unavailable)


def review_supply(question, db, patient):
    q = question.lower()
    review_month = re.search(r'(?:reviewed|review) in ([a-z]+ \d{4})\b',q)
    cutoff = re.search(r'(?:through|until) (?:the )?end of (\d{4})\b',q)
    if not review_month or not cutoff or not re.search(r'(?:ran out|gaps?|uncovered)',q):
        return
    period = scoped_analytics.calendar_period(review_month[1])
    if not period or period[0][:7]!=period[1][:7]:return
    end = cutoff[1]+'-12-31'
    if end<period[0]: return
    cohort=[patient]
    reviews=read(db,"""SELECT record_id,event_date,json_extract(payload,'$.entries') FROM record
                    WHERE patient_id=? AND stream='medication_review_decisions' AND event_date BETWEEN ? AND ?""",
                 (patient,*period),cohort)
    if len(reviews)!=1 or not reviews[0][2]:return
    rid,day,items=reviews[0]
    entries=json.loads(items)
    named={}
    for entry in entries:
        name=entry['medication_name'].lower()
        if re.search(r'(?<!\w)'+re.escape(name)+r'(?!\w)',q):
            if name in named:return
            named[name]=entry
    if not named or not covers(question,'medicines medications medication drugs reviewed review taken take took prescriptions prescription written ordered supply supplies ran out gap gaps uncovered days left before next fill fills filled stretches chart say reviewed end new actually '+ ' '.join(named)):
        return
    def names_in(label):
        return [n for n in named if re.search(r'(?<!\w)'+re.escape(n)+r'(?!\w)',(label or '').lower())]
    orders=read(db,"""SELECT drug_name,ordered_date,record_id,fill_status FROM prescription
                      WHERE patient_id=? AND ordered_date>? AND ordered_date<=? ORDER BY ordered_date,record_id""",
                (patient,day,end),cohort)
    fills=read(db,"""SELECT drug_name,fill_date,supply_end,days_supply,fill_id FROM fill
                     WHERE patient_id=? AND fill_date<=? ORDER BY fill_date,fill_id""",(patient,end),cohort)
    named_orders=[o for o in orders if names_in(o[0])]
    decisions=[]
    dispensed=[]
    intervals=[]
    summaries=[]
    for name,entry in sorted(named.items()):
        decisions.append([name,day,entry['current_use_statement'],entry['dispensing_label_available'],entry['disposition'],entry['prescriber_instruction_changed'],rid])
        latest_end=None
        gaps=[]
        for label,fill_date,supply_end,supply,fill_id in fills:
            if name not in names_in(label):continue
            if not supply_end or supply is None or supply<=0 or supply_end<fill_date:
                return  # An unknown duration can change the gap; hand the complete question back.
            if fill_date>day:
                gap=(date.fromisoformat(fill_date)-date.fromisoformat(latest_end)).days-1 if latest_end else None
                dispensed.append([name,fill_date,supply,supply_end,gap,fill_id])
                if gap is not None and gap>0:
                    gaps.append(gap)
                    intervals.append([name,latest_end,fill_date,gap,fill_id])
            latest_end=max(supply_end,latest_end or supply_end)
        summaries.append((', '.join(str(g) for g in gaps)+' days for '+name) if gaps else 'no documented between-fill gap for '+name)
    findings=dict(gaps=' and '.join(summaries),new_orders=len(named_orders),post_review_fills=len(dispensed))
    text = f'The {day} review recorded a historical dispensing label for each named medicine, uncertain current use, and unchanged prescriber instructions.' if all(
        e['dispensing_label_available'] is True and e['current_use_statement']=='current_use_uncertain' and
        e['prescriber_instruction_changed'] is False for e in named.values()) else f'The table gives the recorded decision for each medicine on {day}.'
    text+=' Dispensing shows supply. It does not establish whether you took a dose. Overlapping supplies are counted once, using the latest recorded supply end before each refill.'
    if dispensed:
        text+=f' The last recorded fill in the requested period was {max(row[1] for row in dispensed)}. Time after the last supply is not a measured gap between two fills.'
    return deliver(question,cohort,'review_to_dispensing_intervals',findings,
        'Your chart shows {gaps} between recorded supplies. After the review, the chart shows {new_orders} new prescriptions and {post_review_fills} fills for these medicines.',
        text,[table('Review decisions',['Medicine','Review date','Current use','Dispensing label available','Disposition','Prescriber changed instructions','Source record'],decisions),
              table('Post-review prescriptions',['Medicine','Order date','Order record','Fill status'],named_orders),
              table('Post-review fills',['Medicine','Fill date','Days supplied','Supply end','Days after prior supply (negative means overlap)','Fill record'],dispensed),
              table('Gaps bounded by two recorded supplies',['Medicine','Last day covered','Next fill','Uncovered days','Fill record'],intervals)],
        'Drug-specific review decisions, dated written orders and full same-patient, same-medicine dispensing history.')


def answer(question, patient=None):
    from . import population_breakdowns
    q=question.lower()
    breakdown=population_breakdowns.subject(question) if not patient else None
    if patient and re.search(r'\breview(?:ed)?\b',q) and re.search(r'\bfill(?:ed|s)?\b',q):
        operation=review_supply
    elif not patient and LITERAL_NOTE_PHRASE.search(question):
        operation=literal_note_counts
    elif not patient and 'attribut' in q and 'mention' in q and 'no-show' in q:
        operation=original_mentions
    elif not patient and 'diagnos' in q and 'kept' in q and 'schedul' in q:
        operation=visit_diagnoses
    elif breakdown:
        operation=population_breakdowns.RUN[breakdown]
    else:
        return
    people=[patient] if patient else None
    if not warehouse_gpt.registered_scope(people,personal=bool(patient)):return
    try:
        with closing(store.connect(cohort=people)) as db:
            return operation(question,db,patient) if patient else operation(question,db)
    except (sqlite3.DatabaseError, ValueError, TypeError, KeyError, OverflowError, store.RecipeError) as exc:
        ask_context.remember('native_finding_handoff',dict(operation=operation.__name__,reason=str(exc)[:180]),cohort=people)
        return None
