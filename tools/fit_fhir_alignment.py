"""Create an isolated, task-bound System One artifact from authored synthetic topic pairs.

Use the project interpreter with PYTHONPATH=. and an empty private output directory.
No model files, distillation observations or chart data are read from the installed profiles.
"""
from pathlib import Path
import os
import sys
import json
import hashlib
from tempfile import TemporaryDirectory
from clinical_core.agere.clinical import system_one_student as student
from clinical_core.agere.tiered import fhir_note_support as task

# Topic families for development and verification are disjoint. The task is
# relevance for ranking verbatim candidates, not inference of medical facts.
TRAIN = [
    ('rash location','A rash appeared on the forearm.'),
    ('nighttime cough','Nighttime cough disturbed sleep.'),
    ('hearing aid','Hearing aid needs a new battery.'),
    ('shoulder motion','Shoulder motion is limited.'),
    ('weight bearing','Partial weight bearing using crutches.'),
    ('dietary sodium','Patient is limiting dietary sodium.'),
    ('tremor severity','Mild tremor on reaching.'),
    ('school absence','School absence lasted a week.'),
    ('vision loss','Denies loss of vision.'),
    ('swallowing symptoms','Swallowing has improved.'),
    ('tobacco exposure','No reported tobacco exposure.'),
    ('heel ulcer','Heel ulcer is smaller.'),
    ('morning stiffness','Stiffness lasts ten minutes.'),
    ('stair tolerance','Able to climb one stair at a time.'),
    ('ankle mobility','Ankle range of motion is normal.'),
    ('sleep quality','Wakes from sleep twice.'),
    ('recent falls','Two falls since the last assessment.'),
    ('dialysis access','Dialysis access examined yesterday.'),
    ('vaccine reaction','No vaccine reaction was noted.'),
    ('driving restrictions','Avoid driving while symptomatic.'),
    ('support network','Family support available.'),
    ('travel history','No recent travel.'),
    ('food insecurity','Screened for food insecurity.'),
    ('weight loss','No unintentional weight loss.'),
]
CHECK = [
    ('transportation barriers','Transportation provided by family.'),
    ('dental pain','Dental pain is getting worse.'),
    ('language preference','Preferred language is Spanish.'),
    ('sleepwalking episodes','No further sleepwalking.'),
    ('exercise program','Has started a walking exercise program.'),
    ('lighting changes','Improved home lighting.'),
    ('headache frequency','Headache every morning.'),
    ('stool consistency','Loose stool yesterday.'),
    ('walking endurance','Walking distance is increasing.'),
    ('bladder control','Bladder control improved.'),
    ('wound drainage','No visible wound drainage.'),
    ('inhaler technique','Inhaler technique was reviewed.'),
]


def examples(pairs, patterns):
    for i,(topic,text) in enumerate(pairs):
        for pattern in patterns:
            q = pattern.format(topic)
            yield q, [text], 'aligned'
            other = next(candidate for _,candidate in pairs[i+1:]+pairs[:i]
                         if not task.terms(topic) & task.terms(candidate))
            yield q, [other], 'unrelated'


def train(output):
    output.mkdir(exist_ok=False,parents=True)
    os.environ.update(AGERE_SYSTEM_ONE_STUDENTS=str(output),AGERE_SYSTEM_ONE_STUDENT='on',
                      AGERE_SYSTEM_ONE_DISTILL=str(output/'unused.sqlite3'))
    rows = []
    for q,spans,label in examples(TRAIN,['What was noted about {}?', 'Summarize {}.', 'What did the note say about {}?']):
        question,evidence = task.inputs(q,spans)
        rows.append(student.example(question,task.OPTIONS,evidence,label,source='synthetic_alignment'))
    m = student.fit(task.TASK,gold=rows)
    if not m['decides']:
        raise ValueError('Cross-fit gate did not clear')
    checks = []
    for q,spans,label in examples(CHECK,['Describe the recorded {}.']):
        r = task.review(q,spans,None)
        checks.append({'expected':label,'actual':r['label'],'decider':r['decided_by']})
    wrong = [r for r in checks if r['actual'] not in ('unknown',r['expected'])]
    correct = sum(r['actual']==r['expected'] for r in checks)
    report = dict(task=task.TASK,feature_sha256=hashlib.sha256(Path(task.__file__).read_bytes()).hexdigest(),
                  contract=student.input_contract(),scope='synthetic lexical relevance only',training_rows=m['rows'],
                  cross_fit=m['cross_fitted'],checks=checks,correct=correct,errors=len(wrong),
                  model_sha256=hashlib.sha256((output/(task.TASK+'.joblib')).read_bytes()).hexdigest())
    (output/'qualification.json').write_text(json.dumps(report,indent=2)+'\n')
    print(m['cross_fitted'],correct,len(checks),len(wrong))
    if wrong or correct < 20:
        raise ValueError('Insufficient held-out alignment performance')


def main(output):
    # Expose no weights at the deployment path until both validation stages pass.
    if output.exists():
        raise FileExistsError('Choose an unused private student directory.')
    output.parent.mkdir(parents=True,exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as tmp:
        path=Path(tmp)/'qualified'
        train(path)
        path.rename(output)


if __name__ == '__main__':
    main(Path(sys.argv[1]).resolve())
