"""Execute Workspace Ask with a provider-free process and independent source grading."""
from collections import Counter
from contextlib import closing
from decimal import Decimal, ROUND_HALF_UP
from hashlib import file_digest
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
from time import monotonic
from uuid import uuid4

from bench.hospitalization_lifecycle_sources import SITES, make
from clinical_core.agere.ingest.adapt_clinical import FHIR_DISPOSITION
from clinical_core.agere.onboarding.workspace import Workspace
from clinical_core.agere.onboarding import workspace_stack
from clinical_core.agere.tiered import bottles, hospitalization_lifecycle as lifecycle, store
from clinical_core.agere import workspace_api

ROOT=Path(__file__).resolve().parent
OUTPUT=Path(sys.argv[1]).resolve()
OUTPUT.mkdir(parents=True,exist_ok=False)
TOKENS=('input_tokens','output_tokens','cache_read_tokens','cache_write_tokens')


def write(path,value):
    path.write_text(json.dumps(value,indent=2)+'\n')


def read_db(path):
    return closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True))


def digest(path):
    with path.open('rb') as stream:
        return file_digest(stream,'sha256').hexdigest()


def assert_isolated():
    assert os.environ['AGERE_CLAUDE_TRANSPORT']=='off'
    assert not any(os.environ.get(key) for key in ('ANTHROPIC_API_KEY','TYPESAFE_API_KEY','PERPLEXITY_API_KEY','OPENAI_API_KEY'))
    try:
        socket.create_connection(('192.0.2.1',443),timeout=.4)
        raise AssertionError('Network was unexpectedly available')
    except PermissionError:
        pass
    assert os.environ.get('AGERE_MEDGEMMA_CLINICAL_READING')=='on'


def import_sources(site):
    label=site[0]
    raw=OUTPUT/'raw'/label
    spec=make(raw,site)
    ws=Workspace.create('lifecycle-'+label,str(raw),as_of=spec['cutoff'],raw='none',root=OUTPUT/'workspaces')
    assert ws.run()['status']=='ready' and workspace_stack.prepare(ws)['supported']
    database=ws.dir/'pipeline/semantic.sqlite3'
    with read_db(database) as con:
        who,=con.execute('SELECT DISTINCT patient_id FROM enrollment_span WHERE member_id=?',(spec['member'],)).fetchone()
        received=[]
        for table in ('record','retired_source_record'):
            for rid,stream,avail,payload in con.execute(f'SELECT record_id,stream,available_date,payload FROM {table} WHERE patient_id=?',(who,)):
                received.append((rid,stream,avail,json.loads(payload)))
        assert all(x[3]['synthetic'] is True for x in received)
    return ws,spec,who,received


def score_key(spec,who,received,role,cutoff,question):
    rows=[r for r in received if r[2]<=cutoff]
    episode=max((r for r in rows if r[1]=='encounters' and r[3].get('source_fhir_reference')==spec['encounter']),key=lambda r:r[2])
    before=cutoff.endswith('-12')
    discharge=spec['first_discharge'] if before else spec['final_discharge']
    destination='home' if before else FHIR_DISPOSITION.get(spec['final_destination'],spec['final_destination'])
    assert episode[3]['end_time'].startswith(discharge) and episode[3]['disposition']==destination
    expected={'Patient':who,'Encounter':spec['encounter'],'As of':cutoff,'Admission':spec['admission'],
              'Discharge':discharge,'Disposition':destination,'Status':'completed'}
    refs={episode[0]:['end_time',episode[3]['end_time']]}
    summary=[]
    if role=='clinical':
        note=[r for r in rows if r[1]=='notes' and r[3].get('source_document_id')==spec['note']]
        assert bool(note)==not_before(cutoff)
        expected['Follow-up evidence']=spec['note_lines'] if note else []
        if note:
            row,=note
            assert all(line in row[3]['text'] for line in spec['note_lines'])
            refs[row[0]]=['text',*spec['note_lines']]
    elif role=='admin':
        expected.update({'Reporting month':spec['month'],'Completed inpatient discharge contribution':1})
    else:
        wanted=[(key,status,amount) for day,key,status,amount,*_ in spec['events'] if day<=int(cutoff[-2:])]
        for key,status,amount in wanted:
            row,=[r for r in rows if r[1]=='payer_medical_claims' and r[3]['payer_claim_id']==key and r[3]['claim_status']==status]
            assert row[3]['paid_amount']==amount and row[3]['claim_type']=='institutional'
            refs[row[0]]=['paid_amount',amount]
            summary.append(row[0])
        net=sum(amount*100 for _,_,amount in wanted)
        expected.update({'Adjudication events':len(wanted),'Signed payer-paid cents':net,'Last received status':wanted[-1][1]})
        if role=='actuarial':
            cover,=[r for r in rows if r[1]=='enrollment_spans' and r[3]['payer_id']==spec['source_payer']]
            refs[cover[0]]=['coverage_start',cover[3]['coverage_start']]
            covered=spec['covered_days']
            pmpm=int((Decimal(net)*30/covered).quantize(Decimal('1'),rounding=ROUND_HALF_UP))
            expected.update({'Exposure month':spec['month'],'Covered days':covered,'Calendar days':30,
                             'Paid cents per covered member-month':pmpm})
    return {'question':question.format(patient=who),'role':role,'expected':expected,'citations':refs,'events':summary}


def not_before(cutoff):
    return int(cutoff[-2:])>=13


def qualify_workspace(ws, cases, expect_bottle):
    pipe=ws.dir/'pipeline'
    run=[]
    for n,case in enumerate(cases,1):
        when=monotonic()
        q=case['question']
        bound=lifecycle.bind(q)
        assert bound,('admission',q)
        status,result=workspace_api.handle('POST',f'/api/workspaces/{ws.slug}/ask',
                {'question':q,'conversation_id':'local-lifecycle-'+uuid4().hex},root=OUTPUT/'workspaces')
        target=OUTPUT/f'{ws.slug}-{"bottle" if expect_bottle else "native"}-{n:02d}.json'
        write(target,result)
        assert status==200 and result['status']=='answered',(target,result.get('headline'),result.get('missing'))
        route='bottles' if expect_bottle else lifecycle.OPERATION
        assert result['final_tier']==route,(target,result.get('final_tier'))
        assert result['result']['answer']['table']==[case['expected']],(target,case['expected'])
        contract=result['evidence_contract']
        assert contract['completion_status']=='verified' and not contract['open_requirements'],target
        assert contract['request']['availability_cutoffs']==[case['expected']['As of']],target
        actual={}
        for citation in result['record_citations']['sources']:
            got=actual.setdefault(citation['record_id'],[citation['field']])
            assert citation['field']==got[0]
            got.append(citation['excerpt'])
        assert actual==case['citations'],(target,actual,case['citations'])
        cost=result['cost_receipt']
        assert cost['accounting_complete'] and cost['paid_calls']==cost['usd']==0 and not cost['calls_by_model'],target
        with read_db(pipe/'answers.sqlite3') as con:
            payload,=con.execute('SELECT payload FROM answer_costs WHERE question_id=?',(cost['question_id'],)).fetchone()
        meter=json.loads(payload)
        assert meter['api_calls']==0 and all(meter['tokens'][key]==0 for key in TOKENS), target
        saved=json.loads((pipe/'answer-workspaces'/result['action_context']['id']/'answer.json').read_text())
        steps=(saved.get('planner_receipt') or saved['result']['planner_receipt'])['steps']
        med=[step for step in steps if step.get('component')=='medgemma2']
        run.append({'role':case['role'],'route':route,'seconds':round(monotonic()-when,3),
                    'citations':sorted(actual),'medgemma2_calls':len(med),'medgemma2_accepted':sum(m['accepted'] for m in med),
                    'amount_usd':0,'hosted_tokens':0,'paid_calls':0,'answer':str(target)})
        print(ws.slug,n,case['role'],route,'passed',flush=True)
    return run


def register(ws,case,teaching_receipt):
    pipe=ws.dir/'pipeline'
    bindings=lifecycle.bind(case['question'])
    bindings['patient']=case['expected']['Patient']
    plan={'sql':lifecycle.SQL,'question_template':lifecycle.TEMPLATE,'grain':lifecycle.GRAIN,
          'rebind':list(bindings),'params':{k:{'type':'text','value':v} for k,v in bindings.items()}}
    with store.bind_stack(pipe),closing((book:=bottles.Bottles(pipe/'bottles.sqlite3')).db):
        identity,error=book.add(lifecycle.TEMPLATE.format_map(bindings),plan,
             {'ok':True,'independent_teaching_sha256':digest(teaching_receipt),'checks':['material findings','exact records','zero hosted']},
             {'native_workflow':lifecycle.WORKFLOW,'native_workflow_source':str(pipe/'semantic.sqlite3')},
             status='validated_native')
    assert identity and error is None,error
    return identity


def main():
    assert_isolated()
    datasets={}
    for site in SITES:
        ws,spec,who,received=import_sources(site)
        cases=[score_key(spec,who,received,field,f"{spec['month']}-{day:02d}",q) for field,day,q in spec['prompts']]
        assert all(lifecycle.bind(case['question']) for case in cases),[x['question'] for x in cases if not lifecycle.bind(x['question'])]
        datasets[site[0]]=(ws,cases,digest(ws.dir/'pipeline/semantic.sqlite3'))
    freeze=OUTPUT/'sealed.json'
    write(freeze,{label:{'source_sha256':sha,'cases':cases} for label,(_,cases,sha) in datasets.items()})
    sealed=digest(freeze)
    ws,cases,_=datasets['teaching']
    checked=qualify_workspace(ws,cases,False)
    proof=OUTPUT/'teaching-receipt.json'
    write(proof,{'workflow':lifecycle.WORKFLOW,'validated':len(checked),'cases':checked,'sealed_sha256':sealed})
    results={}
    for label,(ws,cases,_) in datasets.items():
        identity=register(ws,cases[0],proof)
        if label!='teaching':
            results[label]={'bottle_id':identity,'cases':qualify_workspace(ws,cases,True)}
    assert digest(freeze)==sealed and all(digest(ws.dir/'pipeline/semantic.sqlite3')==sha for ws,_,sha in datasets.values())
    all_cases=[case for bucket in results.values() for case in bucket['cases']]
    assert len(checked)==8 and len(all_cases)==16
    summary={'revision':subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip(),
             'sealed_sha256':sealed,'teaching_cases':len(checked),'source_families':list(results),
             'correct':len(all_cases),'exact_citations':len(all_cases),'bottle_hits':len(all_cases),
             'hosted_calls':0,'hosted_tokens':0,'api_equivalent_usd':0,'external_network_denied':True,
             'by_role':dict(Counter(row['role'] for row in all_cases)),
             'local_medgemma_calls':sum(r['medgemma2_calls'] for r in all_cases),
             'local_medgemma_accepted':sum(r['medgemma2_accepted'] for r in all_cases),
             'results':results,'teaching_receipt':str(proof)}
    write(OUTPUT/'verification.json',summary)
    print('Verified 16 unseen cases with exact citations and zero hosted use.',flush=True)


if __name__=='__main__':
    main()
