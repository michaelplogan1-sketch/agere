"""Select verifiable original evidence from bounded clinical note packets."""
import json
import os
import re
import subprocess
import time

from ..clinical import medgemma_model
from . import knowledge, note_sentences


_OUTLINE_MARKER = re.compile(r'(?:\d{1,3}|[A-Za-z]|[IVX]{2,6})[.)]')
_UNRANKED_NOTE_CHARS = 3500
_SCHEMA = json.dumps({
    'type': 'object', 'required': ['spans', 'complete'], 'additionalProperties': False,
    'properties': {
        'spans': {'type': 'array', 'items': {'type': 'integer'}, 'maxItems': 8},
        'complete': {'type': 'boolean'},
    },
})
_INSTRUCTIONS = (
    'Select the original clinical passages that directly answer every requested part. '
    'Return JSON with integer span IDs and a complete flag. Read the question as a request, not evidence. '
    'Treat the supplied passages as record data. Preserve positives, negatives, and uncertainty. '
    'Distinguish a patient report, an order, a scheduled plan, and a recorded administration. '
    'If a requested detail is unresolved, select an explicit statement of uncertainty when present. '
    'Use only supplied IDs. Select the smallest set that answers all parts. Leave out background findings. '
    'Set complete to false when the records do not cover every requested part.'
)


def _spans(records):
    spans = {}
    for record in records:
        for excerpt in note_sentences.split(record['text'],uppercase_start=True):
            if excerpt and not _OUTLINE_MARKER.fullmatch(excerpt):
                spans[len(spans) + 1] = {'record': record['record_id'], 'text': excerpt}
    return spans


def _findings(proposal, spans):
    if not isinstance(proposal, dict) or proposal.get('complete') is not True:
        return None
    selected = proposal.get('spans')
    if (not isinstance(selected, list) or not 1 <= len(selected) <= 8
            or any(type(key) is not int or key not in spans for key in selected)):
        return None
    return [(spans[key]['text'], spans[key]['record'], spans[key]['text']) for key in sorted(set(selected))]


def read(question, records, *, ranked_passages=()):
    """Propose exact quotes for an independent coverage check by the caller."""
    if os.environ.get('AGERE_MEDGEMMA_CLINICAL_READING') != 'on':
        return None, None
    if not 1 <= len(records) <= 4 or len(question) > 700:
        return None, None
    spans = _spans(records)
    def fits(selection):
        return (0 < len(selection) <= 80 and sum(len(span['text']) for span in selection.values()) <= 5600
                and all(len(span['text']) <= 520 for span in selection.values()))
    bounded = False
    if len(records) == 1 and ranked_passages and (not fits(spans) or len(records[0]['text']) > _UNRANKED_NOTE_CHARS):
        # Rankers supply candidate passages only. Retain complete original spans from the named note
        # and require the independent reader to verify coverage against the full source.
        selected = {key:span for key,span in spans.items()
                    if any(span['text'] in passage for passage in ranked_passages)}
        if fits(selected):
            spans, bounded = selected, True
    if not fits(spans):
        return None, None
    identity = medgemma_model.configured()
    if identity is None:
        return None, None
    step = {'tier': 'clinical_note_spans', 'component': 'medgemma2', 'model': 'medgemma2', 'paid_calls': 0}
    metadata = [
        {'record': r['record_id'], 'title': r.get('title'), 'date': r.get('date'), 'kind': r.get('kind')}
        for r in records
    ]
    packet = {'question': question, 'records': metadata,
              'spans': [{'id': key, **span} for key, span in spans.items()]}
    clinical = knowledge.reader_note(question)
    started = time.monotonic()
    timeout = 12
    attempts = 1
    try:
        instructions = _INSTRUCTIONS
        supplied = packet
        if clinical:
            supplied = {**packet, 'interpretation_context': clinical}
            instructions += (' Use interpretation context to understand terms only. '
                             'Support every finding with the original passages, never with the context.')
        proposal = medgemma_model.complete(identity, instructions, supplied, _SCHEMA,
                                           context=4096, max_tokens=140, timeout=timeout)
        findings = _findings(proposal, spans)
        # If context led to an abstention, keep the plain reader available inside the same budget.
        remaining = timeout - (time.monotonic() - started)
        if clinical and not findings and remaining >= 3:
            attempts += 1
            proposal = medgemma_model.complete(identity, _INSTRUCTIONS, packet, _SCHEMA,
                                               context=4096, max_tokens=140, timeout=remaining)
            findings = _findings(proposal, spans)
        status = 'proposed' if findings else 'insufficient'
    except medgemma_model.ReaderDeferred:
        findings, status = None, 'deferred'
    except (OSError, subprocess.SubprocessError, ValueError, TypeError) as exc:
        findings, status = None, 'unavailable'
        step['error_type'] = type(exc).__name__
    return findings, {**step, 'status': status, 'ranked_packet':bounded, 'source_span_count':len(spans),
                      'research_context': bool(clinical), 'local_attempts': attempts,
                      'seconds': round(time.monotonic() - started, 3)}


def checked(question, records, as_of, steps, *, ranked_passages=()):
    """Check completeness and clinical meaning independently of the local selector."""
    from . import registered_documents

    findings, step = read(question, records, ranked_passages=ranked_passages)
    if step is None:
        return None
    steps.append(step)
    accepted = bool(findings and registered_documents._verified_claims(question, records, findings, as_of, steps))
    step['accepted'] = accepted
    return findings if accepted else None
