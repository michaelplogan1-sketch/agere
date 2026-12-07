"""Resolve patient-facing citations to exact records from the chart reads."""

from contextlib import closing
import json
import re
import sqlite3


INSTRUCTIONS = """Return one JSON object with findings and missing; do not return an answer or read-number citations.
Each finding is {"finding":"one distinct, patient-facing claim","sources":[{"record_id":"the actual record_id",
"field":"the exact payload field name","quote":"a short literal excerpt from that field"}]}.
Include record_id in every source query. Use one finding per requested item; for a medication list, make each
medication its own finding with its name, role and documented directions. Use a separate finding for a
conflict or other decision. Cite the dated original note or order that supports the claim. For a note,
select a literal excerpt of its text. For an order, quote its sig, directions_text, status or other exact
field. Cite all records needed to support a conflict. Use the discharge note for discharge intent and
distinguish later orders and actual administration. Quotes must be contiguous text from a field you read;
do not paraphrase, combine fields, or use ellipses. List genuinely unresolved details in missing.
Limit missing to parts of the question that are still open. Omit unrelated information such as pharmacy
fills or course duration unless requested. A stopped order and a discharge plan are distinct evidence.
A discharge summary may list as-needed medicines as options. Say "listed as needed" or "listed as
an as-needed option" when the evidence is a medication list and any cited order is completed,
stopped, or historical. Say "prescribed at discharge" only when the cited evidence supports a
discharge prescription. Preserve wording such as "and/or" when the note presents alternatives.
If the question needs clarification, return clarify and choices instead."""

AS_NEEDED = re.compile(r'\b(?:as needed|PRN)\b', re.I)
DISCHARGE_SUMMARY = re.compile(r'\bdischarge[ _-]+summary\b', re.I)


def requested(question):
    resource = r'notes?|orders?|records?|documents?|observations?|reports?|administrations?|stud(?:y|ies)|specimens?'
    return bool(re.search(r"\b(?:cite|citations?|source\s+references?)\b[^.!?\n]{0,140}"
                          r"\b(?:"+resource+r"\b|(?:DocumentReference|Observation|MedicationRequest|DiagnosticReport|"
                          r"MedicationAdministration|ImagingStudy|ServiceRequest|Specimen)/[a-z0-9.-])"
                          r"|\b(?:"+resource+r")\s+(?:citations?|source references?)\b", question, re.I))


def _quote(value, words):
    if not isinstance(value, str) or not isinstance(words, str) or not 1 <= len(words.strip()) <= 600:
        return None
    match = re.search(re.escape(" ".join(words.split())), " ".join(value.split()), re.I)
    return match.group() if match else None


def _discharge_wording(finding, sources, orders):
    """A cited PRN list entry establishes listed use, not a new prescription."""
    if not AS_NEEDED.search(finding) or not re.search(r'\bdischarge\b', finding, re.I):
        return finding
    list_dates = {source['date'] for source in sources
                  if DISCHARGE_SUMMARY.search(source['title']) and AS_NEEDED.search(source['excerpt'])
                  and not re.search(r'\bprescrib(?:ed|es|ing)\b', source['excerpt'], re.I)}
    if not list_dates:
        return finding
    if any(status == 'active' and date in list_dates and drug
           and re.search(r'\b'+re.escape(drug)+r'\b', finding, re.I)
           for status, date, drug in orders):
        return finding
    return re.sub(r'\b(was|were) (?:newly )?prescribed\b', r'\1 listed', finding, flags=re.I)


def bind(chart, patient, result, reads):
    """Validate each cited excerpt against the patient and returned record IDs."""
    observed = set()
    for read in reads:
        columns = read.get('columns', [])
        if 'record_id' in columns:
            idx = columns.index('record_id')
            observed.update(row[idx] for row in read['rows'] if isinstance(row[idx], str))
    proposed = result.get('findings')
    missing = result.get('missing')
    if not isinstance(missing, list):
        missing = []
    missing = [item for item in missing if isinstance(item, str) and item.strip()]
    if not isinstance(proposed, list) or not proposed or len(proposed) > 40:
        return [], [], [*missing, 'Exact chart citations could not be verified.']

    findings, citations, numbers, cached = [], [], {}, {}
    with closing(sqlite3.connect(chart.as_uri() + '?mode=ro', uri=True)) as db:
        for item in proposed:
            if not isinstance(item, dict):
                continue
            finding, refs = item.get('finding'), item.get('sources')
            if (not isinstance(finding, str) or not finding.strip() or re.search(r'\[\d+\]', finding)
                    or not isinstance(refs, list) or not 1 <= len(refs) <= 8):
                continue
            sources, orders = [], []
            for ref in refs:
                if not isinstance(ref, dict):
                    break
                rid, field = ref.get('record_id'), ref.get('field')
                if not isinstance(rid, str) or rid not in observed or not isinstance(field, str):
                    break
                field = field.removeprefix('payload.').removeprefix('$.')
                if field.startswith('_') or field in {'patient_id', 'record_id', 'source_patient_id', 'encounter_id'}:
                    break
                if rid not in cached:
                    cached[rid] = db.execute(
                        'SELECT stream, event_date, recorded_date, payload FROM record WHERE patient_id=? AND record_id=?',
                        (patient, rid),
                    ).fetchone()
                row = cached[rid]
                if not row:
                    break
                stream, date, recorded, blob = row
                try:
                    payload = json.loads(blob)
                except (TypeError, ValueError):
                    break
                excerpt = _quote(payload.get(field) if isinstance(payload, dict) else None, ref.get('quote'))
                if not excerpt:
                    break
                label = (payload.get('title') or payload.get('note_type') or payload.get('medication_name')
                         or payload.get('drug_name') or payload.get('name') or stream.replace('_', ' '))
                source_id = (payload.get('source_fhir_reference') or payload.get('source_document_id') or payload.get('note_id')
                             or payload.get('prescription_id') or payload.get('id') or rid)
                sources.append({'record_id': rid, 'date': date or recorded, 'title': label, 'source_id': source_id,
                                'file': payload.get('source_document_file'), 'field': field, 'excerpt': excerpt})
                if stream in {'medication_orders', 'prescriptions'}:
                    orders.append((payload.get('order_status') or payload.get('status'), date or recorded,
                                   payload.get('medication_name') or payload.get('drug_name')))
            if len(sources) != len(refs):
                continue
            indexes = []
            for source in sources:
                key = (source['record_id'], source['field'], source['excerpt'])
                if key not in numbers:
                    numbers[key] = len(citations) + 1
                    citations.append({'number': numbers[key], **source})
                indexes.append(numbers[key])
            findings.append({'finding': _discharge_wording(finding.strip(), sources, orders),
                             'citations': list(dict.fromkeys(indexes))})
    if len(findings) < len(proposed):
        missing.append(f'Exact chart citations could not be verified for {len(proposed) - len(findings)} proposed findings.')
    return findings, citations, list(dict.fromkeys(missing))
