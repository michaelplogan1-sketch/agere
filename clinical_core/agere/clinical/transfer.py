"""Portable, typed programs for verified calculations.

The store contains hashes of delexicalized requests, operators, and source
fingerprints only. An exact program is a bottle. The learner generalizes to
new combinations of supported clauses. Each runs on the current delivery.
No generated code, SQL, subject identity or numeric answers are persisted.
"""
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3

from . import evaluation

VERSION = 'transfer-1'
TYPES = {
    'care_path': {'ordered', 'scheduled', 'completed', 'cancelled', 'missed', 'declined'},
    'series': {'sum','mean','median','min','max','range','change','count','first','last'},
    'status': {'current','ever','initial','gained','lost','persistent'},
}


def fingerprint(*values):
    return sha256(json.dumps([VERSION,*values],sort_keys=True,separators=(',',':')).encode()).hexdigest()


def template(question, label):
    """Slot only the bound field. Never discard dates, negation or filters."""
    text=' '.join(question.lower().strip(' ?.').split())
    if not label or not re.fullmatch(r"[a-z][a-z -]{1,70}",label.lower()):
        return None
    text,n=re.subn(r'\b'+re.escape(label.lower())+r'\b','@',text)
    if n!=1 or len(text)>220 or re.search(r"[^a-z @',-]",text):
        return None
    return text


def features(text):
    # Normalize only explicit head counts, courtesy words and field position.
    # Preserve all qualifying terms, user scope and clause order.
    text=re.sub(r'^(?:please |could you |can you |would you )+', '',text)
    text=re.sub(r'^(?:show me |give me |report |calculate |tell me |show |give |what (?:was|is|were|are) )','',text)
    text=re.sub(r'^(?:for |using )?(?:the )?@(?: readings| measurements| values)?,? ','',text)
    text=re.sub(r' (?:of|for|in) (?:the )?@(?: readings| measurements| values)?$', '',text)
    text=re.sub(r'^how many (?:members|patients|individuals|participants) ', 'how many people ', text)
    return tuple(re.sub(r'^(?:the |its )','',s.strip()) for s in re.split(r',? and |, ',text))


def _path():
    root=os.environ.get('AGERE_TRAINING_DIR')
    return Path(root)/'workflow-memory.sqlite3' if root else None


def _enabled(arm):
    return os.environ.get('AGERE_BOTTLED' if arm=='program' else 'AGERE_RECURSIVE_IMPROVEMENT')=='on'


def _store():
    path=_path()
    path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    db=sqlite3.connect(path,timeout=3)
    db.execute('''CREATE TABLE IF NOT EXISTS outcome(
          kind TEXT, signature TEXT, source TEXT, operators TEXT, ok INTEGER,
          PRIMARY KEY(kind,signature,source,operators))''')
    db.execute('''CREATE TABLE IF NOT EXISTS reuse(
          kind TEXT, signature TEXT, successes INTEGER, failures INTEGER,
          PRIMARY KEY(kind,signature))''')
    return db


@dataclass(frozen=True)
class Binding:
    shape: str
    text: str
    operators: tuple
    method: str
    keys: tuple = ()


def valid(shape, ops):
    return (shape in TYPES and isinstance(ops,(list,tuple)) and 1<=len(ops)<=4
            and all(isinstance(v,str) and v in TYPES[shape] for v in ops)
            and len(set(ops))==len(ops))


def remember(binding,source,*,ok=True):
    """Train only from independently confirmed demonstrations or verified local executions.

    One vote per independent origin. A conflicting or rejected demonstration
    disables the pattern until reviewed. Self-reuse never adds a training vote.
    """
    if not _path() or evaluation.active() or not valid(binding.shape,binding.operators) or not source:
        return
    if binding.method not in ('reviewed','native'):
        return
    if isinstance(source, dict):
        # File size, mtime and location are not new sources of supervision.
        source=source.get('source_digest') or source.get('chart_sha256')
        if not source:
            return
    keys=[('program',fingerprint(binding.shape,binding.text),binding.operators)]
    slots=features(binding.text)
    if len(slots)==len(binding.operators) and all(slots):
        keys.extend(('clause',fingerprint(binding.shape,slot),(op,)) for slot,op in zip(slots,binding.operators))
    with closing(_store()) as db,db:
        for kind,key,ops in keys:
            if _enabled(kind):
                db.execute('''INSERT INTO outcome VALUES (?,?,?,?,?)
                    ON CONFLICT(kind,signature,source,operators) DO UPDATE SET ok=min(ok,excluded.ok)''',
                    (kind,key,fingerprint(source),json.dumps(ops),int(ok)))


def bind(shape,text):
    if not text or not _path() or not _path().is_file():
        return
    try:
        with closing(sqlite3.connect(_path().resolve().as_uri()+'?mode=ro',uri=True,timeout=1)) as db:
            def infer(kind,key):
                rows=db.execute('''SELECT operators,count(DISTINCT source),min(ok) FROM outcome
                            WHERE kind=? AND signature=? GROUP BY operators''',(kind,key)).fetchall()
                rejected=db.execute('SELECT failures FROM reuse WHERE kind=? AND signature=?',(kind,key)).fetchone()
                if len(rows)!=1 or rows[0][1]<2 or not rows[0][2] or (rejected and rejected[0]):
                    return ()
                ops=json.loads(rows[0][0])
                return tuple(ops) if valid(shape,ops) else ()
            if _enabled('program'):
                key=fingerprint(shape,text)
                ops=infer('program',key)
                if ops:
                    return Binding(shape,text,ops,'program',(key,))
            if _enabled('clause'):
                keys=tuple(fingerprint(shape,v) for v in features(text))
                if not 1<=len(keys)<=4:
                    return
                slots=[infer('clause',k) for k in keys]
                if all(len(x)==1 for x in slots):
                    ops=tuple(x[0] for x in slots)
                    if valid(shape,ops):
                        return Binding(shape,text,ops,'clause',keys)
    except (OSError,sqlite3.Error,ValueError,TypeError):
        return None


def finish(guard,result):
    """Feedback happens after final answer checks. Held-out traffic is read-only."""
    item=getattr(guard,'transfer',None)
    if not item or evaluation.active() or not _path():
        return
    binding,source=item
    proof=(result.get('evidence_contract') or {}).get('calculation_check') or {}
    verified=bool(guard.released and proof.get('source_proof'))
    try:
        if binding.method=='native':
            if verified and os.environ.get('AGERE_COMPONENT_LEARNING')=='on':
                remember(binding,source)
        elif binding.keys and (verified or proof.get('issues')):
            with closing(_store()) as db,db:
                for key in binding.keys:
                    db.execute('''INSERT INTO reuse VALUES(?,?,?,?) ON CONFLICT(kind,signature)
                           DO UPDATE SET successes=successes+excluded.successes,
                           failures=failures+excluded.failures''',
                           (binding.method,key,int(verified),int(not verified)))
    except (OSError,sqlite3.Error,ValueError):
        proof['memory_write']='unavailable'


def teach(question,field,shape,examples):
    """Offline, reviewed supervision by example. No clients may call this via Ask.

    Infer an ordered reduction program from independently computed reference
    outputs on different sources. Multiple operations often coincide on one
    sample, so intersect the candidate sets and refuse ambiguous lessons.
    Input rows are chronological decimal measurements or Boolean histories,
    never model responses. No field values are written to the store.
    """
    from ..tiered import derived
    from decimal import Decimal
    text=template(question,field)
    if (evaluation.active() or not text or shape not in ('status','series') or len(examples)<2
            or not _path() or not all(x.get('approved') is True for x in examples)):
        raise ValueError('A reviewed, scoped lesson and distinct sources are required.')
    origins={x['origin'] for x in examples}
    if len(origins)<2 or len({fingerprint(x['inputs']) for x in examples})<2:
        raise ValueError('Insufficient independent observations.')
    size=len(examples[0]['outputs'])
    if not 1<=size<=4:raise ValueError('Invalid program size.')
    possible=[set(TYPES[shape]) for _ in range(size)]
    for x in examples:
        if len(x['outputs'])!=size or not x['origin'] or len(x['inputs'])<2:
            raise ValueError('Incomplete lesson.')
        if shape=='series':
            vals=[Decimal(str(v)) for v in x['inputs']]
            if not all(v.is_finite() for v in vals):raise ValueError('Nonfinite input.')
            results={k:derived.numeric(k,vals) for k in TYPES[shape]}
        else:
            if not all(isinstance(s,list) and len(s)>=2 and all(type(v)==bool for v in s)
                       for s in x['inputs']):
                raise ValueError('Time-ordered Boolean histories required.')
            values=dict(enumerate(x['inputs']))
            results={k:len(derived.members(k,values)) for k in TYPES[shape]}
        for choices,truth in zip(possible,x['outputs']):
            choices.intersection_update(k for k,v in results.items() if Decimal(str(truth))==v)
    if any(len(s)!=1 for s in possible):
        raise ValueError('The reviewed results do not uniquely identify a program.')
    ops=tuple(next(iter(s)) for s in possible)
    if not valid(shape,ops):raise ValueError('Ambiguous or duplicate output.')
    lesson=Binding(shape,text,ops,'reviewed')
    for origin in origins:
        remember(lesson,origin)
    return ops
