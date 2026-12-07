"""Reconcile a note-derived medication index with the original words and observed pharmacy events."""
from collections import defaultdict
from datetime import date
import json
import re

from . import store


def classify(words, ingredient):
    """Recognize a directly attributed medication order or explicit decision against one."""
    verbs = {'begin':'started','start':'started','add':'started','initiate':'started','stop':'stopped','hold':'stopped',
             'discontinue':'stopped','increase':'dose_increased','raise':'dose_increased',
             'decrease':'dose_decreased','reduce':'dose_decreased','lower':'dose_decreased'}
    verb = re.compile(r'\b('+'|'.join(verbs)+r')\s+',re.I)
    for match in verb.finditer(words):
        subject=ingredient.search(words,match.end())
        if not subject or not re.fullmatch(r'(?:(?:the|his|her|oral|IV|home|dose of)\s+){0,3}',words[match.end():subject.start()],re.I):
            continue
        prefix = re.split(r'[.;:\n]', words[:match.start()])[-1]
        negated = re.search(r"(?:\b(?:did|will|would|could|should|do)\s+not|\b(?:declined|deferred|unable)\s+to|\bnot to|\bnever)\s*$",prefix,re.I)
        if negated:
            return 'deferred'
        if re.search(r"\b(?:if|consider|may|might|could|couldn.t|not|never|discuss|whether|recommend considering)\b",prefix,re.I):
            return None
        return verbs[match[1].lower()]
    return None


def tables(selection, relation, subjects, db, dispensing):
    required={'record_id','patient_id','event_date','drug_class','action','drug_key','evidence_text','reason'}
    fields={r[1] for r in db.execute('pragma table_info(note_therapy_change)')}
    if not required<=fields:
        return []
    columns=selection['columns']
    if not {'record_id','patient_id','index_id','note_date','discharge_date'}<=set(columns):
        return []
    choices=defaultdict(list)
    for values in selection['rows']:
        row=dict(zip(columns,values))
        choices[row['record_id']].append(row)
    def proximity(row):
        delta=abs((date.fromisoformat(row['note_date'][:10])-date.fromisoformat(row['discharge_date'][:10])).days)
        return delta,row['discharge_date'],row['index_id']
    nearest={rid:min(group,key=proximity) for rid,group in choices.items()}
    docs=store.texts(nearest,db)
    materials=['record_id','patient_id','drug_class','drug_key','action','evidence_text','reason',
               'dictated','sound_alike_corrected','fills_after_180d']
    optional=[m if m in fields else 'NULL AS '+m for m in materials]
    sql=('SELECT DISTINCT '+','.join(optional)+' FROM note_therapy_change WHERE record_id IN '
         '(SELECT value FROM json_each(:ids)) AND drug_class IN (SELECT value FROM json_each(:subjects))')
    _,source=store.run(sql,{'ids':json.dumps(list(nearest)),'subjects':json.dumps(list(subjects))},db)
    original=defaultdict(list)
    for rid,label,subject,words,person,kind in relation['rows']:
        if label=='yes' and subject in subjects:
            original[rid,subject].append((kind,words))
    adjudicated=[]
    for rid,pid,subject,drug,action,words,reason,dictated,corrected,index_fills in source:
        row=nearest[rid]
        if row['patient_id']!=pid:
            continue
        verified=bool(words and words in docs.get(rid,{}).get('text','') and subjects[subject].search(words))
        kind=classify(words,subjects[subject]) if verified else None
        if not kind and verified:
            matches={k for k,p in original[rid,subject] if words in p or p in words}
            if len(matches)==1:
                kind=next(iter(matches))
        linked_reason=None
        if kind and verified:
            why=re.search(r'\b(?:because(?: of)?|due to|secondary to|owing to)\s+(.+?)(?:[.;]|$)',words,re.I)
            if why:
                linked_reason=why[0]
            elif reason and reason.lower() in words.lower():
                linked_reason=reason
            elif kind!='deferred' and ';' in words:
                context=words.split(';',1)[0].strip()
                if re.search(r'\b(?:appears?|worsen\w*|symptomatic|reports?|developed|concern for)\b',context,re.I):
                    linked_reason=context
        adjudicated.append([rid,pid,row['index_id'],row['note_date'],row['discharge_date'],subject,drug,
            action,kind or 'unresolved',reason,linked_reason,words if verified else None,dictated,corrected,index_fills])
    keys=['note_id','patient_id','nearest_stay','note_date','discharge_date','class','drug','indexed_action','original_decision',
          'indexed_reason','source_reason_or_associated_assessment','verified_original_words','dictated','sound_alike_corrected','indexed_fills_180d']
    # Attach the independently counted same-class fills, including indexed assertions the reader initially missed.
    from .selected_reading import linked_dispensings
    if dispensing and adjudicated:
        evidence={'rows':[[a[0],'yes',a[5],a[11],a[1],a[8]] for a in adjudicated if a[11] and a[8]!='unresolved']}
        additional=linked_dispensings(dispensing['question'],selection,evidence,subjects,db,preserve_full=True)
        if additional:
            from ..clinical import ask_context
            all_rows=additional.pop('_all_rows')
            counts=defaultdict(set)
            for person,day,note,therapy,kind,anchor,anchor_date,fill_id,fill_day in all_rows:
                if fill_id:counts[note,day,therapy,kind,anchor].add(fill_id)
            for anchor in additional['anchors']:
                keys.append(f"observed_{additional['days']}d_fills_after_{anchor}")
                for a in adjudicated:
                    a.append(len(counts[a[0],a[4],a[5],a[8],anchor]) if a[8]!='unresolved' else None)
            ask_context.remember('indexed_decision_dispensing',additional)
    grouped=defaultdict(list)
    for a in adjudicated:
        grouped[a[5],a[8]].append(a)
    summary=[]
    for subject in subjects:
        for kind in sorted(k for drug,k in grouped if drug==subject) or ['no indexed action']:
            group=grouped[subject,kind]
            summary.append([subject,kind,len(group),len({a[2] for a in group}),sum(bool(a[9]) for a in group),
                sum(bool(a[10]) for a in group),sum(not a[9] and bool(a[10]) for a in group)])
    return [{'title':'Note-derived medication actions checked against original wording. Each note is assigned to its nearest eligible discharge.',
             'columns':['class','source_decision','indexed_note_drug_actions','distinct_stays','with_indexed_reason','with_written_reason_or_assessment','written_but_missing_from_index'],
             'rows':summary},
            {'title':'Source wording, dates and dispensing for each indexed action. A missing reason or fill index is unknown. A dispensing records supply.',
             'columns':keys,'rows':sorted(adjudicated,key=lambda a:(a[8]=='deferred',a[5],a[3],a[0]))}]


def original_decisions(rubric, text):
    """Return literal actions when every named action can be bound. Otherwise let the reader resolve the scope."""
    from .indexed_note_review import sentences
    ambiguous = re.compile(r"\b(?:begin|began|begun|held|stopped|start(?:ed)?|stop|hold|chang(?:e|ed)|discontinu\w*|"
                           r"increas\w*|decreas\w*|reduc\w*|doubl\w*|rais\w*|lower\w*|initiat\w*|"
                           r"switch\w*|titra\w*|defer\w*|add(?:ed)?|restart\w*|resume\w*|uptitrat\w*|"
                           r"wean\w*|discontinu\w*|half|halve\w*|adjust\w*|withhold\w*|withdraw\w*)\b",re.I)
    statements=[text[a:b].strip() for a,b in sentences(text)]
    matched=[]
    for i,statement in enumerate(statements):
        names=[k for k,rx in rubric.subjects.items() if rx.search(statement)]
        if not names: continue
        for neighbor in statements[max(0,i-1):i]+statements[i+1:i+2]:
            if ambiguous.search(neighbor) and not any(rx.search(neighbor) for rx in rubric.subjects.values()):
                return None
        if not ambiguous.search(statement): continue
        if len(names)>1:
            return None
        kind=classify(statement,rubric.subjects[names[0]])
        if not kind:
            return None
        matched.append({'subject':names[0],'kind':kind,'quote':statement})
    # An unanchored possible finding or an indirect reference requires further reading.
    return matched if matched else None
