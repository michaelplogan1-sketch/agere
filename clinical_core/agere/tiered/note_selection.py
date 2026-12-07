"""Read a completed, scoped document selection without replanning its SQL."""
import json
import os
import re
from . import read, store

INSTRUCTIONS = """
For document meaning, first select record_id and patient_id for the relevant notes with SQL.
To interpret those notes send {"interpret_notes":{"table":N,"statement":"meaning to check","mode":"count|list|extract","value":"field to extract, if needed"}}.
System One reads the selected documents and returns source-linked findings. The SQL result already in table N is reused.
Use ordinary SQL for document dates, types, presence, and structured fields. Use {"read":[...]} for exact original wording
or unresolved evidence. For a large population never extrapolate from a sample. Retain the reported uncertainty."""

def asks_for_meaning(question):
    """Exclude metadata-only lookups; require a documentary source and a textual task."""
    source = re.search(r'\b(?:notes?|documents?|narratives?|letters?|messages?|addend(?:um|a)|summar(?:y|ies)|dictation|fax(?:es)?|reports?|free[- ]?text|assessment|passages?)\b',question,re.I)
    task = re.search(r'\b(?:why|reason\w*|barrier\w*|mean\w*|interpret\w*|explain\w*|attribute\w*|describe\w*|says?|said|stat(?:e|ed|es|ement)|mention\w*|negat\w*|den(?:y|ied|ies)|affirm\w*|support\w*|documented|wording|quote\w*|verbatim|evidence|summary|summari[sz]\w*|recommend\w*|explicit\w*|distinguish|report(?:ed|s)?)\b',question,re.I)
    return bool(source and task)


def attributed_document_candidates(question, db):
    """Collect source IDs before a wording or meaning check in a specified member-month."""
    from . import aco, bound_evidence, scoped_analytics
    # Bind the date to the note itself, independently of subsequent events.
    month=bound_evidence.MONTH
    date_range = (r'((?:'+month+r')(?:\s+(?:through|to|and|[-–])\s+(?:'+month+r'))?\s+(?:19|20)\d{2})\b')
    target = re.search(r'\battributed to [\w-]+ (?:in|during) the month of (?:a|an|the|their) '
                       r'(?:(?:clinic|clinical|office|outpatient) )?notes? (?:dated|from|in) '+date_range, question, re.I)
    if not target and re.search(r"\battributed to [\w-]+ (?:in|during) (?:the |each )?note(?:['’]s)? month\b", question, re.I):
        target = re.search(r'\bnotes? (?:dated|from|in) '+date_range, question, re.I)
    if not target or not db.execute("SELECT 1 FROM sqlite_temp_master WHERE name='ask_member_period'").fetchone():
        return None
    payers=aco.observed_payers(question,db)
    period=scoped_analytics.calendar_period(target[1])
    if len(payers)!=1 or not period:
        return None
    if not db.execute("SELECT 1 FROM sqlite_temp_master WHERE name='ask_member_source_record'").fetchone():
        return None
    sql="""SELECT record_id,patient_id,event_date,stream,attribution_payer_id,attribution_month
        FROM ask_member_source_record WHERE attribution_payer_id=:payer AND event_date BETWEEN :first_day AND :last_day
        AND stream IN ('notes','telephone_messages') ORDER BY event_date,record_id"""
    try:
        result=bound_evidence.packet(db,'Candidate notes and telephone messages attributed in their own month',sql,
                                     dict(payer=payers[0],first_day=period[0],last_day=period[1]))
    except (ValueError,store.RecipeError):
        return None
    result.update(input_only=True,document_selection=True,outstanding='These are candidate documents before the requested setting and meaning filters. '
                  'Use the recorded stream or document type for the requested setting. Read the selected records, then join the matching IDs to the downstream events using SQL. Never count the unfiltered selection as a positive finding.')
    return result


def anchored_notes(question, db, cohort):
    """Locate bounded originals using only the supplied subject and dates on this connection."""
    from . import bound_evidence
    dates, _ = bound_evidence.dates_in(question)
    from ..clinical import patient_ids
    subjects = {p.upper() for p in patient_ids.NAMED_FORMAT.findall(question)}
    groups = set(re.findall(r'\bVG-[a-f0-9]+\b', question,re.I))
    records = set(re.findall(r'\b[A-Z0-9]+-R-[A-Z0-9]+\b',question,re.I))
    if len(dates)>8 or (not dates and not groups and not records) or len(subjects)+len(groups)>6:
        return []
    if cohort is not None:
        if len(cohort)!=1 or (subjects and subjects!={cohort[0].upper()}):
            return []
        subjects={cohort[0]}
    if not subjects and not groups and not records:
        return []
    if len(records)>40:
        return []
    params = {}
    def parameters(prefix, values):
        names = []
        for i,value in enumerate(sorted(values)):
            name=prefix+str(i)
            params[name]=value
            names.append(':'+name)
        return ','.join(names)
    if records:
        # A date or stay in the question can be the event a document is being
        # compared with. It cannot replace the source IDs provided by the user.
        ids = parameters('record',records)
        restrictions = 'd.record_id COLLATE NOCASE IN ('+ids+')'
        if subjects:
            restrictions += ' AND d.patient_id IN ('+parameters('person',subjects)+')'
        present = {c[1] for c in db.execute('PRAGMA table_info(clinical_note)')}
        extra = [c for c in ('signed_date','note_status','author_id','author_credential','dictated','dictation_unreviewed','available_date') if c in present]
        query = ('SELECT d.record_id,d.patient_id,d.event_date,d.document_type,d.source'
                 + ''.join(',n.'+c for c in extra)+' FROM document d '
                 + ('LEFT JOIN clinical_note n ON n.record_id=d.record_id AND n.patient_id=d.patient_id ' if extra else '')
                 + 'WHERE '+restrictions)
        original_fields={c[1] for c in db.execute('PRAGMA table_info(record)')}
        if {'record_id','patient_id','event_date','stream'} <= original_fields:
            query+=(' UNION ALL SELECT r.record_id,r.patient_id,r.event_date,r.stream AS document_type,r.stream AS source'
                    + ',NULL'*len(extra)+' FROM record r WHERE '+restrictions.replace('d.','r.')
                    + ' AND NOT EXISTS (SELECT 1 FROM document d WHERE d.record_id=r.record_id)')
        query+=' ORDER BY event_date,record_id'
    elif groups:
        group_ids = parameters('group',groups)
        query = ("SELECT n.record_id,n.patient_id,n.event_date,n.note_type AS document_type,"
                 "'clinical_note' AS source,g.visit_group_id,g.start_date,g.end_date,n.note_status,n.signed_date "
                 "FROM visit_group g JOIN clinical_note n ON n.patient_id=g.patient_id "
                 "AND EXISTS (SELECT 1 FROM json_each(g.members) m WHERE m.value IN ('ehr:'||n.encounter_id,'ed:'||n.encounter_id)) "
                 "WHERE g.visit_group_id COLLATE NOCASE IN ("+group_ids+")")
        if subjects:
            query+=' AND n.patient_id IN ('+parameters('person',subjects)+')'
        if re.search(r'\bsigned\b',question,re.I):
            query+=" AND (lower(n.note_status)='signed' OR (n.note_status IS NULL AND n.signed_date IS NOT NULL AND n.signed_date>=n.event_date))"
        if re.search(r'\bdischarge summar(?:y|ies)\b',question,re.I):
            query+=" AND n.note_type='discharge_summary'"
        query+=' ORDER BY n.event_date,n.record_id LIMIT 7'
    else:
        from . import source_measurements
        source_window = source_measurements._single_interval(question)
        criteria = 'd.patient_id IN ('+parameters('person',subjects)+') AND '
        if source_window and all(source_window[0] <= day <= source_window[1] for day in dates):
            params.update(window_start=source_window[0],window_end=source_window[1])
            criteria+='d.event_date BETWEEN :window_start AND :window_end'
        else:
            criteria+='d.event_date IN ('+parameters('day',dates)+')'
        fields = {c[1] for c in db.execute('PRAGMA table_info(clinical_note)')}
        metadata = [field for field in ('signed_date','note_status','available_date') if field in fields]
        join = ''
        if {'record_id','patient_id'} <= fields and metadata:
            join = ' LEFT JOIN clinical_note n ON n.record_id=d.record_id AND n.patient_id=d.patient_id'
        # For a single patient and an explicit bounded interval, send the complete note set
        # through the passage reader. Never treat a capped page as all the notes from that stay.
        date_bounded = bool(len(subjects)==1 and source_window and re.search(r'\b(?:notes?|hospital stay|admission)\b',question,re.I))
        max_originals = 40 if date_bounded else 6
        query = ('SELECT d.record_id,d.patient_id,d.event_date,d.document_type,d.source'
                 + (''.join(',n.'+field for field in metadata) if join else '') +
                 ' FROM document d'+join+' WHERE '+criteria+' ORDER BY d.event_date,d.record_id LIMIT '+str(max_originals+1))
    try:
        cols, rows = store.run(query, params, db)
    except store.RecipeError:
        return []
    if not rows or (not records and len(rows)>(6 if groups else max_originals)):
        return []
    return [dict(sql=query, params=params, columns=cols, rows=rows)]


def single_document(question, db, cohort):
    """Return a complete original only when the user points to one source and its scope agrees."""
    from . import bound_evidence
    record_ids = {value.casefold() for value in re.findall(r'\b[A-Z0-9]+-R-[A-Z0-9]+\b',question,re.I)}
    if len(record_ids)>1:
        return None
    identified = bool(record_ids)
    if not identified and not re.search(r'\b(?:this|that|the signed)\s+(?:note|(?:discharge )?summary|letter|report)\b',question,re.I):
        return None
    if re.search(r'\b(?:dispens\w*|pharmacy history|fills?|claims?|lab results?|also check|visit records?|encounter records?|hospital records?|reconcile|corroborat\w*|structured|compare (?:with|against))\b',question,re.I):
        return None
    found=anchored_notes(question,db,cohort)
    if len(found)!=1 or len(found[0]['rows'])!=1:
        return None
    entry=found[0]
    row=dict(zip(entry['columns'],entry['rows'][0]))
    if identified and row['record_id'].casefold() not in record_ids:
        return None
    kind=str(row['document_type'] or '').lower()
    if 'discharge summary' in question.lower() and kind!='discharge_summary':
        return None
    if 'office note' in question.lower() and 'office' not in kind:
        return None
    if 'signed' in question.lower() and 'visit_group_id' not in row and 'signed_date' not in row:
        return None  # the generic document view does not carry signature status
    for m in re.finditer(r'\b('+bound_evidence.MONTH+r')\s+((?:19|20)\d\d)\b',question,re.I):
        month=f'{m[2]}-{bound_evidence.MONTHS[m[1].lower()]:02}'
        if not any(str(row.get(k) or '').startswith(month) for k in ('event_date','start_date','end_date')):
            return None
    if 'visit_group_id' in row:
        days,_=bound_evidence.dates_in(question)
        if days-set(str(row[k]) for k in ('event_date','start_date','end_date')):
            return None
    original=store.texts([row['record_id']],db).get(row['record_id'])
    if not original or not original['text'].strip() or len(original['text'])>8000:
        return None
    source={'metadata':row,'text':original['text']}
    if re.search(r'how long|duration|visit length|length of (?:the )?(?:stay|visit)',question,re.I):
        duration=documented_visit_minutes(original['text'])
        if duration is not None:
            source['documented_visit_minutes']=duration
    return entry, source


def requested_visit_facts(question, db):
    """An identified document and the encounter register can independently describe the same stay."""
    from ..clinical.patient_ids import NAMED_FORMAT
    from . import bound_evidence

    if not re.search(r'\b(?:visit|encounter|hospital) records?\b',question,re.I):
        return None
    people = set(NAMED_FORMAT.findall(question.upper()))
    days, _ = bound_evidence.dates_in(question)
    if len(people)!=1 or not days or len(days)>12:
        return None
    fields = {c[1] for c in db.execute('PRAGMA table_info(visit_group)')}
    needed = {'patient_id','visit_group_id','start_date','end_date','principal_icd10','has_inpatient','discharge_known'}
    if not needed <= fields:
        return None
    params = {'person':people.pop(), **{'day'+str(i):day for i,day in enumerate(sorted(days))}}
    dates = ','.join('(:'+name+')' for name in params if name!='person')
    sql = ("WITH days(day) AS (VALUES "+ dates +") SELECT visit_group_id,patient_id,start_date,end_date,"
           "principal_icd10,has_inpatient,discharge_known FROM visit_group WHERE patient_id=:person "
           "AND EXISTS(SELECT 1 FROM days WHERE day BETWEEN start_date AND coalesce(end_date,start_date)) "
           "ORDER BY start_date,visit_group_id")
    return bound_evidence.packet(db,'Independent visit records overlapping the stated dates',sql,params)


def requested_followup_coverage(question, db):
    """The last source dispensing is independent of membership and note matches."""
    from . import bound_evidence
    if not re.search(r'(?:latest|last|end of (?:the )?available) (?:dispensing|fill|pharmacy) (?:date|data|record)',question,re.I):
        return None
    if 'fill_date' not in {c[1] for c in db.execute('PRAGMA table_info(fill)')}:
        return None
    return bound_evidence.packet(db,'Latest dispensing across the received source',
                                 'SELECT max(fill_date) AS latest_observed_dispensing_date FROM fill',{})


def requested_patient_facts(question, document, db):
    """Bind the particular chart facts requested alongside an identified note."""
    if not re.search(r'\b(?:age|birth(?:date|day)?|year of birth|demographics?)\b', question,re.I):
        return None
    if not re.search(r"\b(?:patient record|chart|demographics?|date of birth|birthdate|birth date|age implied|recorded age)\b",question,re.I):
        return None
    fields = {row[1] for row in db.execute('PRAGMA table_info(patient)')}
    selected = [c for c in ('birth_date','age_reported','age_latest') if c in fields]
    if 'patient_id' not in fields or not selected:
        return None
    info=document['metadata']
    query='SELECT patient_id,'+','.join(selected)
    params={'person':info['patient_id']}
    if 'birth_date' in selected:
        params['day']=info['event_date']
        query+=(""",CASE WHEN date(birth_date)=birth_date AND date(:day)>=birth_date
            THEN cast(strftime('%Y',:day) AS integer)-cast(strftime('%Y',birth_date) AS integer)
            -(strftime('%m-%d',:day)<strftime('%m-%d',birth_date)) END AS age_on_note_date""")
    query+=' FROM patient WHERE patient_id=:person'
    cols,rows=store.run(query,params,db)
    return dict(sql=query,params=params,columns=cols,rows=rows)


def documented_visit_minutes(text):
    """Compute the interval only when the source explicitly pairs the care and discharge clocks."""
    from datetime import datetime
    instant=r'(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})?)'
    pairs=re.findall(r'\bcare began\s+'+instant+r'\s*[,;.]\s*discharged\s+'+instant,text,re.I)
    if len(pairs)!=1:
        return None
    try:
        start,end=(datetime.fromisoformat(v.replace('Z','+00:00')) for v in pairs[0])
        minutes=(end-start).total_seconds()/60
    except (TypeError,ValueError):
        return None
    return int(minutes) if minutes>=0 and minutes.is_integer() else None


def documented_date_differences(answer, document):
    """Verify an explicit calendar-day comparison against two dates in the same original."""
    from datetime import date
    pattern = (r'(?<!\d)((?:19|20)\d\d-\d\d-\d\d)(?:T[\d:+-]+)?\)?\s+(?:is|was)\s+'
               r'(\d+)\s+(?:calendar )?days?\s+(after|before)\s+((?:19|20)\d\d-\d\d-\d\d)(?!\d)')
    verified = set()
    for first,days,direction,second in re.findall(pattern,answer,re.I):
        if first not in document or second not in document:
            continue
        try:
            gap=(date.fromisoformat(first)-date.fromisoformat(second)).days
        except ValueError:
            continue
        if gap == int(days)*(1 if direction.lower()=='after' else -1):
            verified.add(days)
    return verified


def passage_windows(doc):
    """Keep every source sentence eligible, including the end of long notes."""
    from ..clinical import system_one
    text=doc['text']
    spans=system_one.sentences([{'id':'note','text':text}],max_sentences=len(text)+1)
    window=[]
    size=0
    for _,_,sentence in spans:
        # Preserve original words in unusually long, unpunctuated paragraphs.
        fragments = re.findall(r'.{1,1600}(?:\s+|$)|\S{1,1600}',sentence,re.S) if len(sentence)>3200 else [sentence]
        for fragment in fragments:
            words=fragment.strip()
            if not words:
                continue
            if window and (len(window)>=32 or size+len(words.encode())>10000):
                yield window
                window=[]
                size=0
            window.append(words)
            size+=len(words.encode())
    if window:
        yield window


def requested_passages(question,text,limit=6):
    """Retrieve literal context for examples the user named; clinical meaning remains for the reader."""
    terms=[]
    for match in re.finditer(r'\b(?:such as|for example|including)\s+([^?.;:\n]{3,180})',question,re.I):
        items=re.split(r',|\s+or\s+|\s+and\s+',match[1],flags=re.I)
        if not 2<=len(items)<=8:
            continue
        for item in items:
            words=re.findall(r"[a-zA-Z][a-zA-Z-]{2,}",item)
            if 1<=len(words)<=4:
                terms.extend(word.casefold() for word in words if word.casefold() not in
                             {'problems','problem','issues','issue','difficulties','barriers','with','the','any','other'})
    if not terms:
        return []
    # Preserve punctuation and nearby negative qualifiers, with one share of the budget per named example.
    spans = [span.strip() for span in re.split(r'(?<=[.!?])\s+|\n+',text) if span.strip()]
    groups=[]
    for term in dict.fromkeys(terms):
        pattern=re.compile(r'(?<!\w)'+re.escape(term)+(r'\w*' if len(term)>=5 else r'(?:s|ly)?')+r'\b',re.I)
        hits=[span for span in spans if len(span)<=1000 and pattern.search(span)]
        if hits:
            groups.append(hits)
    found=[]
    for rank in range(limit):
        for hits in groups:
            if rank<len(hits) and hits[rank] not in found:
                found.append(hits[rank])
                if len(found)==limit:
                    return found
    return found


def writer_passages(question, documents, budget=14000):
    """Share the writing budget across opened records and mark partial source coverage."""
    tokens = set(re.findall(r"[a-z0-9-]{3,}", question.casefold()))
    packet = {}
    for index, (record, doc) in enumerate(documents.items()):
        allowance = budget // (len(documents) - index)
        original = doc.get('original') or ''
        full = bool(original and doc.get('original_complete') and len(original) <= allowance)
        if full:
            spans = [original]
        else:
            selected = [s for s in doc['spans'] if s and s != original]
            sentences = re.split(r'(?<=[.!?;])\s+|\n+', original)
            if original and allowance:
                # Unpunctuated source paragraphs can exceed a model's entire per-record budget.
                width = min(1200,allowance)
                sentences = [sentence[i:i+width] for sentence in sentences for i in range(0,len(sentence),width)]
            def relevance(text):
                return len(tokens.intersection(re.findall(r"[a-z0-9-]{3,}", text.casefold())))
            ranked = sorted((s for s in sentences if s), key=relevance, reverse=True)
            spans = []
            for span in dict.fromkeys([*selected, *ranked]):
                if len(span) <= allowance:
                    spans.append(span)
                    allowance -= len(span)
                if not allowance:
                    break
        budget -= sum(map(len, spans))
        packet[record] = {'date': doc['date'], 'spans': spans, 'full_original_shown': full}
    return packet


def passage_criteria(question):
    """Each field can retain evidence independently, under the original request."""
    parts = re.split(r'\?\s+(?=\w)|,\s*(?:and\s+)?(?=(?:what|why|when|which|how|did|does|was|were|is|are)\b)'
                     r'|\s+(?:and|or)\s+(?=(?:what|why|when|did|does|establish)\b)',question,flags=re.I)
    parts = [part.strip(' ?') for part in parts if part.strip(' ?')]
    # Do not fragment a long request into unbounded parallel classifications.
    return parts if 1<len(parts)<=6 else [question]


def review_passages(question, ids, db, cache, steps, *, excerpts=None, coverage=None):
    """Choose a verbatim passage per selected note. Cache within one original question."""
    from ..clinical import system_one
    found = store.texts([rid for rid in dict.fromkeys(ids) if rid not in cache], db)
    notes = {}
    for rid, doc in found.items():
        cache[rid] = None
        if doc['source'] in ('clinical_note','scanned_document','hie_document') and doc['text'].strip():
            notes[rid] = doc
        elif doc.get('native_narrative'):
            notes[rid] = doc
        elif doc['source'] != 'scanned_documents' and doc['text'].startswith('{'):
            try:
                body = json.loads(doc['text']).get('text')
            except (ValueError,AttributeError):
                body = None
            if isinstance(body,str) and body.strip():
                notes[rid] = {**doc,'text':body}
    if excerpts is not None:
        # Exact source spans only. Fall back to the independent full-record read tool
        # when an excerpt does not establish subject, timing or the requested finding.
        notes={rid:{**doc,'text':'\n'.join(s for s in excerpts.get(rid,[]) if s and s in doc['text'])}
               for rid,doc in notes.items()}
        notes={rid:doc for rid,doc in notes.items() if doc['text']}
    # A long note gets multiple source windows and stays one record downstream.
    windows={}
    originals={}
    for rid,doc in notes.items():
        parts=list(passage_windows(doc))
        for number,window in enumerate(parts):
            key=rid if len(parts)==1 else f'{rid}#part{number+1}'
            windows[key]={'event_date':doc['event_date'],'text':doc['text'] if len(parts)==1 else '\n'.join(window)}
            originals[key]=(rid,window)
    selected={}
    criteria = [question] if coverage is not None else passage_criteria(question)
    for batch in read.bounded_note_batches(windows, max_notes=max(1,5//len(criteria)), max_bytes=18000):
        evidence = [dict(id=key, date=doc['event_date'], text=doc['text']) for key,doc in batch.items()]
        fields, spans, assignments = {}, {}, {}
        for doc in evidence:
            rid = doc['id']
            choices = {f's{i}':span for i,span in enumerate(originals[rid][1])}
            spans[rid] = choices
            for index, criterion in enumerate(criteria):
                key = rid if len(criteria)==1 else f'{rid}#criterion{index+1}'
                fields[key] = {'type':'choice','instructions':f'Use only {rid}. Select the passage with direct evidence about this part of the request: {criterion}. Apply the original patient, timing and negation. Choose unknown if unsupported.',
                               'criteria':{**choices,'unknown':'No passage establishes this finding.'}}
                if coverage is not None:
                    fields[key]['instructions'] += (' Select no_match when this complete window clearly lacks the requested statement. '
                                                    'Choose unknown for ambiguous wording. Preserve timing and conditions.')
                    fields[key]['criteria']['no_match'] = 'This source window clearly does not contain the requested statement.'
                assignments[key] = (rid,criterion)
        if not fields:
            continue
        result = system_one.judge_fields(question,fields,evidence,as_of=store.as_of(db),
                    ledger=os.environ.get('AGERE_TIERED_S1_LEDGER') or os.environ.get('AGERE_LEDGER_PATH'))
        for step in result['steps']:
            steps.append({'tier':'read','reader':'system1','model':step['provider'],'usd':step.get('cost_usd') or 0,
                          'tokens':0,'outcome':step['status'],'request_hash':step.get('request_hash'),
                          'records':list(dict.fromkeys(originals[key][0] for key in batch)),'cache_hit':bool(step.get('cache_hit'))})
        for key,(rid,criterion) in assignments.items():
            choice = result['judgments'].get(key) or {}
            quote = spans[rid].get(choice.get('label')) if choice.get('decided_by') else None
            origin=originals[rid][0]
            if coverage is not None:
                decision = 'unresolved'
                if choice.get('decided_by') and choice.get('label') == 'no_match':
                    decision = 'no_match'
                elif quote and quote in notes[origin]['text']:
                    decision = 'matched'
                coverage.setdefault(origin, []).append(decision)
            if quote and quote in notes[origin]['text']:
                selected.setdefault(origin,[]).append({'record_id':origin,'date':batch[rid]['event_date'],
                                                       'quote':quote,'reader':choice['decided_by'],'criterion':criterion})
    for rid,passages in selected.items():
        quotes=list(dict.fromkeys(p['quote'] for p in passages))
        cache[rid]={**passages[0],'additional_quotes':quotes[1:], 'findings':passages}
        anchors=requested_passages(question,notes[rid]['text'])
        if anchors:
            cache[rid]['original_context_for_user_terms']=anchors
    return [cache[rid] for rid in dict.fromkeys(ids) if cache.get(rid)]


def has_unresolved_note_clause(question, clause, reviewed_gap):
    """Bind a bulk read to the original request and to a remaining need for prose."""
    if not isinstance(clause,str) or len(clause.strip()) < 4:
        return False
    phrase = ' '.join(clause.casefold().split())
    original = ' '.join(question.casefold().split())
    if not re.search(r'(?<!\w)' + re.escape(phrase) + r'(?!\w)', original):
        return False
    return phrase == ' '.join(reviewed_gap.casefold().split()) or asks_for_meaning(phrase)


def read_key(spec, selection):
    """A completed interpretation belongs to its document selection and its requested finding."""
    idx = selection['columns'].index('record_id') if 'record_id' in selection['columns'] else None
    ids = tuple(dict.fromkeys(row[idx] for row in selection['rows'])) if idx is not None else ()
    # read.execute substitutes query parameters in templated statements; keep them
    # distinct when present. Retain record order for sampled and bounded outputs.
    operation = {key:value for key,value in spec.items() if key!='table'}
    parameters = selection.get('params') if any('{' in str(operation.get(k,'')) for k in ('statement','value')) else None
    return ids,json.dumps([operation,parameters],sort_keys=True)


def review_coverage(summary):
    """Verify the full selected relation; never count an unresolved ID as a completed decision."""
    from .cohort_evidence import reconcile
    rows = summary['_relation']['rows']
    expected = [row[0] for row in rows]
    decided = [row[0] for row in rows if row[1] not in (None, 'unknown')]
    check = reconcile(expected, decided)
    summary['decision_coverage'] = {key: check[key] for key in ('expected', 'delivered', 'complete')}
    if not check['complete']:
        summary['unresolved_checks'] = [*summary['unresolved_checks'], 'selected_records_without_a_definite_finding']
    return decided


def literal_read(phrase, selection, db, question):
    """Find the user's words in original, selected note bodies; retain unknowns."""
    if (not isinstance(phrase,str) or not 3<=len(phrase)<=120 or not phrase.strip()
            or not re.search(r'(?<!\w)'+re.escape(phrase)+r'(?!\w)',question,re.I)
            or not re.search(r'mention|keyword|contain|wording|phrase|says?|word[s]?\b|literally|verbatim',question,re.I)):
        raise store.RecipeError('A literal search requires the actual term or phrase from the original request.')
    if 'record_id' not in selection['columns'] or not selection.get('sql'):
        raise store.RecipeError('Select source record IDs before reviewing their original words.')
    at=selection['columns'].index('record_id')
    ids=list(dict.fromkeys(row[at] for row in selection['rows'] if row[at] is not None))
    if len(ids)>10000:
        raise store.RecipeError('Narrow the document population or date range before a literal scan.')
    term=re.compile(re.escape(phrase),re.I)
    rows=[];counts={'yes':0,'no':0,'unknown':0}
    for offset in range(0,len(ids),256):
        batch=ids[offset:offset+256]
        texts=store.texts(batch,db)
        for rid in batch:
            doc=texts.get(rid) or {}
            body=doc.get('text') or ''
            if doc.get('source') not in ('clinical_note','hie_document','scanned_document') and body.startswith('{'):
                # Native chart access presents a JSON record for non-catalogued
                # sources. Search actual narrative fields, never JSON keys or metadata.
                try:
                    original=json.loads(body)
                except ValueError:
                    original=None
                if isinstance(original,dict):
                    from .chart_native import PASSAGE
                    body='\n'.join(v for k,v in original.items() if not k.startswith('_') and PASSAGE.search(k) and isinstance(v,str))
            found=term.search(body) if body.strip() else None
            label='yes' if found else 'no' if body.strip() else None
            counts[label or 'unknown']+=1
            quote=body[max(0,found.start()-65):found.end()+65] if found else None
            rows.append([rid,label,None,quote])
    fields=['record_id','label','value','quote']
    summary={'columns':['selected_documents','readable_with_phrase','readable_without_phrase','unreadable'],
             'rows':[[len(ids),counts['yes'],counts['no'],counts['unknown']]],'row_count':1,'phrase':phrase,
             'unresolved_checks':[],'interpretation':'Case-insensitive literal match only. Positive and negated mentions both match. Unreadable documents remain unknown.',
             'verified_quotes':[{'record_id':rid,'quote':quote} for rid,label,_,quote in rows if label=='yes'][:6],
             '_relation':{'columns':fields,'rows':rows}}
    decided = review_coverage(summary)
    return summary,[{'tier':'read','reader':'literal_search','model':None,'records':len(ids),'usd':0,'tokens':0,'seconds':0}],decided


def apply(spec, selection, db, question):
    if not isinstance(spec,dict) or set(spec)-{'table','statement','mode','value'}:
        raise store.RecipeError('Use a documented note interpretation operation.')
    mode,statement=spec.get('mode'),spec.get('statement')
    if mode=='match_words':
        return literal_read(statement,selection,db,question)
    if mode not in ('count','list','extract') or not isinstance(statement,str) or not 3<=len(statement)<=700:
        raise store.RecipeError('Provide a bounded statement and choose count, list, or extract.')
    if 'record_id' not in selection['columns'] or not selection.get('sql'):
        raise store.RecipeError('Select the document record IDs in a SQL table first.')
    payload={k:v for k,v in spec.items() if k!='table'}
    if mode=='extract' and (not isinstance(payload.get('value'),str) or not 3<=len(payload['value'])<=300):
        raise store.RecipeError('Name the field whose original words are requested.')
    cols,rows,checks,steps,evidence=read.execute(question,selection['sql'],selection.get('params') or {},payload,db,
            readers=('system1','slm') if mode=='extract' else ('system1',),
            s1_ledger=os.environ.get('AGERE_TIERED_S1_LEDGER') or os.environ.get('AGERE_LEDGER_PATH'),
            selected_result=(selection['columns'],selection['rows']))
    quotes=[{'record_id':e['record_id'],'label':e.get('label'),'quote':e.get('quote')} for e in evidence if e.get('quote')]
    failed=[s['name'] for s in checks['checks'] if not s['ok']]
    if 'quotes_verbatim' in failed or 'values_are_document_words' in failed:
        rows,quotes=[],[]
    summary={'columns':cols,'row_count':len(rows),'rows':rows[:60],'verified_quotes':quotes[:12],
             'unresolved_checks':failed,
             'unresolved_documents':[e['record_id'] for e in evidence if e.get('label') is None][:40],
             'qualifying_documents':[e['record_id'] for e in evidence if e.get('label')=='yes'][:40]}
    # Keep every selected record in the relational handoff, including unreadable
    # records and unresolved labels. The model only sees the small display summary.
    # A subsequent SQL join can use all rows without transcribing patient IDs.
    at=selection['columns'].index('record_id')
    decisions={e['record_id']:e for e in evidence}
    ids=dict.fromkeys(row[at] for row in selection['rows'] if row[at] is not None)
    summary['_relation']={'columns':['record_id','label','value','quote'],
                          'rows':[[rid,decisions.get(rid,{}).get('label') if not failed else None,
                                   decisions.get(rid,{}).get('value') if not failed else None,
                                   decisions.get(rid,{}).get('quote') if not failed else None] for rid in ids]}
    review_coverage(summary)
    return summary,steps,[e['record_id'] for e in evidence]
