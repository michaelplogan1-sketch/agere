"""Replay sealed clinical and post-discharge evidence through the installed Ask API."""
from contextlib import ExitStack, closing
from hashlib import file_digest
import json
from pathlib import Path
import re
import shutil
import sqlite3
from uuid import uuid4


def digest(path):
    with path.open('rb') as source:
        return file_digest(source,'sha256').hexdigest()


def load(path):
    return json.loads(path.read_text())


def write(path,value):
    path.write_text(json.dumps(value,indent=2,ensure_ascii=False)+'\n')


def db(path):
    return closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True))


def clone_source(qualified,target,spec):
    from clinical_core.agere.onboarding import workspace_stack

    def ignore(directory,names):
        if Path(directory)==qualified:
            return [name for name in names if name=='pipeline' or name=='answers.sqlite3'
                    or name.endswith(('-wal','-shm'))]
        return []
    shutil.copytree(qualified,target,ignore=ignore)
    assert workspace_stack.prepare(target)['supported']
    pipe=target/'pipeline'
    assert digest(pipe/'semantic.sqlite3')==spec['source_sha256']
    with db(qualified/'pipeline/bottles.sqlite3') as before, closing(sqlite3.connect(pipe/'bottles.sqlite3')) as after:
        before.backup(after)
        ident,provenance,status=after.execute('SELECT id,provenance_json,status FROM bottle').fetchone()
        source=json.loads(provenance)
        assert status=='validated_native' and source['native_workflow']==spec['workflow']
        assert Path(source['native_workflow_source']).resolve()==(qualified/'pipeline/semantic.sqlite3').resolve()
        source['native_workflow_source']=str(pipe/'semantic.sqlite3')
        with after:
            after.execute('UPDATE bottle SET uses=0,provenance_json=? WHERE id=?',(json.dumps(source),ident))
            after.execute('DELETE FROM bottle_event')
    return pipe


def zero_usage(result,pipe):
    cost=result['cost_receipt']
    assert cost['accounting_complete'] and cost['paid_calls']==cost['usd']==0 and not cost['calls_by_model']
    with db(pipe/'answers.sqlite3') as con:
        payload,=con.execute('SELECT payload FROM answer_costs WHERE question_id=?',(cost['question_id'],)).fetchone()
    metered=json.loads(payload)
    assert metered['api_calls']==0 and not any(metered['tokens'].values())


def main_check(case,result,pipe,kind):
    assert result['status']=='answered' and result['final_tier']=='bottles',(case['question'],result.get('headline'))
    zero_usage(result,pipe)
    receipt=result['evidence_contract']
    assert receipt['completion_status']=='verified' and not receipt['open_requirements']
    citations=result['record_citations']['sources']
    if kind=='clinical':
        wanted=[(case['record'],case['source_id'],'text',case['quote'])]
        actual=[(r['record_id'],r['source_id'],r['field'],r['excerpt']) for r in citations]
        assert actual==wanted,(wanted,actual)
        cutoff=case['cutoff']
    else:
        assert result['result']['answer']['table']==[case['expected']],result['result']['answer']['table']
        actual={}
        for item in citations:
            parts=actual.setdefault(item['record_id'],[item['field']])
            assert parts[0]==item['field']
            parts.append(item['excerpt'])
        assert actual==case['citations'],actual
        cutoff=case['expected']['As of']
    assert receipt['request']['availability_cutoffs']==[cutoff]
    assert set(result['result']['answer']['sources'])=={r['record_id'] for r in citations}
    planner=load(pipe/'answer-workspaces'/result['action_context']['id']/'answer.json')['planner_receipt']
    assert any(step.get('component')=='bottling' and step.get('outcome')=='matched' for step in planner['steps'])
    local=result.get('local_evidence_readers',[]) if kind=='post_discharge' else planner['steps']
    return {'role':case['role'],'route':'bottles','exact_records':sorted({r['record_id'] for r in citations}),
            'paid_calls':0,'qwen_accepted':sum(step.get('component')=='qwen' and step.get('accepted') is True
                                                   for step in local),'medgemma2_accepted':sum(step.get('component')=='medgemma2' and step.get('accepted') is True
                                                    for step in local)}


def guards(ask,origin,endpoint,case,pipe):
    from clinical_core.agere.clinical.patient_ids import NAMED_FORMAT

    q=case['question']
    person=NAMED_FORMAT.search(q).group()
    cutoff=case['cutoff']
    early=cutoff[:7]+'-01'
    results=[]
    for label,question in (('wrong_patient',q.replace(person,'AGP-000000000000')),
                           ('late_evidence',q.replace(cutoff,early))):
        out=ask(origin,endpoint,{'question':question,'conversation_id':'clinical-scope-'+uuid4().hex})
        assert out['status']=='partial' and not out.get('record_citations')
        assert not out['result']['answer']['sources']
        zero_usage(out,pipe)
        results.append({'topic':case['topic'],'control':label,'passed':True,'paid_calls':0})
    return results


def run(origin, workspace_root, output, manifest, ask, *, keep_demos=False):
    fixture=Path(manifest['clinical_release_fixture'])
    assert digest(fixture)==manifest['clinical_release_fixture_sha256']
    specs=load(fixture)
    output.mkdir(parents=True,exist_ok=False)
    outcomes={}
    promoted=False
    with ExitStack() as stack:
        for index,spec in enumerate(specs,1):
            kind=spec['kind']
            slug=spec['demo'] if keep_demos and spec.get('demo') else f'clinical-gate-{uuid4().hex[:8]}'
            target=output/'workspaces'/slug
            pipe=clone_source(Path(spec['qualified']),target,spec)
            alias=workspace_root/slug
            alias.symlink_to(target,target_is_directory=True)
            def cleanup(link=alias,dest=target,keep=bool(keep_demos and spec.get('demo'))):
                if not (promoted and keep) and link.is_symlink() and link.resolve()==dest:
                    link.unlink()
            stack.callback(cleanup)
            endpoint=f'/api/workspaces/{slug}'
            assert ask(origin,endpoint,None)['status']=='ready'
            answers=[]
            protected=[]
            for n,case in enumerate(spec['cases'],1):
                result=ask(origin,endpoint+'/ask',{'question':case['question'],'conversation_id':'clinical-release-'+uuid4().hex})
                scored=main_check(case,result,pipe,kind)
                answers.append(scored)
                if kind!='clinical' or n%4==1:
                    write(output/f'{index:02d}-{n:02d}.json',result)
                if kind=='clinical' and case['role']=='physician':
                    protected.extend(guards(ask,origin,endpoint+'/ask',case,pipe))
                if n%16==0 or n==len(spec['cases']):
                    print('clinical gate',kind,slug,n,'passed',flush=True)
            with db(pipe/'bottles.sqlite3') as con:
                assert con.execute('SELECT status,uses FROM bottle').fetchone()==('validated_native',len(answers))
            assert digest(pipe/'semantic.sqlite3')==spec['source_sha256']
            outcomes[slug]={'kind':kind,'checks':answers,'scope_controls':protected,
                            'demo':bool(keep_demos and spec.get('demo'))}
        totals={kind:sum(len(value['checks']) for value in outcomes.values() if value['kind']==kind)
                for kind in ('clinical','hospitalization','post_discharge')}
        controls=sum(len(x['scope_controls']) for x in outcomes.values())
        assert totals=={'clinical':128,'hospitalization':16,'post_discharge':24} and controls==64
        report={'revision':manifest['revision'],'verified':totals,'scope_controls':controls,'hosted_calls':0,
                'hosted_tokens':0,'fixture_sha256':digest(fixture),'workspaces':outcomes}
        write(output/'clinical-release-check.json',report)
        promoted=True
    return report
