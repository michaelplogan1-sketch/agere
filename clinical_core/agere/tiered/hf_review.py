"""Candidate for a facility-scoped HFrEF discharge medication review."""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date
import json
import re
import time

from . import knowledge, models, store

# This contract binds the review and the dependent counts/citations as one request.
# Other HFrEF questions, including fill history and individual optimization, keep their existing paths.
SCOPE = re.compile(
    r'^For patients with source-documented HFrEF or systolic heart failure and any local clinical note at '
    r'(?P<facility>[A-Z0-9-]+) from (?P<start>\d{4}-\d{2}-\d{2}) through (?P<end>\d{4}-\d{2}-\d{2}), '
    r'which of the four GDMT pillars were missing at their latest documented discharge medication reconciliation in that period\?',
    re.IGNORECASE,
)
REVIEW_DETAILS = (
    'In the chart, use the local discharge summary and same-encounter clinical notes through that review, with '
    'linked orders as corroboration. Include received notes with no recorded signature status and exclude '
    'explicitly draft or void notes. Establish systolic HF from diagnoses at or before the review, or at or '
    'before the final in-period local note if no review. Show all eligible patient IDs, discharge review dates '
    'and source note IDs, including patients with no review. For each reviewed patient distinguish present, '
    'missing and uncertain for ARNI/ACE inhibitor/ARB, evidence-based beta blocker, MRA, and SGLT2 inhibitor, '
    'with counts by pillar. For a missing pillar, give only the documented reason for that pillar and cite the '
    'dated note and quote. Call out unclear cases. Do not infer a chronic regimen from an inpatient order, a '
    'fill, unnamed home medicines, or an abnormal laboratory result.'
)
PILLARS = ('RASi', 'beta blocker', 'MRA', 'SGLT2 inhibitor')
STATES = ('present', 'missing', 'uncertain')
MAX_NOTES = 80
MAX_CHARS = 40_000
COMPLETED = re.compile(r"(?im)(?:^|(?<=[.!?])\s+)(?P<quote>(?:(?:reported |home )*medications? (?:were )?"
                       r"reconciled|medication reconciliation (?:was )?completed)(?=[.;])[^.\n]*\.)")

NOTE_SQL = """WITH scoped_notes AS (
    SELECT patient_id, record_id, event_date, encounter_id, note_type, note_status
    FROM clinical_note
    WHERE organization_id = :facility AND event_date BETWEEN :start AND :end
      AND available_date <= :as_of
      AND lower(coalesce(note_status, '')) NOT IN ('draft', 'void')
), local_patients AS (
    SELECT patient_id, MAX(event_date) AS last_note FROM scoped_notes GROUP BY patient_id
), diagnoses AS (
    SELECT c.patient_id, MIN(c.event_date) AS diagnosed
    FROM condition c JOIN local_patients p ON c.patient_id=p.patient_id
    WHERE c.concept = 'heart_failure_reduced_ef' AND c.is_diagnosis = 1
      AND c.available_date <= :as_of AND c.event_date <= p.last_note
    GROUP BY c.patient_id
)
SELECT n.*, d.diagnosed
FROM scoped_notes n JOIN diagnoses d ON n.patient_id = d.patient_id
ORDER BY n.patient_id, n.event_date, n.record_id LIMIT :limit"""

ORDER_SQL = """SELECT record_id, drug_name, ordered_date
FROM prescription
WHERE patient_id = :patient AND encounter_id = :encounter
  AND ordered_date <= :review_date AND available_date <= :as_of
ORDER BY ordered_date, record_id LIMIT :limit"""

READER = """Read chart evidence for a discharge medication reconciliation audit. Return JSON with one entry per
given patient in {"patients":[...]}. Each entry is {"patient_id": "...", "review_id": null, "review_quote": null,
"pillars": {}} when no local discharge summary documents a completed medication review. A recommendation
to reconcile later or a statement that no medications changed is not a completed review. If a note has a
completed_review marker, its chart explicitly documents that reconciliation happened. This remains a review
even if medication labels still need confirmation or a follow-up is planned. Use the latest marked note
if present and copy its marker as review_quote. Unnamed medications can make all four statuses uncertain.
Otherwise choose
the latest qualifying discharge summary with a date on or after the HFrEF diagnosis and quote the reconciliation
statement verbatim. Assess only that same encounter through the selected review. Linked orders may corroborate
but cannot establish the chronic regimen. Return exactly four pillar keys: RASi, beta blocker, MRA, SGLT2 inhibitor.
Each maps to {"status":"present|missing|uncertain","note_id":null,"quote":null,"reason_quote":null}.
Present requires the dated documented regimen to affirm that a qualifying agent is active. Missing requires a
sufficiently complete reconciliation showing the pillar absent, or an explicit decision covering the whole pillar.
One agent held while another agent in the same pillar is active is present. Other beta blockers and metoprolol of
unspecified formulation do not establish the evidence-based beta blocker pillar. Use uncertain for incomplete or
conflicting evidence. Vitals, labs, short inpatient orders or unnamed home medications cannot prove absence.
Every present or missing judgment needs a verbatim quote and its note_id from the selected encounter.
For missing only, set reason_quote to a verbatim passage in that same cited note if it explicitly connects the
reason to that pillar's decision at this review. Otherwise use null. Never infer a reason from abnormal labs,
assign a reason across pillars, or apply an earlier encounter's decision. Output JSON only."""


def scope(question):
    text = ' '.join(question.split())
    match = SCOPE.match(text)
    if not match or text[match.end():].strip().casefold() not in ('', REVIEW_DETAILS.casefold()):
        return None
    fields = match.groupdict()
    try:
        start, end = date.fromisoformat(fields['start']), date.fromisoformat(fields['end'])
    except ValueError:
        return None
    if not 0 <= (end - start).days <= 731:
        return None
    return {**fields, 'facility': fields['facility'].upper()}


def _select(db, fields):
    as_of = store.as_of(db)
    if fields['end'] > as_of:
        return None
    cols, rows = store.run(NOTE_SQL, {**fields, 'as_of': as_of, 'limit': MAX_NOTES + 1}, db)
    if not rows or len(rows) > MAX_NOTES:
        return None
    notes = [dict(zip(cols, row)) for row in rows]
    bodies = store.texts([note['record_id'] for note in notes], db)
    if any(not bodies.get(note['record_id'], {}).get('text', '').strip() for note in notes):
        return None
    chart = defaultdict(list)
    for note in notes:
        note['text'] = bodies[note['record_id']]['text']
        chart[note['patient_id']].append(note)
        if note['note_type'] == 'discharge_summary' and note['encounter_id']:
            completed = COMPLETED.search(note['text'])
            if completed and note['event_date'] >= note['diagnosed']:
                note['completed_review'] = completed['quote']
            cols, orders = store.run(ORDER_SQL, {'patient':note['patient_id'], 'encounter':note['encounter_id'],
                                               'review_date':note['event_date'], 'as_of':as_of, 'limit':MAX_NOTES + 1}, db)
            if len(orders) > MAX_NOTES:
                return None
            note['linked_orders'] = [dict(zip(cols, row)) for row in orders]
    return chart


def _quoted(quote, note):
    return isinstance(quote, str) and bool(quote.strip()) and quote in note['text']


def _rows(reported, chart):
    """Bind model judgments to served source notes and reject missing, extra or ungrounded fields."""
    if not isinstance(reported, list) or len(reported) != len(chart):
        return None
    seen, rows, sources = set(), [], set()
    for report in reported:
        if not isinstance(report, dict):
            return None
        patient = report.get('patient_id')
        if not isinstance(patient, str) or patient not in chart or patient in seen:
            return None
        seen.add(patient)
        notes = {n['record_id']:n for n in chart[patient]}
        pillars = report.get('pillars')
        review_id = report.get('review_id')
        marked = [n for n in notes.values() if n.get('completed_review')]
        if marked and review_id != marked[-1]['record_id']:
            return None
        if review_id is None and pillars == {} and report.get('review_quote') is None:
            rows.append({'patient_id':patient, 'review_status':'no documented reconciliation',
                         'review_date':None, 'review_note_id':None, 'review_quote':None, 'pillar':None,
                         'status':None, 'evidence_note_id':None, 'evidence_date':None, 'evidence_quote':None, 'reason':None, 'reason_status':None})
            continue
        if not isinstance(review_id, str) or not isinstance(pillars, dict) or set(pillars) != set(PILLARS):
            return None
        review = notes.get(review_id)
        if (not review or review['note_type'] != 'discharge_summary' or not review['encounter_id']
                or review['event_date'] < review['diagnosed'] or not _quoted(report.get('review_quote'), review)):
            return None
        same_encounter = {rid:n for rid, n in notes.items()
                          if n['encounter_id'] == review['encounter_id'] and n['event_date'] <= review['event_date']}
        sources.add(review_id)
        for pillar in PILLARS:
            item = pillars[pillar]
            if not isinstance(item, dict) or item.get('status') not in STATES:
                return None
            status, note_id, quote, reason = (item.get(k) for k in ('status', 'note_id', 'quote', 'reason_quote'))
            if note_id is not None and not isinstance(note_id, str):
                return None
            evidence = same_encounter.get(note_id)
            if status != 'uncertain' or note_id is not None or quote is not None:
                if not evidence or not _quoted(quote, evidence):
                    return None
                sources.add(note_id)
            if reason is not None and (status != 'missing' or not evidence or not _quoted(reason, evidence)):
                return None
            rows.append({'patient_id':patient,'review_status':'review documented', 'review_date':review['event_date'],
                         'review_note_id':review_id, 'review_quote':report['review_quote'], 'pillar':pillar,
                         'status':status, 'evidence_note_id':note_id, 'evidence_date':evidence['event_date'] if evidence else None,
                         'evidence_quote':quote, 'reason':reason,
                         'reason_status':('documented' if reason else 'no explicit reason found') if status == 'missing' else None})
    return sorted(rows, key=lambda r: r['patient_id']), sorted(sources)


def run(question, fields, seconds, reader=None):
    """Return the bound read and its usage, declining to the ordinary route when evidence is incomplete."""
    if store.mapping() or store.foreign():
        return None, None
    started = time.monotonic()
    try:
        with closing(store.connect()) as db:
            chart = _select(db, fields)
    except store.RecipeError:
        return None, None
    if chart is None:
        return None, None
    packet = json.dumps(chart, ensure_ascii=False)
    remaining = seconds - (time.monotonic() - started)
    if len(packet) > MAX_CHARS or remaining < 10:
        return None, None
    reader = reader or models._claude
    try:
        text, usage = reader(models.SLM, READER + '\n\n' + knowledge.block(question), packet, timeout=int(remaining))
    except models.ProviderUnavailable:
        return None, {'tier':'read', 'outcome':'reader_unavailable', 'model':models.SLM, 'usd':None, 'tokens':None}
    try:
        parsed = models._json(text)
        bound = _rows(parsed.get('patients'), chart) if isinstance(parsed, dict) else None
    except ValueError:
        bound = None
    step = {**usage, 'tier':'read', 'outcome':'bound' if bound else 'source_binding_failed'}
    if not bound:
        return None, step

    rows, sources = bound
    reviewed = len({row['patient_id'] for row in rows if row['review_note_id']})
    counts = {pillar:dict.fromkeys(STATES, 0) for pillar in PILLARS}
    for (pillar, status), total in Counter((row['pillar'], row['status']) for row in rows if row['pillar']).items():
        counts[pillar][status] = total
    note_ids = [note['record_id'] for notes in chart.values() for note in notes]
    review_gaps = len(chart) - reviewed
    limit = 'The statuses describe the regimen documented at discharge. Incomplete evidence remains uncertain.'
    if any(not note['note_status'] for notes in chart.values() for note in notes):
        limit += ' Some received notes lack recorded signature status.'
    return {'eligible':len(chart), 'reviewed':reviewed, 'no_review':review_gaps, 'counts':counts, 'rows':rows,
            'sources':sources, 'note_ids':note_ids, 'limitation':limit, 'seconds':round(time.monotonic()-started, 2)}, step
