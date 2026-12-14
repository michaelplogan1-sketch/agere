"""Local, source-grounded clinical teaching and clinical-bottle confirmation."""
import base64
from collections import Counter
from contextlib import closing
from hashlib import file_digest
import json
import os
from pathlib import Path
import socket
import sqlite3
import sys
from uuid import uuid4

from bench.clinical_recursive_cases import CASES,ROLES
from clinical_core.agere import workspace_api
from clinical_core.agere.onboarding import workspace_stack
from clinical_core.agere.onboarding.workspace import Workspace
from clinical_core.agere.tiered import bottles, clinical_note_evidence as engine, store


ROOT=Path(sys.argv[1]).resolve()
ROOT.mkdir(parents=True,exist_ok=False)


def write(path,value):
    path.write_text(json.dumps(value,indent=2,ensure_ascii=False)+'\n')


def db(path):
    return closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True))


def digest(path):
    with path.open('rb') as inp:
        return file_digest(inp,'sha256').hexdigest()


def init_source(index):
    name=('clinical-teaching','clinical-larch-holdout','clinical-quartz-holdout')[index]
    dates=('2043-03','2045-10','2046-02')
    month=dates[index]
    folder=ROOT/'raw'/name/'fhir_bulk'/name/month
    folder.mkdir(parents=True)
    rid=f'{name}-person'
    patient={'reference':'Patient/'+rid}
    resources=[{'resourceType':'Patient','id':rid,'active':True,'birthDate':'1974-02-12','gender':'female',
        'name':[{'text':'Synthetic Evidence Patient','family':'Evidence','given':['Synthetic']}],
        'identifier':[{'system':'http://example.org/synthetic-mrn','value':name+'-100'}]}]
    targets={}
    for serial,(topic,(phrases,variants)) in enumerate(CASES.items(),1):
        note=f'{name}-{serial:02d}'
        expected=variants.split('|')[index]
        if index:
            for old,new in (('statin','water pill'),('every morning','each evening'),('furosemide','antibiotic'),
                            ('4.3 mmol/L','4.7 mmol/L'),('1.2 mg/dL','1.4 mg/dL'),('three liters','four liters'),
                            ('left pleural','right pleural'),('serous drainage','light drainage'),
                            ('previous evening','previous afternoon'),('after lunch','after breakfast'),
                            ('treatment choices','choices about surgery'),('family member','neighbor')):
                expected=expected.replace(old,new)
        # A competing assessment in the same note tests whether the requested finding is isolated.
        distractor=CASES['allergy'][1].split('|')[index] if topic not in ('allergy','wound') else CASES['oxygen'][1].split('|')[index]
        report=expected+' '+distractor if serial%2 else distractor+' '+expected
        date=f'{month}-{(serial%7)+4:02d}'
        resources.append({'resourceType':'DocumentReference','id':note,'subject':patient,'status':'current','docStatus':'final',
            'date':date+'T11:30:00Z','description':'Synthetic clinical encounter note',
            'type':{'coding':[{'system':'http://loinc.org','code':'34109-9'}]},
            'content':[{'attachment':{'contentType':'text/plain','data':base64.b64encode(report.encode()).decode()}}]})
        targets[topic]=(f'DocumentReference/{note}',expected)
    if index==2:
        (folder/f'Notes_{month.replace("-","")}18.ndjson').write_text(''.join(json.dumps(x)+'\n' for x in resources))
    else:
        write(folder/f'Notes_{month.replace("-","")}18.json',{'resourceType':'Bundle','type':'collection',
               'entry':[{'resource':item} for item in resources]})
    ws=Workspace.create(name,str(ROOT/'raw'/name),root=ROOT/'workspaces',as_of=month+'-28',raw='none')
    assert ws.run()['status']=='ready' and workspace_stack.prepare(ws)['supported']
    source=ws.dir/'pipeline/semantic.sqlite3'
    with db(source) as con:
        mapped={}
        for fact,(ref,sentence) in targets.items():
            record,person,available,text=con.execute("""SELECT record_id,patient_id,available_date,json_extract(payload,'$.text')
                 FROM record WHERE stream='notes' AND json_extract(payload,'$.source_document_id')=?""",(ref,)).fetchone()
            assert sentence in text and available<=month+'-24'
            mapped[fact]=(ref,sentence,record,person)
    cases=[]
    for fact,(ref,span,record,person) in mapped.items():
        for role,term in zip(ROLES,CASES[fact][0].split('|')):
            if index==0:
                prompt=f'For patient {person}, in {ref}, as of {month}-24. What does the chart say about {term}? Cite the original note.'
            elif index==1:
                prompt=f'As of {month}-24, for patient {person}, from {ref}. What did the record document about {term}? Cite the exact note.'
            else:
                prompt=f'In {ref}, for patient {person}, using records received by {month}-24. Quote the record wording about {term}. Link to the original note.'
            cases.append({'role':role,'topic':fact,'question':prompt,'term':term,'record':record,
                          'source_id':ref,'quote':span,'cutoff':month+'-24'})
    return ws,cases,digest(source)


def check_scope():
    assert os.environ.get('AGERE_CLAUDE_TRANSPORT')=='off'
    try:
        socket.create_connection(('192.0.2.1',443),timeout=.5)
        raise RuntimeError('Expected network denial')
    except PermissionError:
        pass


def notebook(ws,cases, *, bottled):
    output=[]
    pipe=ws.dir/'pipeline'
    for number,case in enumerate(cases,1):
        # One independent note read per topic and source. The other phrasings
        # test route invariance with the same checked source and recipe.
        os.environ['AGERE_MEDGEMMA_CLINICAL_READING']='on' if case['role']=='physician' else 'off'
        q=case['question']
        bindings=engine.bind(q)
        assert bindings and bindings['topic']==case['topic'],q
        status,data=workspace_api.handle('POST',f'/api/workspaces/{ws.slug}/ask',
                {'question':q,'conversation_id':'clinical-recursive-'+uuid4().hex},root=ROOT/'workspaces')
        assert status==200 and data['status']=='answered',(q,data.get('headline'),data.get('missing'))
        assert data['final_tier']==('bottles' if bottled else engine.OPERATION),q
        refs=data['record_citations']['sources']
        assert [(ref['record_id'],ref['source_id'],ref['field'],ref['excerpt']) for ref in refs]==[
            (case['record'],case['source_id'],'text',case['quote'])],(q,refs)
        assert data['evidence_contract']['completion_status']=='verified'
        assert data['evidence_contract']['request']['availability_cutoffs']==[case['cutoff']]
        cost=data['cost_receipt']
        assert cost['accounting_complete'] and cost['paid_calls']==cost['usd']==0 and not cost['calls_by_model']
        with db(pipe/'answers.sqlite3') as con:
            meter,=con.execute('SELECT payload FROM answer_costs WHERE question_id=?',(cost['question_id'],)).fetchone()
        assert not any(json.loads(meter)['tokens'].values())
        planner=json.loads((pipe/'answer-workspaces'/data['action_context']['id']/'answer.json').read_text())['planner_receipt']
        # The answer context is shared by equivalent paraphrases. Count the
        # fresh reader receipt once for the first question per original note.
        readers=[item for item in planner['steps'] if item.get('component')=='medgemma2'] if case['role']=='physician' else []
        output.append({'role':case['role'],'topic':case['topic'],'record':case['record'],'quote':case['quote'],
                       'bottle':bottled,'local_medgemma_reads':len(readers),'local_medgemma_accepted':sum(r['accepted'] for r in readers),
                       'hosted_calls':0})
        if number%16==0:
            print(ws.slug,number,'exact answers',flush=True)
    return output


def plant_bottle(ws,case,proof):
    pipeline=ws.dir/'pipeline'
    params=engine.bind(case['question'])
    recipe={'sql':engine.SQL,'question_template':engine.TEMPLATE,'grain':engine.GRAIN,
            'rebind':list(params),'params':{key:{'type':'text','value':value} for key,value in params.items()}}
    with store.bind_stack(pipeline),closing((book:=bottles.Bottles(pipeline/'bottles.sqlite3')).db):
        ident,error=book.add(engine.TEMPLATE.format_map(params),recipe,
            {'ok':True,'independent_teaching_sha256':digest(proof)},
            {'native_workflow':engine.WORKFLOW,'native_workflow_source':str(pipeline/'semantic.sqlite3')},
            status='validated_native')
    assert ident and error is None
    return ident


def qwen_curriculum(cases):
    """Measure bounded Qwen routing on natural role phrasing, independent of source answers."""
    try:
        import mlx.core as mx
        from mlx_lm import load
    except (ImportError,RuntimeError) as error:
        return {'attempted':0,'correct':0,'status':type(error).__name__}
    try:
        model,tokenizer=load(os.environ['AGERE_BASE_MODEL'],trust_remote_code=False)
    except (OSError,ValueError,RuntimeError,TypeError) as error:
        return {'attempted':0,'correct':0,'status':type(error).__name__}
    labels=list('ABCDEFGHIJKLMNOP')
    fields=list(CASES)
    tokens=[tokenizer.encode(x,add_special_tokens=False) for x in labels]
    assert all(len(x)==1 for x in tokens)
    device=mx.array([seq[0] for seq in tokens])
    names='\n'.join(f'{letter}: {CASES[topic][0].split("|",1)[0]}' for letter,topic in zip(labels,fields))
    decisions=[]
    for case in cases:
        dialog=[{'role':'system','content':'Choose the clinical evidence topic sought by the question. Output one letter.\n'+names},
                {'role':'user','content':case['question']}]
        prompt=tokenizer.apply_chat_template(dialog,tokenize=False,add_generation_prompt=True,enable_thinking=False)
        inputs=mx.array([tokenizer.encode(prompt,add_special_tokens=False)])
        logits=model(inputs)[0,-1,device]
        index=int(mx.argmax(logits).item())
        decisions.append({'role':case['role'],'term':case['term'],'expected':case['topic'],'chosen':fields[index]})
    return {'attempted':len(decisions),'correct':sum(x['expected']==x['chosen'] for x in decisions),'decisions':decisions}


def main():
    check_scope()
    datasets=[init_source(i) for i in range(3)]
    seal=ROOT/'frozen.json'
    write(seal,{ws.slug:{'source_sha256':sha,'cases':cases} for ws,cases,sha in datasets})
    sealed=digest(seal)
    teach,cases,_=datasets[0]
    seed=sum(bool(engine.bind(case['question'],seed=True)) for case in cases)
    checked=notebook(teach,cases,bottled=False)
    proof=ROOT/'teaching.json'
    write(proof,{'teaching_cases':len(checked),'seed_route_hits':seed,'verified_route_hits':len(checked),'cases':checked})
    prior=os.environ.get('AGERE_REVIEWED_QWEN_RECEIPT')
    if prior:
        prior_qwen=json.loads(Path(prior).read_text())
        assert prior_qwen['attempted']==64 and len(prior_qwen['decisions'])==64
        write(ROOT/'qwen-teaching.json',prior_qwen)
    else:
        write(ROOT/'qwen-teaching.json',qwen_curriculum(cases))
    results={}
    for ws,case_set,_ in datasets[1:]:
        ident=plant_bottle(ws,case_set[0],proof)
        rows=notebook(ws,case_set,bottled=True)
        with db(ws.dir/'pipeline/bottles.sqlite3') as con:
            assert con.execute('SELECT count(*),sum(uses) FROM bottle WHERE id=? AND status=?',
                (ident,'validated_native')).fetchone()==(1,64)
        results[ws.slug]={'bottle_id':ident,'cases':rows}
    assert digest(seal)==sealed and all(digest(ws.dir/'pipeline/semantic.sqlite3')==sha for ws,_,sha in datasets)
    unseen=[row for value in results.values() for row in value['cases']]
    write(ROOT/'verification.json',{'revision':os.environ['AGERE_EVALUATED_REVISION'],
          'teaching':len(checked),'seed_admission':seed,'unseen':len(unseen),'correct':len(unseen),
          'exact_citations':len(unseen),'bottle_hits':len(unseen),'by_role':dict(Counter(row['role'] for row in unseen)),
          'facets':list(CASES),'external_network_denied':True,'hosted_calls':0,'hosted_tokens':0,
          'local_medgemma_teaching':sum(x['local_medgemma_reads'] for x in checked),
          'local_medgemma_unseen':sum(x['local_medgemma_reads'] for x in unseen),
          'local_medgemma_accepted_unseen':sum(x['local_medgemma_accepted'] for x in unseen),
          'sealed_sha256':sealed,'workspaces':results})
    print('Clinical teaching and unseen-source verification completed.',flush=True)


if __name__=='__main__':
    main()
