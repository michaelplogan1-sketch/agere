"""Opt-in, short-lived pagination for fully verified population follow-up.

Store only original record keys and digests between reads. Each read uses the
same workspace and snapshot and must reproduce every field of the signed row.
No model or new clinical query is needed to read the next page.
"""
from collections import OrderedDict
from contextlib import closing
from dataclasses import dataclass
import hashlib
import hmac
import json
import secrets
import sqlite3
import threading
import time
import zlib

from .tiered import evidence_first, fhir_ed_episode

TTL = 600
MAX_BYTES = 64 * 1024 * 1024
MAX_ANSWERS = 128
_lock = threading.Lock()
_saved = OrderedDict()
_key = secrets.token_bytes(32)


@dataclass(frozen=True)
class _Pages:
    scope: tuple
    expires: float
    count: int
    size: int
    groups: tuple
    bytes_used: int
    digest: str


def _hash(row):
    return hashlib.sha256(json.dumps(row, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _path(ws):
    return (ws.dir / 'pipeline' / 'semantic.sqlite3').resolve(strict=True)


def scope(ws, conversation, can_write):
    if not isinstance(conversation, str) or not 1 <= len(conversation) <= 128:
        raise ValueError('A conversation ID is required for citation paging')
    path = _path(ws)
    stamps = []
    for f in (path, path.with_name(path.name+'-wal'), ws.dir/'workspace.json', ws.dir/'pipeline'/'run.json'):
        try:
            s = f.stat()
            stamps.append((s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns))
        except FileNotFoundError:
            if f == path:
                raise
            stamps.append(None)
    return (str(ws.dir.resolve()), str(path), tuple(stamps), conversation, bool(can_write))


def _cursor(handle, index):
    token = f'{handle}.{index}'
    return token + '.' + hmac.digest(_key, token.encode(), 'sha256').hex()


def _prune():
    now = time.monotonic()
    for k in [k for k, v in _saved.items() if v.expires <= now]:
        del _saved[k]


def _chunk(handle, pages, index, sources):
    offset = index*pages.size
    return {'record_citations': {'sources': sources},
            'citation_page': {'offset': offset, 'total': pages.count, 'size': pages.size,
                              'answer_digest': pages.digest, 'expires_in_seconds': max(0, int(pages.expires-time.monotonic())),
                              'next_cursor': _cursor(handle,index+1) if offset+len(sources)<pages.count else None}}


def compact(ws, out, requested, bound):
    # The old wire format remains the default. Do not page other workflows or partial answers.
    refs = out.get('record_citations') or {}
    sources = refs.get('sources') or []
    if (out.get('status') != 'answered' or len(sources) <= requested
            or not any(r.get('operation') == 'documented_followup' and r.get('status') == 'aggregated'
                       for r in out.get('local_evidence_readers') or [])):
        return out
    release = out.get('release_decision') or {}
    evidence = out.get('evidence_contract') or {}
    claim = refs['findings'][0]
    if (release.get('decision') != 'verified_findings' or release.get('open_findings')
            or evidence.get('record_citations_resolved') != len(sources)
            or claim['citations'] != list(range(1,len(sources)+1))
            or any(row['number'] != n for n,row in enumerate(sources,1))
            or (out.get('conversation') or {}).get('id') != bound[3]
            or not out['headline'].startswith(claim['finding']+' [1]')
            or scope(ws, *bound[3:]) != bound):
        raise ValueError('Cannot bind the verified result to a stable source')
    groups = []
    digest = hashlib.sha256()
    digest.update(_hash((claim['finding'], evidence['id'], release['source_digest'])).encode())
    for start in range(0,len(sources),requested):
        entries = [(r['record_id'],_hash(r)) for r in sources[start:start+requested]]
        packed = zlib.compress(json.dumps(entries).encode(),1)
        digest.update(packed)
        groups.append(packed)
    used = sum(len(g)+64 for g in groups)
    if used > MAX_BYTES:
        raise ValueError('Citation index exceeds the paging limit')
    handle = secrets.token_hex(24)
    pages = _Pages(bound,time.monotonic()+TTL,len(sources),requested,tuple(groups),used,digest.hexdigest())
    with _lock:
        _prune()
        while _saved and (len(_saved)>=MAX_ANSWERS or sum(x.bytes_used for x in _saved.values())+used>MAX_BYTES):
            _saved.popitem(last=False)
        _saved[handle] = pages
    # The first finding references the entire ordered collection. Do not
    # represent the visible slice as evidence for the whole denominator.
    reply = {k:v for k,v in out.items() if k not in ('answer','headline','result','record_citations','evidence_contract')}
    reply['headline'] = claim['finding']
    reply['answer'] = {'value': claim['finding']}
    reply['evidence_contract'] = {k:evidence[k] for k in ('version','id','source_binding','record_citations_resolved') if k in evidence}
    reply.update(_chunk(handle,pages,0,sources[:requested]))
    return reply


def next_page(ws, body, can_write):
    stale = (410, {'error': 'Citation page unavailable. Reopen the original question.'})
    token = body.get('cursor')
    if not isinstance(token,str) or len(token)>128 or not token.isascii() or token.count('.')!=2:
        return stale
    handle, n, _ = token.split('.')
    if not n.isdigit() or len(n)>8 or not hmac.compare_digest(token,_cursor(handle,int(n))):
        return stale
    with _lock:
        _prune()
        pages = _saved.get(handle)
    i = int(n)
    if not pages or not 0<i<len(pages.groups):
        return stale
    try:
        if scope(ws,body.get('conversation_id'),can_write)!=pages.scope:
            return stale
        expected = json.loads(zlib.decompress(pages.groups[i]))
        keys = [rid for rid,_ in expected]
        with closing(sqlite3.connect(_path(ws).as_uri()+'?mode=ro',uri=True)) as db:
            db.execute('BEGIN')
            cutoff = db.execute("SELECT value FROM meta WHERE key='as_of'").fetchone()[0][:10]
            marks = ','.join('?' for _ in keys)
            rows = db.execute('SELECT record_id,stream,event_date,payload,patient_id,available_date '
                              'FROM record WHERE record_id IN ('+marks+')',keys)
            facts = {r[0]: evidence_first._fact(fhir_ed_episode.Record.read(r),cutoff) for r in rows}
        result = []
        for num, (rid, expected_hash) in enumerate(expected, i*pages.size+1):
            f = facts.get(rid)
            if f is None:
                return stale
            record = dict(number=num,record_id=f.row.id,source_id=f.reference,title=f.label,
                          date=f.row.day,field=f.field,excerpt=f.value)
            if _hash(record)!=expected_hash:
                return stale
            result.append(record)
        if scope(ws,body.get('conversation_id'),can_write)!=pages.scope:
            return stale
        return 200, _chunk(handle,pages,i,result)
    except (OSError, ValueError, TypeError, sqlite3.Error, IndexError, KeyError, zlib.error):
        return stale
