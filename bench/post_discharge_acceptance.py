"""Seal independent EHR answers and qualify the reusable SQL bottle locally."""
from collections import Counter
from contextlib import closing
from hashlib import file_digest
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
from uuid import uuid4

from bench.post_discharge_sources import ROLES, SITES, make, prompt
from clinical_core.agere import workspace_api
from clinical_core.agere.onboarding import workspace_stack
from clinical_core.agere.onboarding.workspace import Workspace
from clinical_core.agere.tiered import bottles, post_discharge_evidence as engine, store


ROOT=Path(sys.argv[1]).resolve()


def write(path,value):
    path.write_text(json.dumps(value,indent=2,ensure_ascii=False)+'\n')


def digest(path):
    with path.open('rb') as source:
        return file_digest(source,'sha256').hexdigest()


def connect(path):
    return closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True))


def isolate():
    assert os.environ['AGERE_CLAUDE_TRANSPORT']=='off'
    try:
        socket.create_connection(('192.0.2.1',443),timeout=.4)
        raise RuntimeError('External network is reachable')
    except PermissionError:
        pass


def source_fixture(site):
    slug='post-discharge-'+site[0]
    raw=ROOT/'raw'/slug
    spec=make(raw,site)
    ws=Workspace.create(slug,str(raw),as_of=spec['snapshot'],raw='none',root=ROOT/'workspaces')
    assert ws.run()['status']=='ready' and workspace_stack.prepare(ws)['supported']
    path=ws.dir/'pipeline/semantic.sqlite3'
    with connect(path) as data:
        people=data.execute('SELECT patient_id FROM patient').fetchall()
        (person,),=people
        rows=[]
        for table in ('record','retired_source_record'):
            for rid,stream,event,available,payload in data.execute(
                f'SELECT record_id,stream,event_date,available_date,payload FROM {table} WHERE patient_id=?',(person,)):
                info=json.loads(payload)
                assert info.get('synthetic') is True
                rows.append({'id':rid,'stream':stream,'event':event,'available':available,'payload':info})
    cases=[]
    for day in (11,17,25):
        for role in ROLES:
            cutoff=f'{spec["month"]}-{day:02}'
            cases.append(expected(person,rows,spec,role,day,cutoff))
    return ws,cases,digest(path)


def expected(patient, rows, spec, role, day, cut):
    seen=[r for r in rows if r['available']<=cut]
    refs={}
    members=spec['names']
    target={'stay':'Encounter','held':'MedicationAdministration','given':'MedicationAdministration',
            'order':'MedicationRequest','observation':'Observation','referral':'ServiceRequest','booked':'Appointment',
            'visit':'Encounter','note':'DocumentReference'}
    def locate(key,field,value):
        reference=target[key]+'/'+members[key]
        scope=[]
        for row in seen:
            data=row['payload']
            identities=[data.get(k) for k in ('source_fhir_reference','source_observation_id','source_document_id')]
            if row['stream']=='medication_orders' and data.get('prescription_id'):
                identities.append('MedicationRequest/'+data['prescription_id'].split(':')[-1])
            if reference in identities and data.get(field)==value:
                scope.append(row)
        row,=scope
        refs[row['id']]=[field,value]
        return row
    month=spec['month']
    later=day>=25
    complete=later and spec['has_completion']
    original,changed=spec['original_value'],spec['current_value']
    unit='mL/min/1.73m2'
    locate('stay','end_time',month+'-05T14:30:00Z')
    locate('order','order_status','active')
    locate('held','administration_status','not-done')
    if complete:
        locate('given','administration_status','completed')
    former=locate('observation','value',original)
    if later:
        current=locate('observation','value',changed)
        assert current['payload']['replaces_result_record_id']==former['id']
    locate('referral','source_fhir_status','active')
    appt='booked' if not later else ('fulfilled' if complete else 'noshow')
    locate('booked','source_fhir_status',appt)
    if complete:
        locate('visit','source_fhir_status','finished')
    if later:
        note,=[row for row in seen if row['payload'].get('source_document_id')=='DocumentReference/'+members['note']]
        assert spec['note_text'] in note['payload']['text']
        refs[note['id']]=['text',spec['note_text']]
    answer={'Patient':patient,'As of':cut,'Discharge':month+'-05','Medication order status':'active',
            'Post-discharge administration statuses':['not-done',*(['completed'] if complete else [])],
            'Completed administration documented':True if complete else None,
            'Original lab':[original,unit],'Current lab':[changed if later else original,unit],
            'Correction received':later,'Appointment statuses':[appt],
            'Completed follow-up dates':[month+'-16'] if complete else [],'Note wording':[spec['note_text']] if later else []}
    question=prompt(spec,role,cut,patient)
    assert engine.bind(question),question
    return {'role':role,'cutoff':cut,'question':question,'expected':answer,'citations':refs}


def check(result,case,pipe, *, bottled):
    assert result['status']=='answered' and result['final_tier']==('bottles' if bottled else engine.OPERATION),result['headline']
    assert result['result']['answer']['table']==[case['expected']],result['result']['answer']['table']
    actual={row['record_id']:[row['field'],row['excerpt']] for row in result['record_citations']['sources']}
    assert actual==case['citations'],(actual,case['citations'])
    assert set(result['result']['answer']['sources'])==set(actual)
    assert result['evidence_contract']['completion_status']=='verified' and not result['evidence_contract']['open_requirements']
    assert result['evidence_contract']['request']['availability_cutoffs']==[case['cutoff']]
    cost=result['cost_receipt']
    assert cost['accounting_complete'] and cost['paid_calls']==cost['usd']==0 and not cost['calls_by_model']
    with connect(pipe/'answers.sqlite3') as con:
        payload,=con.execute('SELECT payload FROM answer_costs WHERE question_id=?',(cost['question_id'],)).fetchone()
    assert not any(json.loads(payload)['tokens'].values())
    planner=json.loads((pipe/'answer-workspaces'/result['action_context']['id']/'answer.json').read_text())['planner_receipt']
    if bottled:
        assert any(step.get('component')=='bottling' and step.get('outcome')=='matched' for step in planner['steps'])
    return {'role':case['role'],'cutoff':case['cutoff'],'exact_record_ids':sorted(actual),'route':result['final_tier'],
            'hosted_calls':0,'hosted_tokens':0,
            'qwen_accepted':sum(step.get('component')=='qwen' and step.get('accepted') is True for step in result.get('local_evidence_readers',[])),
            'medgemma2_accepted':sum(step.get('component')=='medgemma2' and step.get('accepted') is True for step in result.get('local_evidence_readers',[]))}


def run(ws,cases, *, bottled):
    result=[]
    for n,case in enumerate(cases,1):
        status,answer=workspace_api.handle('POST',f'/api/workspaces/{ws.slug}/ask',
            {'question':case['question'],'conversation_id':'post-discharge-'+uuid4().hex},root=ROOT/'workspaces')
        assert status==200
        write(ROOT/f'{ws.slug}-{n:02d}.json',answer)
        result.append(check(answer,case,ws.dir/'pipeline',bottled=bottled))
        print(ws.slug,n,case['role'],answer['final_tier'],flush=True)
    return result


def register(ws,case,receipt):
    pipe=ws.dir/'pipeline'
    bindings=engine.bind(case['question'])
    recipe={'sql':engine.SQL,'question_template':engine.TEMPLATE,'grain':engine.GRAIN,'rebind':list(bindings),
            'params':{name:{'type':'text','value':value} for name,value in bindings.items()}}
    with store.bind_stack(pipe),closing((book:=bottles.Bottles(pipe/'bottles.sqlite3')).db):
        ident,error=book.add(engine.TEMPLATE.format_map(bindings),recipe,
             {'ok':True,'teaching_sha256':digest(receipt)},
             {'native_workflow':engine.WORKFLOW,'native_workflow_source':str(pipe/'semantic.sqlite3')},status='validated_native')
    assert ident and error is None,error
    return ident


def main():
    isolate()
    ROOT.mkdir(parents=True,exist_ok=False)
    datasets=[source_fixture(site) for site in SITES]
    seal=ROOT/'sealed.json'
    write(seal,{w.slug:{'source_sha256':sha,'cases':cases} for w,cases,sha in datasets})
    frozen=digest(seal)
    school,keys,_=datasets[0]
    teaching=ROOT/'teaching.json'
    write(teaching,{'cases':run(school,keys,bottled=False),'frozen_sha256':frozen})
    result={}
    for ws,cases,sha in datasets[1:]:
        ident=register(ws,cases[0],teaching)
        scored=run(ws,cases,bottled=True)
        with connect(ws.dir/'pipeline/bottles.sqlite3') as con:
            assert con.execute('SELECT uses FROM bottle WHERE id=?',(ident,)).fetchone()==(12,)
        assert digest(ws.dir/'pipeline/semantic.sqlite3')==sha
        result[ws.slug]={'bottle_id':ident,'cases':scored}
    assert digest(seal)==frozen
    rows=[row for dataset in result.values() for row in dataset['cases']]
    assert len(rows)==24
    write(ROOT/'verification.json',{'revision':subprocess.check_output(['/usr/bin/git','rev-parse','HEAD'],text=True).strip(),
        'sealed_sha256':frozen,'teaching':12,'correct':24,'exact_citations':24,'bottle_hits':24,'hosted_calls':0,'hosted_tokens':0,
        'role_counts':dict(Counter(row['role'] for row in rows)),'medgemma2_accepted':sum(r['medgemma2_accepted'] for r in rows),
        'external_network_denied':True,'qwen_accepted':sum(r['qwen_accepted'] for r in rows),'workspaces':result})


if __name__=='__main__':
    main()
