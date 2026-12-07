"""Cited retrieval over a local, explicitly selected Agere research snapshot."""
import hashlib
import json
import os
import re
from functools import lru_cache
from pathlib import Path

TOPIC = 'agere_research_archive'
VERSION = 'agere-research-archive/1'
ARCHIVE_INTENT = re.compile(r'\b(?:agere(?:\x27s)? research(?: archive)?|our research(?: archive)?|'
                            r'(?:agere |our )?research (?:archive|notes|library))\b', re.I)
LEAD_IN = re.compile(r'^\s*(?:according to|what (?:did|does)|look up|search|in|from)\s*', re.I)
FILLER = re.compile(r'^\s*[:,–—-]?\s*(?:(?:say|show|find)\s+)?(?:about\s+)?', re.I)
HEADING = re.compile(r'^#{1,6}\s+(.+?)\s*#*\s*$')


def requested(question):
    return bool(ARCHIVE_INTENT.search(question))


def document(label, path):
    """Preserve the full authored document and its content identity."""
    raw = path.read_bytes()
    return {'name': label, 'sha256': hashlib.sha256(raw).hexdigest(), 'text': raw.decode('utf-8')}


def _sections(text):
    section, start, lines = 'Overview', 1, []
    fenced = False
    for line_number, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith(('\x60\x60\x60', '~~~')):
            fenced = not fenced
        if not fenced and (match := HEADING.match(line)):
            if any(x.strip() for x in lines):
                yield section, start, '\n'.join(lines)
            section, start, lines = match[1], line_number + 1, []
        else:
            lines.append(line)
    if any(x.strip() for x in lines):
        yield section, start, '\n'.join(lines)


def _windows(text):
    # Split on line boundaries when possible so lists and evidence stay readable.
    parts, size = [], 0
    for line in text.splitlines():
        words = line.split()
        for i in range(0, max(1, len(words)), 180):
            part = ' '.join(words[i:i + 180])
            count = len(words[i:i + 180])
            if size + count > 180:
                yield '\n'.join(parts).strip()
                parts, size = [], 0
            parts.append(part)
            size += count
    if size:
        yield '\n'.join(parts).strip()


@lru_cache(maxsize=2)
def _read(path, mtime_ns, size):
    from .vbc_knowledge import Index

    raw = Path(path).read_bytes()
    archive = json.loads(raw)
    if archive.get('schema') != VERSION:
        raise ValueError('Invalid Agere research archive schema')
    entries = []
    for doc in archive['documents']:
        name, text, digest = doc['name'], doc['text'], doc['sha256']
        if hashlib.sha256(text.encode()).hexdigest() != digest:
            raise ValueError(f'Agere research archive content changed: {name}')
        for heading, first_line, section in _sections(text):
            label = f'{name} · {heading}'
            for part, excerpt in enumerate(_windows(section), 1):
                ident = hashlib.sha256(f'{name}\0{digest}\0{first_line}\0{part}'.encode()).hexdigest()[:20]
                entries.append({'id': 'archive-' + ident, 'title': label, 'topic': 'evidence', 'questions': [heading],
                                'summary': excerpt, 'confidence': 'archive', 'last_verified': archive['captured_on'],
                                'facts': {'document_sha256': digest, 'section_start_line': first_line, 'section_part': part},
                                'citations': [{'url': f'urn:agere:research:{ident}', 'title': label,
                                               'publisher': 'Agere research archive', 'source_type': 'research_archive',
                                               'date': archive['captured_on']}]})
    return Index(entries), {'documents': len(archive['documents']), 'entries': len(entries),
                            'digest': hashlib.sha256(raw).hexdigest()}


def snapshot():
    configured = os.environ.get('AGERE_RESEARCH_ARCHIVE')
    if not configured or not (path := Path(configured)).is_file():
        return None
    stat = path.stat()
    return _read(str(path), stat.st_mtime_ns, stat.st_size)


def dependency():
    current = snapshot()
    return current[1]['digest'] if current is not None else None


def answer(question, top):
    from .vbc_knowledge import compose

    report = {'query': question, 'retrieval': TOPIC, 'sources': [], 'synthesis': None, 'hits': [],
              'corpus': {}, 'new_paid_api_calls': 0, 'answered': False,
              'method': 'Cited excerpts from the local Agere research archive.'}
    current = snapshot()
    if current is None:
        return {**report, 'answer': 'This Agere workspace has no research archive attached.'}
    corpus, receipt = current
    match = ARCHIVE_INTENT.search(question)
    if match:
        leading = LEAD_IN.sub('', question[:match.start()]).strip()
        query = (leading + ' ' + FILLER.sub('', question[match.end():])).strip(' ?.,')
    else:
        query = question
    if not query:
        return {**report, 'corpus': receipt,
                'answer': f"The archive holds {receipt['documents']} research documents. Ask about a topic or a report."}
    ranked, _ = corpus.search(query, k=top)
    hits = [h for h in ranked if h['coverage'] >= .4 and h['bm25'] > 0]
    text, sources = compose(query, hits)
    if not hits:
        return {**report, 'corpus': receipt, 'answer': 'No matching passage was found in the attached Agere research archive.'}
    return {**report, 'corpus': receipt, 'answered': True, 'answer': text, 'sources': sources,
            'hits': [{'id': h['entry']['id'], 'topic': h['entry']['topic'], 'title': h['entry']['title'],
                      'score': h['score'], 'confidence': h['entry']['confidence'], 'last_verified': h['entry']['last_verified'],
                      'summary': h['entry']['summary'], 'facts': h['entry']['facts'], 'citations': h['entry']['citations'],
                      'contradictions': [], 'relevant': True} for h in hits]}
