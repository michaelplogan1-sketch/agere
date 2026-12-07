"""Reconcile a bounded population of dated documentary assertions to independently observed events."""
from datetime import date
import json
import os
import re

from ..clinical import ask_context
from . import bound_evidence, models, read, store

_ED_WORDS = re.compile(r'\bemergency (?:department|room|unit|visit)|\b(?:ED|A&E)\b|\bER (?:visit|for|with|on)', re.I)
_DATE = re.compile(r'\b\d{4}-\d{2}-\d{2}\b')


def reconcile(question, selection, db, steps):
    q = question.casefold()
    tolerance = re.search(r'within (a|one|\d{1,2}) (?:calendar )?days? of (?:the |that )?stated date', q)
    if not (tolerance and 'clinic note' in q and ('emergency department' in q or 'emergency room' in q)
            and 'stated date' in q and 'claim' in q and 'any payer' in q
            and 'current' in q and 'counted' in q and re.search(r'final[- ]paid', q)):
        return None
    # The source distinguishes clinic notes from telephone messages. Preserve the
    # complete selection before inferring any document-negative count.
    indices = {c:selection['columns'].index(c) for c in ('record_id','patient_id','stream')}
    people = {row[indices['record_id']]: row[indices['patient_id']] for row in selection['rows']
              if row[indices['stream']]=='notes'}
    if not 0 < len(people) <= read.MAX_DOCUMENTS:
        return None
    notes = store.texts(list(people), db)
    criterion = ('Does this clinic note affirm that the patient attended an emergency department or ER on a '
                 'specific, stated date? Copy the event wording and its stated date together. A medication '
                 'suffix, future advice, negation and events in relatives do not establish attendance.')
    results, reads = read.scoped_note_findings(notes,criterion,as_of=store.as_of(db),
            ledger=os.environ.get('AGERE_TIERED_S1_LEDGER') or os.environ.get('AGERE_LEDGER_PATH'),
            review_model=models.SLM,check_negative=lambda text: not _ED_WORDS.search(text))
    for step in reads:
        steps.append({**step, 'tier':'read', 'reader':'system1' if step['stage']=='note_screen' else 'model',
                      'tokens':step.get('tokens') or 0, 'usd':step.get('usd') or 0})
    rows, quotes, insufficient = [], [], 0
    for rid, person in people.items():
        finding = results.get(rid) or {}
        if finding.get('status') in ('no_qualifying_statement','frontier_draft_no_statement'):
            continue
        quote = finding.get('quote') or ''
        dates = set(_DATE.findall(quote))
        if len(dates) != 1:
            insufficient += 1
            continue
        day = dates.pop()
        try:
            date.fromisoformat(day)
        except ValueError:
            insufficient += 1
            continue
        rows.append([rid,person,day])
        quotes.append({'record_id':rid,'quote':quote,'date':notes[rid].get('event_date')})
    if quotes:
        ask_context.remember('note_passages',{'passages':quotes})
    ask_context.remember('document_review_coverage',{'selected':len(people),'with_dated_assertion':len(rows),
                         'unresolved':insufficient,'source':'clinic notes in the authorized member month'})
    days = 1 if tolerance[1] in ('a','one') else int(tolerance[1])
    sql = """WITH reviewed AS (SELECT json_extract(value,'$[0]') AS record_id,
        json_extract(value,'$[1]') AS patient_id, json_extract(value,'$[2]') AS stated_date FROM json_each(:agere_rows_document_events)),
        dated AS (SELECT DISTINCT r.record_id,r.patient_id,r.stated_date FROM reviewed r
            JOIN ask_member_source_record src ON src.record_id=r.record_id AND src.patient_id=r.patient_id
            WHERE src.attribution_payer_id=:payer AND src.stream='notes'
              AND src.event_date BETWEEN :first_day AND :last_day),
        linked AS (SELECT d.*, EXISTS(SELECT 1 FROM visit_group v WHERE v.patient_id=d.patient_id
           AND v.has_ed=1 AND abs(julianday(date(v.start_date))-julianday(d.stated_date))<=:days) AS ed_match
           FROM dated d)
        SELECT :selected AS selected_notes, count(*) AS dated_positive_notes, count(DISTINCT patient_id) AS distinct_people,
        count(*) FILTER (WHERE ed_match=1) AS notes_with_ed_visit,
        count(*) FILTER (WHERE ed_match=0) AS notes_without_ed_visit,
        count(*) FILTER (WHERE ed_match=0 AND EXISTS(SELECT 1 FROM payer_claim c WHERE c.patient_id=linked.patient_id
            AND linked.stated_date BETWEEN c.service_from AND c.service_to AND c.counts_in_metrics=1
            AND c.version_status='current' AND lower(c.final_status)='paid')) AS otherwise_matched_by_claim,
        :unresolved AS unresolved_notes FROM linked"""
    params={**selection['params'], 'agere_rows_document_events':json.dumps(rows), 'days':days, 'selected':len(people),'unresolved':insufficient}
    title = ('Clinic notes for '+selection['params']['payer']+' in the note month from '+selection['params']['first_day']
             +' through '+selection['params']['last_day']+'. Distinct notes with a documented dated ED visit, '
             f'linked to the person’s grouped ED visits within {days} calendar days and, for unmatched notes, '
             'to any payer’s current counted final-paid medical claim covering the stated service day.')
    pkt=bound_evidence.packet(db,title,sql,params)
    pkt['attribution_scope']={'payer':params['payer'],'start':params['first_day'],'end':params['last_day'],
                              'relations':['ask_member_source_record']}
    _,positives,patients,ed,unmatched,claims,unknown=pkt['rows'][0]
    pkt['computed_report']=(f'Of {len(people)} eligible clinic notes, {positives} document a dated emergency visit '
        f'for {patients} distinct people. {ed} notes match an ED visit; {unmatched} do not. Of those unmatched, '
        f'{claims} have a qualifying claim. {unknown} notes have unresolved readings. Missing links show what '
        'is absent under these source, date and status criteria. They cannot establish that care did not occur.')
    for evidence in quotes[:3]:
        pkt['computed_report'] += f' {evidence["record_id"]}: “{evidence["quote"]}”'
    if unknown:
        pkt['computed_report'] += ' Counts of confirmed findings are lower bounds because some notes could not be classified.'
        pkt['outstanding'] = 'Some document interpretations or dates remain unresolved.'
    return pkt
