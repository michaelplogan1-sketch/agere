"""Local System One source ranker. Learns where to read, never what to answer.

Inputs are fixed semantic relationships, not question, person or document IDs.
Weights are plain JSON. A posterior is a retrieval signal only, never evidence.
"""
from functools import lru_cache
import json
import math
from pathlib import Path
import re

from . import system_one_student

VERSION = 'fhir-source-pairs/1'
MODEL = Path(__file__).with_name('fhir_source_pairs.json')
TYPES = ('lab','exam','report','service','vital','prescription','administration','immunization','note','encounter')
INTENT = {
    'lab':r'\b(?:results?|labs?|levels?|positive|negative|recheck|draws?|specimen|samples?|blood count|swab|pcr|test(?:ed)?)\b',
    'exam':r'\b(?:exam(?:ination)?|examined|inspection|on assessment|on reassessment|on palpation|range of motion)\b',
    'report':r'\b(?:imaging|films?|radiographs?|ct|mri|x.ray|ultrasound|scan|radiolog\w*|report|impression)\b',
    'service':r'\b(?:orders?|ordered|referrals?|pending|requests?|still active|completed)\b',
    'vital':r'\b(?:pressure|saturation|vitals?|bmi|weight|pulse|heart rate|temperature|height)\b',
    'prescription':r'\b(?:prescri\w+|directions?|course|strength|pharmacy|per day|dispense|discharge medication)\b',
    'administration':r'\b(?:actually|dose|given|administer\w*|received?|got|give|route|infused|injected|treated with|iv fluid)\b',
    'immunization':r'\b(?:vaccin\w*|shots?|immuniz\w*|tdap|mmr|hpv|varicella)\b',
    'note':r'\b(?:notes?|plan\w*|told|recommended?|instructions?|review\w*|who|documented|reported|advi\w+|clinician|next|return|follow.up|due|when|how soon|why|consult|should|doctor|chose|asked|assessment|said|want\w*)\b',
    'encounter':r'\b(?:visit type|arrival|admission|encounter status)\b',
}
ROLES = {
    'provider':r'\b(?:provider|doctor|physician|clinician|diagnos\w*|history|assessment|hpi|mdm)\b',
    'instructions':r'\b(?:instructions?|home|after.visit|discharge sheet|return to|follow.up|advised|told|supposed to)\b',
    'procedure':r'\b(?:procedure|repair|cauter\w*|drain\w*|removed|incision)\b',
    'consult':r'\b(?:consult\w*|specialist)\b',
    'triage':r'\btriage\b',
    'nursing':r'\b(?:nursing|nurse)\b',
}
ABBR = {'ef':'ejection fraction','lvef':'ejection fraction','bp':'blood pressure','spo2':'oxygen saturation',
        'o2':'oxygen','hr':'heart rate','a1c':'hemoglobin a1c','hba1c':'hemoglobin a1c','hgb':'hemoglobin',
        'wbc':'leukocytes','ck':'creatine kinase','flu':'influenza','chickenpox':'varicella',
        'crp':'c reactive protein','esr':'erythrocyte sedimentation rate','pt':'physical therapy',
        'ot':'occupational therapy','ldl':'low density lipoprotein','pcp':'primary care','afib':'atrial fibrillation'}
STOP = frozenset('what how when where which that after before patient there these dosage tablet concentration injection level levels oral order from their about taken report result note provider clinician this given have test panel exam visit time what clinical emergency chart documented follow both were each actual during review record clinic doctor last measured recorded form show shows first with same medication plan focused examination'.split())


def words(text):
    return {w.rstrip('s') for token in re.findall(r'[a-z0-9]+',text.lower())
            for w in ABBR.get(token,token).split()
            if len(w)>1 and not w.isdigit() and w not in STOP}


def features(question, hint, kind, label, only=False):
    q=question.lower()
    label=label.lower()
    h=hint.lower()
    key=words(label)
    overlap=len(key & words(q))
    role=[pattern for name,pattern in ROLES.items() if kind=='note' and name in label]
    return {
        **{t:int(t==kind) for t in TYPES},
        'requested_type':int(bool(re.search(INTENT[kind],q))),
        'hint_type':int(bool(re.search(INTENT[kind],h))),
        'one_of_type':int(only),
        'name_overlap':min(3,overlap),
        'full_match':int(bool(key) and key <= words(q)),
        'name_ratio':overlap/max(1,len(key)),
        'unambiguous_type':int(only and bool(re.search(INTENT[kind],q))),
        'role_requested':int(any(re.search(rx,q) for rx in role)),
        'role_hint':int(any(re.search(rx,h) for rx in role)),
        'hint_only':int(only and bool(re.search(INTENT[kind],h))),
        'recorded_action':int(kind=='administration' and bool(re.search(r'\b(?:gave|given|receive[d]?|administered|got|give)\b',q))),
        'written_plan':int(kind=='note' and bool(re.search(r'\b(?:said|told|planned|return|discharge|follow.up|plan|instructions?|next|note|advi\w*)\b',q))),
        'procedure_role':int(kind=='note' and 'procedure' in label and 'procedure' in q),
        'narrative':int(kind=='note' and not any(re.search(INTENT[t],q) for t in TYPES if t!='note')),
    }


@lru_cache(maxsize=1)
def model():
    try:
        spec=json.loads(MODEL.read_text())
        if (spec['version']==VERSION and spec['qualification']['folds']>=3 and
            spec['qualification']['top_record']>spec['qualification']['lexical'] and
            all(math.isfinite(c) for c in (*spec['weights'].values(),spec['intercept']))):
            return spec
    except (OSError,ValueError,KeyError,TypeError,AttributeError):
        return None


def scores(question,hint,rows):
    """Score each distinct resource once. Repeated spans are not extra votes."""
    from collections import Counter
    spec=model() if system_one_student.enabled() else None
    if not spec:
        return {}
    unique={c.reference():c for c in rows}
    freq=Counter(c.kind for c in unique.values())
    result={}
    for ref,c in unique.items():
        x=features(question,hint,c.kind,c.label,freq[c.kind]==1)
        if x.keys()!=spec['weights'].keys():
            return {}
        z=spec['intercept']+sum(value*spec['weights'][k] for k,value in x.items())
        result[ref]=1/(1+math.exp(-max(-50,min(50,z))))
    return result


def fit_reviewed(examples):
    """Offline only. Fit on independently reviewed, complete source sets.

    The unit of cross-validation is the person. The unit of supervision is
    one clause and its complete set of reference records. Never call from
    Ask or use a model's unreviewed result as a target. No identifiers or
    question text are part of the returned artifact.
    """
    from collections import Counter
    from sklearn.linear_model import LogisticRegression
    from sklearn.model_selection import GroupKFold
    import numpy as np

    x, y, groups, queries = [], [], [], []
    columns = list(features('', '', 'note', ''))
    for example in examples:
        if example.get('reviewed') is not True or example.get('complete') is not True:
            raise ValueError('An incomplete or unreviewed example cannot teach source selection.')
        records={c.reference():c for c in example['candidates']}
        target=set(example['reference_set'])
        if not example['subject'] or not target or not target<=records.keys():
            raise ValueError('A complete independent source set and subject are required.')
        counts=Counter(c.kind for c in records.values())
        start=len(x)
        for ref,c in records.items():
            values=features(example['part'],example['hint'],c.kind,c.label,counts[c.kind]==1)
            x.append([values[name] for name in columns])
            y.append(int(ref in target))
            groups.append(example['subject'])
        queries.append(slice(start,len(x)))
    if len(set(groups))<5 or len(set(y))<2:
        raise ValueError('Require at least five distinct people and both source labels.')
    X=np.asarray(x)
    Y=np.asarray(y)
    def train(X,Y):
        return LogisticRegression(C=1,max_iter=500,random_state=47).fit(X,Y)
    def top_record(scores):
        return sum(int(Y[q][np.argmax(scores[q])]) for q in queries)
    oof=np.zeros(len(y))
    for training,held in GroupKFold(n_splits=5).split(X,Y,groups):
        fitted=train(X[training],Y[training])
        oof[held]=fitted.predict_proba(X[held])[:,1]
    lexical=X[:,columns.index('name_overlap')]+.1*X[:,columns.index('name_ratio')]
    stats=dict(folds=5,subjects=len(set(groups)),requests=len(queries),rows=len(y),
               positives=int(Y.sum()),top_record=top_record(oof),lexical=top_record(lexical))
    if stats['top_record']<=stats['lexical']:
        raise ValueError('Candidate did not improve first-record retrieval.')
    fitted=train(X,Y)
    return dict(version=VERSION,qualification=stats,intercept=round(float(fitted.intercept_[0]),8),
                weights={col:round(float(v),8)for col,v in zip(columns,fitted.coef_[0])})
