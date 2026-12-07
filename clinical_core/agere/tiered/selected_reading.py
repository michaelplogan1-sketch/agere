"""Interpret a complete SQL document selection and keep its source keys for later joins."""
import json
import sqlglot
from sqlglot import exp
from sqlglot.lineage import lineage
from types import SimpleNamespace
import os
import re
from datetime import date

from ..gateway import default_ledger_path
from . import bulk_note_review, medication_cohort, models, note_selection, read, store


def requested_finding(question):
    for clause in re.split(r'[?;!]|(?<!\d)\.(?=\s)', question):
        if note_selection.asks_for_meaning(clause):
            return clause.strip()
    return None


def previsit_note_criterion(question):
    """Extract the requested documentary predicate, independently of downstream visit checks."""
    if not re.search(r'\b(?:latest|most recent) such note\b',question,re.I):
        return None
    # Relative lookbacks need a different bound than all available prior notes.
    if re.search(r'\b(?:past|prior|preceding|within|last)\s+\d+\s+(?:months?|weeks?|days?|years?)',question,re.I):
        return None
    for clause in re.split(r'[?;!]',question):
        match=re.search(r'\bnotes?\b[^?;!]{0,60}\bbefore (?:that|the|this) (?:day|visit|appointment)\s+(?:with|that (?:documents?|mentions?|states?))\s+(.+)',clause,re.I)
        if match:
            return ('The original note documents '+match[1].strip().rstrip('.')+
                    '. Judge the meaning of explicit wording, including equivalent instructions. '
                    'Quote its exact words. Distinguish a definite statement from speculation.')
    return None


_TIMED_PLAN=re.compile(
    r'\b(?:in|within|after|every)\s+(?:(?:about|another)\s+)?(?:\d+(?:[-–]\d+)?|a|one|two|three|four|six)\s*(?:hours?|days?|weeks?|months?)\b'
    r'|\b(?:at|by|during) (?:the |their |our )?next (?:scheduled )?(?:appointment|visit|clinic)\b'
    r'|\b(?:tomorrow|next (?:week|month))\b|\b(?:on|by) (?:\d{4}-\d{2}-\d{2}|[A-Z][a-z]{2,8} \d{1,2})\b',re.I)
_REASSESS=re.compile(r'\b(?:re[- ]?check|repeat|reassess|re[- ]?evaluate)\b',re.I)

def explicit_review_evidence(quote):
    """A pending order or intention to arrange care does not specify a recheck or interval."""
    return bool(_TIMED_PLAN.search(quote) or _REASSESS.search(quote))


def scheduled_finding_rows(selection, relation, db, question):
    """Preserve patient membership, tied latest note dates and unresolved originals."""
    records=originals(selection)
    candidates={person:[] for person in selection['schedule_patients']}
    unresolved={person:[] for person in candidates}
    for values in relation['rows']:
        row=dict(zip(relation['columns'],values))
        note=records[row['record_id']]
        if row['label']=='yes' and row.get('quote'):
            candidates[note['patient_id']].append((note['note_date'],note['record_id'],row['quote']))
        elif row['label'] is None:
            unresolved[note['patient_id']].append(note['note_date'])
    followup=bool(re.search(r'\bkept (?:an? |clinic )?(?:appointment|visit)',question,re.I)
                  and re.search(r'\bbetween\b',question,re.I)
                  and not re.search(r'\b(?:same (?:clinician|clinic|facility)|with me|with the same)\b',question,re.I))
    columns=['patient_id','latest_confirmed_note_date','record_id','original_excerpt','unresolved_notes','latest_status']
    if followup:columns+=['kept_appointments_strictly_between','first_kept_appointment_date']
    rows=[]
    for person,matches in candidates.items():
        latest=max((day for day,_,_ in matches),default=None)
        remaining=unresolved[person]
        status=('Unresolved notes could change the latest match' if remaining and (not latest or max(remaining)>=latest)
                else 'Latest matching note confirmed' if latest else 'No matching instruction in the reviewed originals')
        after=()
        if followup:
            after=(None,None) if not latest else db.execute(
                'SELECT count(*),min(scheduled_date) FROM appointment WHERE patient_id=? AND kept=1 '
                'AND scheduled_date>? AND scheduled_date<?',(person,latest,selection['index_day'])).fetchone()
        for day,rid,excerpt in (sorted(m for m in matches if m[0]==latest) or [(None,None,None)]):
            rows.append([person,day,rid,excerpt,len(remaining),status,*after])
    return dict(title='Latest supported note finding by scheduled patient',columns=columns,rows=rows)


def candidate(question, table):
    cols = set(table['columns'])
    sql = table.get('compact_scope', table['sql'])
    # A sample is a valid planning step, never an exhaustive source for a population decision.
    return (len(table['rows']) > 12 and {'record_id', 'patient_id'} <= cols
            and re.search(r'\b(?:document|clinical_note|hie_document|scanned_document)\b', sql, re.I)
            and re.search(r'\b(?:where|join)\b', sql, re.I)
            and not re.search(r'\b(?:limit|offset)\b', table['sql'], re.I)
            and requested_finding(question))


def relative_note_window(question):
    """Recognize a note window relative to a per-patient clinical event in the same clause."""
    pattern = (r'\b(?:clinic(?:al)?\s+|office\s+|progress\s+|care.management\s+)?(?:notes?|documentation|documents?)\b'
               r'[^?;.]{0,65}?\b(\d{1,3})[- ]days?\s+(after|following|before|preceding)\s+'
               r'(?:(?:that|this|the|each|their|its|an?|index|qualifying|most recent|first|last)\s+)*'
               r'(?:reading|result|measurement|test|admission|discharge|visit|appointment|dispensing|fill|order|event)\b')
    matches={(int(n),direction in ('after','following')) for n,direction in re.findall(pattern,question,re.I)}
    return next(iter(matches)) if len(matches)==1 else None


def scope_issue(window, table, db, results):
    """A broad list of note IDs cannot authorize a per-event narrative review."""
    if not window or not table.get('rows'):
        return None
    columns=table.get('columns') or []
    if not {'patient_id','record_id'}<=set(columns):
        return None
    instruction=('The note request is anchored to each qualifying patient event. Use SQL to join the eligible '
        'patient and event date to the original note by patient and the requested time interval. Return record_id, '
        'patient_id, the independent event day AS anchor_date, and the note day AS note_date. '
        'A calendar range or a panel-only join is not an event window. With zero eligible anchors, report the '
        'dependent count as zero and retain any separately requested panel denominator; do not purchase note interpretation.')
    if 'anchor_date' not in columns or not any(k in columns for k in ('note_date','event_date')):
        return instruction
    day_name='note_date' if 'note_date' in columns else 'event_date'
    anchor_index=columns.index('anchor_date');day_index=columns.index(day_name)
    limit,after=window
    for row in table['rows']:
        if not all(isinstance(row[columns.index(k)],str) and row[columns.index(k)] for k in ('patient_id','record_id')):
            return instruction
        try:
            anchor=date.fromisoformat(str(row[anchor_index])[:10])
            note=date.fromisoformat(str(row[day_index])[:10])
        except (ValueError,TypeError,IndexError):
            return instruction
        days=(note-anchor).days if after else (anchor-note).days
        if not 0<=days<=limit:return instruction
    sql=table.get('compact_scope') or table.get('sql','')
    try:
        tree=lineage('anchor_date',sql,{},dialect='sqlite')
        leaves=[(n.expression.name,n.name.split('.')[-1].strip('"')) for n in tree.walk()
                if not n.downstream and isinstance(n.expression,exp.Table)]
    except (sqlglot.errors.SqlglotError,ValueError,KeyError):
        return instruction
    if len(set(leaves))!=1:return instruction
    relation,field=leaves[0]
    if not re.fullmatch(r'[a-zA-Z_][a-zA-Z_0-9]*',field):return instruction
    original={(row[columns.index('record_id')],row[columns.index('patient_id')],str(row[day_index])[:10]) for row in table['rows']}
    wanted={(row[columns.index('patient_id')],str(row[anchor_index])[:10]) for row in table['rows']}
    prior=re.fullmatch(r'ask_result_(\d+)',relation,re.I)
    if prior:
        number=int(prior[1])
        if not 1<=number<=len(results):return instruction
        prev=results[number-1]
        if prev is table or not {'patient_id',field}<=set(prev.get('columns',[])):return instruction
        eligible={(row[prev['columns'].index('patient_id')],str(row[prev['columns'].index(field)])[:10]) for row in prev['rows']}
        if not wanted<=eligible:return instruction
    else:
        if relation in ('record','document','clinical_note','hie_document','scanned_document') or not re.fullmatch(r'[a-zA-Z_][a-zA-Z_0-9]*',relation):
            return instruction
        fields={r[1] for r in db.execute('PRAGMA table_info("'+relation+'")')}
        if not {'patient_id',field}<=fields:return instruction
        anchor_query=f"""SELECT EXISTS(SELECT 1 FROM json_each(?) j WHERE NOT EXISTS
            (SELECT 1 FROM "{relation}" a WHERE a.patient_id=json_extract(j.value,'$[0]')
             AND a."{field}"=json_extract(j.value,'$[1]')))"""
        if db.execute(anchor_query,(json.dumps(sorted(wanted)),)).fetchone()[0]:return instruction
    # Check the supplied note day and subject against the original physical records as well.
    different=db.execute("""SELECT EXISTS(SELECT 1 FROM json_each(?) j WHERE NOT EXISTS
        (SELECT 1 FROM record r WHERE r.record_id=json_extract(j.value,'$[0]')
         AND r.patient_id=json_extract(j.value,'$[1]') AND substr(r.event_date,1,10)=json_extract(j.value,'$[2]')))""",
        (json.dumps(sorted(original)),)).fetchone()[0]
    return instruction if different else None


def originals(table):
    records = {}
    for values in table['rows']:
        row = dict(zip(table['columns'], values))
        rid = row['record_id']
        if not rid or not row['patient_id']:
            raise store.RecipeError('A selected document lacks an original record or patient identifier.')
        if rid in records and records[rid]['patient_id'] != row['patient_id']:
            raise store.RecipeError('A document ID maps to more than one patient in the selection.')
        records[rid] = row
    return records


def therapy_subjects(clause):
    clause=clause.split('?',1)[0]
    if not re.search(r'\b(?:cannot take|intoleran\w*|not (?:taking|on)|missing|below target|titration|dose limit\w*)\b',clause,re.I):
        return {}
    named = {key: pattern for key,pattern in medication_cohort.subjects.items() if pattern.search(clause)}
    if 'rasi' in named and re.search(r'\b(?:ARNI|Entresto|sacubitril)\b',clause,re.I) and not re.search(r'\b(?:ACEi?|ARB|RAASi?|RASi?)\b',clause,re.I):
        del named['rasi']
        named['arni'] = re.compile(r'\b(?:arni|entresto|sacubitril|angiotensin receptor[- ]neprilysin)\b', re.I)
    if named:
        end=re.search(r'\b(?:cannot take|not (?:taking|on)|missing)\b(.*)$',clause,re.I)
        if not end:
            return {}
        remaining=end[1]
        for rx in named.values():
            remaining=rx.sub(' ',remaining)
        allowed=set('or and a an the inhibitor inhibitors antagonist antagonists receptor cannot take one more of any class classes therapy therapies medication medications'.split())
        if set(re.findall(r'[a-z]+',remaining.lower()))-allowed:
            return {}
    return named


def targeted_rubric(subjects):
    from . import attributed_passages
    vocab=dict(subjects)
    additional={'mra':r'aldosterone antagonists?|mineralocorticoid (?:receptor )?(?:blockers?|antagonists?)|finerenone|Inspra|Kerendia',
                'sglt2i':r'sodium[- ]glucose (?:co[- ]?)?transporter[- ]?2|Invokana|Steglatro|Brenzavvy|Inpefa',
                'arni':r'angiotensin[- ]receptor[- ]neprilysin inhibitor|neprilysin inhibitor'}
    for key,pattern in subjects.items():
        if key in additional:
            vocab[key]=re.compile(pattern.pattern+'|'+r'\b(?:'+additional[key]+r')\b',re.I)
    # An unnamed or indirect reference accompanying a decision still needs interpretation.
    indirect=re.compile(r"\b(?:(?:this|that|the new|their|his|her|my|heart|kidney|fluid|water|diabetes|sugar) "
                        r"(?:pill|inhibitor|blocker|drug|medicine|medication)|(?:held|stopped|couldn.t tolerate|cannot take) "
                        r"(?:it|them|one)|gliflozin|neprilysin|aldosterone|mineralocorticoid|glucose.transport)\b",re.I)
    def source_scope(text):
        return not indirect.search(text) and not any(rx.search(text) for rx in vocab.values())
    def cached(text,item):
        return (item.get('decision') in ('documented','no_documented_finding')
                and isinstance(item.get('findings'),list)
                and all(f.get('subject') in vocab and f.get('kind') in medication_cohort.kinds
                        and f.get('quote') and f['quote'] in text for f in item['findings']))
    keys=', '.join(sorted(vocab))
    return SimpleNamespace(subjects=vocab,kinds=medication_cohort.kinds,review_batch=attributed_passages.review_batch,
            version='source-bound-therapy-explanation/2',note_decision_scope='named medication explanations: '+keys,
            instruction='Does this source document a reason for not taking, deferring or limiting a medicine in these classes: '+keys+
                        '? Include linked brand and ingredient names. A prescription or fill alone does not give a reason. '
                        'Do not attribute a reason from a different drug. Distinguish reported reactions, historical decisions and current contraindications.',
            negative_conflict=lambda text:bool(indirect.search(text)),no_explicit_subject=source_scope,valid_cached=cached)


def requested_changes(question, *, prior_vocabulary=False):
    from ..clinical.drug_classes import CLASSES, brands
    from ..clinical.composition_language import drug_surface_forms
    clause=re.search(r'\bchanges? (?:to|in) (.{2,260}?) (?:did|were|are)\b',question,re.I)
    if not clause:
        return {}
    phrases={key.replace('_',' '):[key] for key in CLASSES}
    phrases.update(drug_surface_forms(list(CLASSES),{}))
    phrases.update({'sglt2 inhibitor':['sglt2_inhibitor'],'sglt2i':['sglt2_inhibitor']})
    if prior_vocabulary:
        for phrase in ('iv loop treatment','iv loop therapy','loop diuresis'):
            phrases.pop(phrase,None)
            phrases.pop(phrase+'s',None)
    text=clause[1].lower().replace('-',' ')
    subjects={}
    for term in sorted(phrases,key=len,reverse=True):
        if not re.search(r'(?<!\w)'+re.escape(term)+r'(?!\w)',text):
            continue
        text=re.sub(r'(?<!\w)'+re.escape(term)+r'(?!\w)',' ',text)
        for name in phrases[term]:
            if name not in CLASSES:
                return {}
            previous={'sglt2_inhibitor':'jardiance|farxiga|invokana|sglt[- ]?2i?',
                      'mra':'aldactone|inspra|aldosterone antagonist','arni':'entresto|neprilysin inhibitor',
                      'loop_diuretic':'lasix|bumex'}
            base=CLASSES[name]+r'|\b(?:'+re.escape(name.replace('_',' '))+r'|'+previous.get(name,re.escape(term))+r')\b'
            if prior_vocabulary:
                subjects[name]=re.compile(base,re.I)
                continue
            labels={p for p,ids in phrases.items() if ids==[name]}
            labels.update(brand for brand,data in brands().items() if name in data['classes'])
            aliases='|'.join(re.escape(p) for p in sorted(labels,key=len,reverse=True))
            subjects[name]=re.compile(base+r'|\b(?:'+aliases+r')\b',re.I)
    return {} if set(re.findall(r'[a-z]+',text))-{'or','and','a','an','the','class','classes'} else subjects


def change_rubric(subjects, previous=None):
    from . import indexed_note_review
    categories={'started':'A new treatment actually started or was ordered.',
                'stopped':'A treatment was actually stopped or held.',
                'dose_increased':'An increase was directed or made, including its duration.',
                'dose_decreased':'A decrease was directed or made, including its duration.',
                'deferred':'Explicit decision against a proposed start, stop or dose change. This is not an implemented change.'}
    rubric=targeted_rubric(subjects)
    rubric.kinds=categories
    rubric.version='source-attributed-medication-change/3'
    def source_revision(text):
        if not previous or set(previous)!=set(subjects) or re.search(r'\b(?:begin|began|begun)\b',text,re.I):
            return rubric.version
        # Preserve completed decisions only if the two vocabularies bind identical source offsets per class.
        for key,rx in subjects.items():
            if {m.span() for m in rx.finditer(text)}!={m.span() for m in previous[key].finditer(text)}:
                return rubric.version
        return 'source-attributed-medication-change/2'
    rubric.source_revision=source_revision
    from . import medication_decisions
    rubric.source_changes=medication_decisions.original_decisions
    rubric.note_decision_scope='documented medication changes: '+', '.join(sorted(subjects))
    rubric.instruction=('From the original note, identify only an explicit decision to start, stop, hold, increase, decrease '
           'or defer a change of these drug classes: '+', '.join(subjects)+'. Include the contiguous original source words '
           'with the linked reason, if one is given. A list or prescription history alone does not qualify. A negative '
           'decision such as “did not increase” is a deferral. Distinguish an actual change from a recommendation to consider one. '
           'Do not attribute valsartan in a sacubitril/valsartan combined product to ARB monotherapy.')
    rubric.review_batch=indexed_note_review.review_batch
    def valid_uncertainty(text,item):
        if item.get('decision')!='source_indeterminate':
            return item.get('decision') in ('documented','no_documented_finding')
        parts=item.get('source_uncertainties')
        return bool(isinstance(parts,list) and parts and all(isinstance(v,dict) and v.get('subject') in (None,*subjects)
                      and isinstance(v.get('quote'),str) and v['quote'] and v['quote'] in text for v in parts))
    rubric.valid_cached=lambda text,item: (valid_uncertainty(text,item)
            and isinstance(item.get('findings'),list) and all(f.get('subject') in rubric.subjects and f.get('kind') in categories
            and f.get('quote') and f['quote'] in text for f in item['findings']))
    return rubric


def linked_dispensings(question, table, relation, subjects, db, *, preserve_full=False):
    from ..clinical import medication_state
    request = re.search(
        r'\b(?:fill(?:ed)?|dispens(?:ed|ing))\b[^?;.]{0,55}?\b(?:within|in) (?:the )?(\d{1,3}) days? after'
        r'(?: (?:the |their )?(discharge|note|change))?\b', question, re.I)
    if not request or not subjects or not re.search(r'\b(?:same|that) (?:drug |medicine )?class\b',question,re.I):
        return None
    named_anchor = (request[2] or '').lower()
    anchors = ['discharge'] if named_anchor == 'discharge' else ['note'] if named_anchor else ['discharge','note']
    date_fields = {'discharge':'discharge_date','note':'note_date'}
    columns = table['columns']
    required = {'record_id','patient_id','discharge_date',*(date_fields[anchor] for anchor in anchors)}
    if not required.issubset(columns):
        return None
    if not {'patient_id','drug_class','fill_date','fill_id'} <= {r[1] for r in db.execute('PRAGMA table_info(fill)')}:
        return None
    links = {}
    for values in table['rows']:
        row = dict(zip(columns,values))
        for anchor in anchors:
            if row[date_fields[anchor]]:
                links.setdefault(row['record_id'],set()).add((row['patient_id'],row['discharge_date'],anchor,row[date_fields[anchor]]))
    targets = set()
    for rid,label,subject,quote,person,kind in relation['rows']:
        if label != 'yes' or not quote or subject not in subjects:
            continue
        for pid,discharge,anchor,day in links.get(rid,()):
            if pid == person:
                for drug_class in medication_state.PILLARS.get(subject,[subject]):
                    targets.add((pid,discharge,rid,subject,kind,anchor,day,drug_class))
    sql = """WITH target AS (
        SELECT json_extract(value,'$[0]') person,json_extract(value,'$[1]') discharge_date,
               json_extract(value,'$[2]') note,json_extract(value,'$[3]') therapy,json_extract(value,'$[4]') decision,
               json_extract(value,'$[5]') anchor_kind,json_extract(value,'$[6]') anchor_date,json_extract(value,'$[7]') drug_class
        FROM json_each(:targets))
        SELECT DISTINCT t.person,t.discharge_date,t.note,t.therapy,t.decision,t.anchor_kind,t.anchor_date,f.fill_id,f.fill_date
        FROM target t LEFT JOIN fill f ON f.patient_id=t.person AND f.drug_class=t.drug_class
         AND f.fill_date BETWEEN t.anchor_date AND date(t.anchor_date,:days)
        ORDER BY t.person,t.discharge_date,t.note,t.therapy,t.decision,t.anchor_kind,f.fill_date"""
    days = int(request[1])
    cols,rows = store.run(sql,dict(targets=json.dumps(sorted(targets)),days=f'+{days} days'),db)
    from ..clinical import ask_context
    stats = {'matching_note_therapy_links':len({t[:4] for t in targets}),
             'observed_same_class_fills':len({r[-2] for r in rows if r[-2]}),
             'distinct_fills_by_anchor':{a:len({r[-2] for r in rows if r[5]==a and r[-2]}) for a in anchors},
             'days':days,'anchors':anchors}
    if 'discharge' in anchors:
        stats['days_after_discharge'] = days
    if not preserve_full:
        ask_context.remember('same_class_dispensing',{'columns':cols,'rows':rows,**stats})
    return {'columns':cols,'rows':rows[:40],'total_rows':len(rows),**({'_all_rows':rows} if preserve_full else {}),**stats,
            'interpretation':'Same-patient and same-class pharmacy records. A deferred change remains labeled separately. '
            'Dispensing records supply, not ingestion. When the question leaves the anchor unspecified, both the indexed '
            'discharge and the original note date are shown. An absent qualifying note supplies no pharmacy target.'}


def run(question, table, db):
    clause = table.get('previsit_criterion') or requested_finding(question)
    selected = originals(table)
    ledger = os.environ.get('AGERE_TIERED_S1_LEDGER') or os.environ.get('AGERE_LEDGER_PATH') or default_ledger_path()
    clock = store.as_of(db)
    changes=requested_changes(question)
    subjects = changes or therapy_subjects(clause)
    decisions, positives, ambiguous = {}, [], {}
    if subjects and 'text_chars' in table['columns']:
        rubric=change_rubric(subjects,requested_changes(question,prior_vocabulary=True)) if changes else targeted_rubric(subjects)
        subjects=rubric.subjects
        notes, coverage, attempts = bulk_note_review.review(question,list(selected.values()),rubric,db,clock,ledger)
        for note in notes:
            rid = note['record_id']
            decisions[rid] = None if note['decision'] in ('unreviewed','source_indeterminate') else 'no'
            if note.get('source_uncertainties'):
                ambiguous[rid]=note['source_uncertainties']
            for fact in note.get('findings', []):
                key = fact['subject']
                if key=='rasi' and 'arni' in subjects:
                    key='arni'
                if key not in subjects or not subjects[key].search(fact['quote']):
                    continue
                # A med-list reconciliation or historic regimen alone cannot establish a barrier.
                if not changes and fact['kind'] not in ('reported_reaction','intolerance','dose_decision','gap_reason','historical'):
                    continue
                if fact['kind']=='historical' and not re.search(r'\b(?:due to|because|cited|held for|limited by|contraindicat\w*)\b',fact['quote'],re.I):
                    continue
                positives.append([rid,'yes',key,fact['quote'],note['patient_id'],fact['kind']])
                if decisions[rid] is not None:
                    decisions[rid]='yes'
        resumed = coverage['resumed']
    else:
        docs = store.texts(list(selected),db)
        negative_check=None
        interval_requested=bool(table.get('previsit_criterion') and re.search(r'\binterval\b|follow.up[- ]interval|\brecheck\b',clause,re.I))
        if interval_requested:
            # Timing language makes a screen-negative uncertain, even if the
            # writer omitted the words 'recheck' and 'follow up'.
            negative_check=lambda body:not explicit_review_evidence(body)
        findings,attempts = read.scoped_note_findings(docs,clause,as_of=clock,ledger=ledger,review_model=models.SLM,check_negative=negative_check)
        for rid, row in selected.items():
            finding = findings.get(rid,{})
            status = finding.get('status')
            decisions[rid] = None
            if status in ('no_qualifying_statement','frontier_draft_no_statement'):
                decisions[rid] = 'no'
            elif status=='frontier_draft' and finding.get('quote'):
                if interval_requested and not explicit_review_evidence(finding['quote']):
                    # Preserve uncertain meaning. A verified quotation alone
                    # does not establish the event or timing the user asked for.
                    continue
                decisions[rid] = 'yes'
                positives.append([rid,'yes',None,finding['quote'],row['patient_id'],'source passage'])
        resumed = 0
    matched = {r[0] for r in positives}
    relation = {'columns':['record_id','label','value','quote','patient_id','finding_type'],
                'rows': positives+[[rid,label,None,None,selected[rid]['patient_id'],None] for rid,label in decisions.items()
                                    if rid not in matched or label is None]}
    reviewed = [rid for rid,label in decisions.items() if label is not None]
    unresolved = [rid for rid,label in decisions.items() if label is None]
    summary = {'_relation':relation,'columns':relation['columns'],'rows':positives[:12],'row_count':len(positives),
               'matched_documents':len(matched),'selected_documents':len(selected),'previously_reviewed':resumed,
               'selected_links':len(table['rows']),'verified_quotes':[{'record_id':r[0],'quote':r[3]} for r in positives[:12]],
               'decision_coverage':{'expected':len(selected),'delivered':len(reviewed),'complete':not unresolved},
               'unresolved_documents':unresolved[:40],'unresolved_checks':['selected_records_without_a_definite_finding'] if unresolved else []}
    if ambiguous:
        summary['source_indeterminate_notes']=len(ambiguous)
        summary['source_indeterminate_examples']=[{'record_id':rid,'source_evidence':items} for rid,items in list(ambiguous.items())[:6]]
        summary['examined_originals']=len(set(reviewed)|set(ambiguous))
        summary['outstanding_machine_reviews']=len(set(unresolved)-set(ambiguous))
        summary['unresolved_checks']=(['source_does_not_establish_the_requested_attribution']
                                      +(['selected_records_without_a_completed_review'] if set(unresolved)-set(ambiguous) else []))
    fills=linked_dispensings(question,table,relation,subjects,db,preserve_full=bool(changes))
    pharmacy_rows=fills.pop('_all_rows',[]) if fills else []
    if fills is not None:
        summary['same_class_dispensing']=fills
    if changes:
        from . import medication_decisions
        summary['_evidence_tables']=medication_decisions.tables(table,relation,subjects,db,
                            {'question':question} if fills is not None else None)
        sections=summary['_evidence_tables']
        sections.append({'title':'Additional findings from original notes, including deferrals, patient reports and temporary changes. The same note can also appear in the medication index.',
                         'columns':relation['columns'],'rows':positives})
        if fills is not None:
            sections.append({'title':'Same-class dispensing linked to each original-note finding and index date. Null means no observed dispensing in that interval.',
                             'columns':fills['columns'],'rows':pharmacy_rows})
        from collections import Counter
        by_class = Counter((r[2],r[5]) for r in positives)
        summary['findings_by_class'] = {name:{kind:n for (subject,kind),n in sorted(by_class.items()) if subject==name}
                                       for name in subjects}
        summary['scope']='All selected original notes screened for explicit changes or deferrals attributable to the requested drug classes. Original wording supplies the reason. Deferrals do not count as implemented changes.'
    elif subjects:
        summary['scope']='Signed or received notes checked for a reason attributable to a named therapy, with named ingredients and class aliases. An unrelated barrier or an unlinked medication pronoun cannot establish a class-specific reason.'
    return summary, attempts, reviewed


def discharge_selection(question, db):
    """Select original notes in a user-specified interval around known principal-diagnosis discharges."""
    from . import scoped_analytics
    from ..clinical.patient_ids import NAMED_FORMAT
    if not requested_finding(question) or NAMED_FORMAT.search(question):
        return None
    window=re.search(r'\b(?:notes?|documents?)\s+(?:(?:document|report|describe|show)(?:ed)?\s+)?(?:from\s+)?(\d{1,3})\s+days? before\s+(?:through|to|and)\s+'
                     r'(\d{1,3})\s+days? after (?:the |each )?discharge\b',question,re.I)
    period=re.search(r'\b(?:known\s+)?inpatient\s+(?:stay|discharge|admission)s?\s+with\s+(?:a\s+)?principal\b'
                     r'[^?,;]{0,130}?\s+(?:in|during)\s+((?:19|20)\d\d)\b',question,re.I)
    if not window or not period:
        return None
    # Extra population, attribution, index-event or note-type filters still need a scoped SQL selection.
    modifiers=question[:window.start()]
    if re.search(r'\b(?:except|excluding|only|first|last|surviv\w*|attribut\w*|panel|aged?|transfers?|facility|organi[sz]ation|'
                 r'coded by|cardiology|progress|discharge summaries|signed|adults?|women|men|between|quarter|months?|MSSP|MA\d+)\b',modifiers,re.I):
        return None
    keys={'visit_group':{'visit_group_id','patient_id','has_inpatient','discharge_known','end_date','principal_icd10'},
          'document':{'record_id','patient_id','event_date','text_chars'}}
    if any(not required<={r[1] for r in db.execute('PRAGMA table_info('+table+')')} for table,required in keys.items()):
        return None
    params={'start':period[1]+'-01-01','end':period[1]+'-12-31','before':'-'+window[1]+' days','after':'+'+window[2]+' days'}
    codes=scoped_analytics.clinical_codes(period[0],params)
    if not codes:
        return None
    base=' FROM visit_group WHERE has_inpatient=1 AND discharge_known=1 AND end_date BETWEEN :start AND :end AND '+codes
    sql=('WITH selected_stays AS (SELECT visit_group_id,patient_id,end_date'+base+') '
         'SELECT d.record_id,d.patient_id,i.visit_group_id AS index_id,i.end_date AS discharge_date,'
         'd.event_date AS note_date,d.text_chars FROM selected_stays i JOIN document d ON d.patient_id=i.patient_id '
         'AND d.event_date BETWEEN date(i.end_date,:before) AND date(i.end_date,:after) ORDER BY d.record_id,i.visit_group_id')
    columns,rows=store.run(sql,params,db=db)
    return dict(source='Complete original-document links to known inpatient discharges in the specified principal-code period and note interval.',
                sql=sql,params=params,columns=columns,rows=rows,bound=True,input_only=True,document_selection=True,
                review_before_answer=True,compact_scope='Original note date in the requested interval relative to each eligible known discharge.',
                outstanding='Use the original-note decisions for explicit reasons. Match a dispensing to the documented therapy and its index discharge.')
