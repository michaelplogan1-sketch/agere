"""Request-scoped output obligations for every Ask entry point.

A row selection is evidence, not a derived result. Computed workflows also
attach a server-side witness, checked against the live source before learning.
"""
import re


# "Out of" can name a denominator, or qualify exclusions from a count.
# Remove only the exclusion cue when classifying a clause. Retain the full
# request, including all its filters and any other request for a ratio.
_EXCLUDED = re.compile(
    r'\b(?:(?:is|are|was|were|remain|remains|left|kept|stays?)\s+'
    r'|(?:keep|leave|leaving|keeping)\s+(?:[a-z-]+\s+){1,6})'
    r'out of\s+(?:(?:both|either|all|the|these|those|our|your)\s+)*'
    r'(?:counts?|tall(?:y|ies)|totals?|calculations?|scope|consideration)\b'
)


def plan(question, parts):
    operations = []
    for index, part in enumerate(parts, 1):
        q = part.casefold()
        kinds = []
        for kind, pattern in (
            ('elapsed', r'\b(?:elapsed (?:time|minutes|hours)|how (?:many (?:minutes|hours)|long)|duration)\b'),
            ('total', r'\b(?:sum of|total (?:yield|amount|volume|quantity|output|dose|duration)|combined (?:yield|amount|volume|dose|output))\b'),
            ('ratio', r'\b(?:out of|fraction of|proportion of|percentage of|what percent)\b'),
            ('count', r'\b(?:how many|number of|count of)\b'),
            ('comparison', r'\b(?:difference|change from|how much (?:higher|lower)|compare|compared with)\b'),
            ('threshold', r'\b(?:reach|meet|met|exceed|reached) (?:the |our |its )?(?:goal|target)\b'),
            ('history', r'\b(?:ever|current(?:ly)?|first|latest|before|after|repeat|previous|revoke\w*|revers\w*)\b'),
        ):
            if re.search(pattern, _EXCLUDED.sub("", q) if kind=="ratio" else q):
                kinds.append(kind)
        operations.append(dict(part=index, requires=kinds or ['evidence']))
    return dict(version=1, tasks=operations, linked_subset=bool(re.search(
        r'\b(?:among|of|which of|how many of) (?:them|those|these)\b', question or '', re.I)))


def check(question, receipt, result, database):
    """Check computations in the visible answer, independently of selection."""
    answer = result.get('answer') or {}
    tasks = receipt['request']['analysis']
    text = str(answer.get('headline') or '')
    shown = re.sub(r'\[\d+\]|\b\d{4}-\d\d-\d\d\b', '', text)
    kinds = {k for t in tasks['tasks'] for k in t['requires']}
    gaps = []
    # Verify the final part-to-citation binding independently of the reader.
    checklist = receipt.get('source_findings', {}).get('scoped_evidence_read_v1')
    if checklist and checklist.get('required'):
        parts = receipt['request'].get('parts', [])
        links = (result.get('record_citations') or {}).get('sources') or []
        references = {ref['number']: ref['record_id'] for ref in links}
        items = {row['id']: row for row in checklist['items']}
        if set(items) != {str(i+1) for i in range(len(parts))}:
            gaps.append('The source checklist does not match all requested parts.')
        for i, part in enumerate(parts, 1):
            item = items.get(str(i), {})
            numbers = item.get('citation_numbers') or []
            if (item.get('request') != part or not numbers
                    or [references.get(n) for n in numbers] != item.get('evidence_ids')
                    or any(n not in references for n in numbers)):
                gaps.append(f'Missing or mismatched source evidence for part {i}.')
    if 'followup_parts' in (result.get('planner_receipt') or {}):
        from ..tiered import followup_evidence
        if not followup_evidence.verify(question, receipt['request']['parts'], result, database):
            gaps.append('Not every part of the requested history has verified source evidence.')
    witness = (result.get('planner_receipt') or {}).get('derived_result')
    pathway = (result.get('planner_receipt') or {}).get('care_path_result')
    if pathway is not None:
        from ..tiered import care_path
        if witness is not None or not care_path.verify(pathway, result, database, question):
            gaps.append('The follow-up timeline or patient counts did not match the source records.')
    if witness is not None:
        from ..tiered import derived
        if not derived.verify(witness, result, database, question):
            gaps.append('Derived result did not match the current source records and displayed calculation.')
    # Use the computed output, not the raw source excerpt table, for arithmetic.
    if 'elapsed' in kinds and (len(re.findall(r'\b\d\d?:\d\d\b', shown)) >= 2 or
                              re.search(r'\b(?:elapsed|how many (?:minutes|hours))\b', question, re.I)):
        if not re.search(r'\b(?:\d+(?:[.]\d+)?|one|two|three|four|five|half|an?)\s*[- ]?(?:mins?|minutes?|hours?|hrs?|days?|seconds?)\b', shown, re.I):
            gaps.append('The elapsed interval was requested but only its inputs were supplied.')
    if 'total' in kinds and not re.search(r'\b(?:total|sum|combined|altogether|cumulative)\b[^\n]{0,65}[-+]?\d', shown, re.I):
        tables = answer.get('evidence_tables') or []
        if not any(t.get('rows') and re.search(r'\b(?:total|sum)\b', str(t.get('columns')).replace('_',' '), re.I)
                   for t in tables if isinstance(t,dict)):
            gaps.append('The requested total is missing.')
    if 'threshold' in kinds and not re.search(r'\b(?:met|meets?|above|below|exceed\w*|short of|reached|did not reach|yes|no)\b', shown,re.I):
        gaps.append('The comparison with the requested target is missing.')
    if 'ratio' in kinds and not re.search(r'\d+(?:\.\d+)?\s*(?:%|percent\b|(?:of|/|out of)\s*\d+)', shown,re.I):
        if re.search(r'\b(?:how many|what (?:fraction|percentage|proportion))\b',question,re.I):
            tables = answer.get('evidence_tables') or []
            if not any(t.get('rows') and re.search(r'rate|percentage|denominator|fraction',str(t.get('columns')),re.I)
                       for t in tables if isinstance(t,dict)):
                gaps.append('The requested fraction or denominator is missing.')
    if 'comparison' in kinds and re.search(r'\b(?:how much did .{1,80} (?:change|drop|rise|fall)|by how much)\b', question,re.I):
        if not re.search(r'\b(?:unchanged|no change|same value|(?:by|difference|change|delta|increase|decrease)\s*(?:of |was |is |: )?[-+]?\d)',shown,re.I):
            gaps.append('The requested numeric change is missing.')
    receipt['calculation_check'] = dict(checked=sorted(kinds), issues=gaps, source_proof=bool((witness or pathway) and not gaps))
    return gaps
