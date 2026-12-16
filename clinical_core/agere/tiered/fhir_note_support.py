"""Typed local System One judgment for passage relevance, never whole-answer approval."""
import re
from ..clinical import system_one

TASK = 'fhir_note_alignment'
OPTIONS = {'aligned': 'Passage discusses a requested topic.',
           'unrelated': 'Passage does not discuss the requested topics.'}
STOP = set('the their what how was were from with that who when where this they which did after '
           'during notes note patient visit clinic medical asked documented about according signed '
           'report text clinician recorded findings that chart have appointment office said team '
           'earlier before would showed doctor august october september july does also under cite '
           'original current check into should tell show give record both results people says'.split())


def terms(text):
    text = re.sub(r'\b(?:drugs?|medicines?|medications?)\b', 'medication', text.lower())
    text = re.sub(r'\b(?:dyspnea|shortness of breath)\b', 'breathlessness', text)
    return {w.rstrip('s') for w in re.findall(r'[a-z]{4,}', text) if w not in STOP}


def inputs(request, passages):
    # A comparison belongs in the features. A bag of the raw strings alone cannot
    # distinguish a shared word from two words in the same medical domain.
    query = terms(request)
    seen = terms(' '.join(passages))
    shared = query & seen
    signature = ('zero_matches' if not shared else 'one_match' if len(shared)==1 else 'several_matches')
    features = f'{signature} ' * 3 + ' '.join(sorted(shared))
    return ('Select a note passage for this request. '+request,
            [{'id':'features','text':features}, {'id':'passages','text':'\n'.join(passages)}])


def review(request, passages, day):
    question, evidence = inputs(request, passages)
    outcome = system_one.decide(question, OPTIONS, evidence, as_of=day, task_key=TASK,
                                order=(), allow_live=False, select_source=False)
    who = outcome.get('decided_by')
    return {'component':'system_one', 'operation':TASK, 'label':outcome['label'],
            'decided_by':who, 'steps':outcome.get('steps',[]), 'paid_calls':0,
            'status':'decided' if who else 'abstained' if outcome.get('steps') else 'no_eligible_student',
            'authority':'passage_ranking_only'}


def rank(question, proposals, day):
    """Rank each original passage independently, matching the student's training inputs."""
    decisions=[review(question,[span],day) for span in proposals]
    labels=[d['label'] if d['decided_by']=='local_student' else 'unknown' for d in decisions]
    ordered=[p for label in ('aligned','unknown') for p,value in zip(proposals,labels) if value==label]
    decided=any(value!='unknown' for value in labels)
    receipt={**decisions[0], 'label':None, 'decided_by':'local_student' if decided else None,
             'status':'decided' if decided else decisions[0]['status'],
             'decisions':labels, 'steps':[step for r in decisions for step in r['steps']]}
    return ordered,receipt
