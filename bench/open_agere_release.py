"""Required Open Agere Ask checks on the pinned synthetic acceptance sources."""
import argparse
import hashlib
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4


REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE = REPO_ROOT / 'tests/fixtures/open_agere_evidence.json'
HTTP = build_opener(ProxyHandler({}))


def load(path):
    return json.loads(path.read_text())


def digest(path):
    with path.open('rb') as handle:
        return hashlib.file_digest(handle,'sha256').hexdigest()


def ask(origin, endpoint, body, *, freeze_learning=False):
    data=json.dumps(body).encode() if body is not None else None
    headers = {'Origin':origin, 'Content-Type':'application/json', 'X-Agere-Response-View':'answer',
               'X-Agere-Progress-Key':uuid4().hex}
    if freeze_learning:
        headers.update({'X-Agere-Evaluation':'1', 'X-Agere-Frozen-Learning':'open-agere-release-check'})
    request=Request(origin+endpoint,data=data,headers=headers)
    try:
        with HTTP.open(request,timeout=90) as response:
            return json.load(response)
    except HTTPError as error:
        detail = error.read(1000).decode(errors='replace')
        raise ValueError(f'HTTP {error.code}: {detail}') from error


def check(case, result):
    if case['scope']=='warehouse':
        answer=result['answer']
        planner=result['planner_receipt']
        route=planner['final_tier']
        cost=result['cost_receipt']
        assert cost['accounting_complete'] and cost['usd']==cost['paid_calls']==0, cost
    else:
        answer={'status':result['status'],'headline':result['answer']}
        route=result['route']
        assert result['pricing_complete'] and result['known_usd']==result['model_calls']==0, result['usage']
    assert answer['status']=='answered' and route==case['route'], (answer['status'],route)
    if 'bottle_id' in case:
        recipe=planner['recipe']
        assert recipe['bottle_id']==case['bottle_id'] and recipe['sql']
        assert [list(row.values()) for row in answer['table']]==case['rows']
    elif 'counts' in case:
        verified = [table for table in answer['evidence_tables'] if table['title']=='Verified counts']
        assert len(verified)==1 and verified[0]['rows']==case['counts'], verified
        assert all(f'{value:,}' in answer['headline'] for row in case['counts'] for value in row)
    elif 'source_ids' in case:
        assert set(answer['sources'])==set(case['source_ids']), answer['sources']
        shown = {value for table in answer['evidence_tables'] for row in table['rows']
                 for value in row if isinstance(value,str)}
        assert set(case['source_ids'])<=shown, shown
        assert all(term in answer['headline'].casefold() for term in case['terms']), answer['headline']
    else:
        text=' '.join(answer['headline'].casefold().split())
        assert all(term in text for term in case['terms']), text
        coverage=result['evidence_contract']
        assert coverage['completion_status']=='verified' and not coverage['open_requirements'], coverage
        sources=result['record_citations']['sources']
        checked={item['record_id'] for item in sources}
        assert checked=={group[0] for group in case['citations']}, checked
        for group in case['citations']:
            if len(group)>1:
                assert any(item['record_id']==group[0] and item['source_id']==group[1] for item in sources)
        assert coverage['record_citations_resolved']==len(checked)
        if route=='dated_original_note':
            items=coverage['source_findings']['named_note_parts']['items']
            assert len(items)>=case.get('required_note_parts',2)
            assert all(item['status']=='resolved' and set(item['evidence_ids'])==checked for item in items)
    return {'route':route,'paid_calls':0,'status':'passed'}


def run(manifest, revision, output, *, freeze_learning=False, keep_clinical_demos=False):
    initial_digest=digest(manifest)
    release=load(manifest)
    assert release['revision']==revision, release['revision']
    activation_file=manifest.parent/release['activation']
    assert digest(activation_file)==release['activation_sha256']
    active=load(activation_file)
    assert active['commit']==revision
    config_path=Path(active['command'][active['command'].index('--config')+1])
    assert digest(config_path)==release['config_sha256']
    config=load(config_path)
    assert config['synthetic']
    assert not config['runtime']['environment'].get('AGERE_RESEARCH_ARCHIVE')
    source=Path(config['build'])/'stack/semantic.sqlite3'
    fixture_bytes = FIXTURE.read_bytes()
    fixture_digest = hashlib.sha256(fixture_bytes).hexdigest()
    fixture = json.loads(fixture_bytes)
    with closing(sqlite3.connect(source.resolve().as_uri()+'?mode=ro',uri=True)) as db:
        assert db.execute("SELECT value FROM meta WHERE key='source_digest'").fetchone()[0]==fixture['warehouse_source_digest']
    for chart,identity in fixture['chart_digests'].items():
        assert active['chart_ids'][chart]==identity, chart
        path,= [Path(path) for path,meta in config['synthetic_planner_charts'].items() if meta['sha256']==identity]
        assert digest(path)==identity, chart
    origin=f"http://127.0.0.1:{active['port']}"
    assert ask(origin,'/health',None)['synthetic']
    output.mkdir(parents=True,exist_ok=True)
    results={}
    failures=[]
    for case in fixture['cases']:
        body={'question':case['question']}
        chart=case['scope']
        if chart=='warehouse':
            endpoint='/api/stack/compose'
            body['conversation_id']='release-evidence-'+uuid4().hex
            # Normal launch checks use the browser's checkpoint. The separate
            # comparison mode freezes learning, which cannot write checkpoints.
            if not freeze_learning:
                body['checkpoint_id']=uuid4().hex
        else:
            endpoint=f'/api/my-chart/{chart}/ask'
            body['chart_source_sha256']=fixture['chart_digests'][chart]
        try:
            result=ask(origin,endpoint,body,freeze_learning=freeze_learning)
            (output/f"{case['id']}.json").write_text(json.dumps(result,indent=2,ensure_ascii=False)+'\n')
            if chart!='warehouse':
                assert result['source_sha256']==body['chart_source_sha256']
            results[case['id']]=check(case,result)
        except (OSError, AssertionError, KeyError, TypeError, ValueError) as exc:
            failures.append(case['id'])
            results[case['id']]={'status':'failed','error':str(exc)}
        print(case['id'],results[case['id']]['status'],flush=True)
    # The same release gate exercises browser-shaped Workspace Ask after
    # importing two independent synthetic source families.
    sys.path.insert(0,str(REPO_ROOT))
    try:
        from bench import follow_up_transfer
        workspace_root=Path(release['source']).resolve()/'artifacts/workspaces'
        workspace_root.mkdir(parents=True,exist_ok=True)
        transfer=follow_up_transfer.run(origin,workspace_root,output/'follow-up-transfer',config,ask,
                                        freeze_learning=freeze_learning,revision=revision)
        clinical=None
        if release.get('clinical_release_fixture'):
            from bench import clinical_release_check
            clinical=clinical_release_check.run(origin,workspace_root,output/'clinical-evidence',release,ask,
                                                keep_demos=keep_clinical_demos)
    finally:
        sys.path.pop(0)
    assert digest(manifest)==initial_digest
    assert digest(FIXTURE)==fixture_digest, 'The check fixture changed during the run'
    summary={'revision':revision,'launcher_manifest_sha256':initial_digest,'fixture_sha256':fixture_digest,
             'results':results,'failures':failures,'verified':len(results)-len(failures),'frozen_learning':freeze_learning,
             'transfer_verified':transfer['verified'],'transfer_failures':transfer['failures'],
             'transfer_receipt':str(output/'follow-up-transfer/transfer-check.json')}
    if clinical:
        summary['clinical_verified']=clinical['verified']
        summary['clinical_receipt']=str(output/'clinical-evidence/clinical-release-check.json')
    (output/'release-check.json').write_text(json.dumps(summary,indent=2,ensure_ascii=False)+'\n')
    return not (failures or transfer['failures'])


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest',type=Path)
    parser.add_argument('revision')
    parser.add_argument('output',type=Path)
    parser.add_argument('--freeze-learning',action='store_true')
    args=parser.parse_args()
    raise SystemExit(not run(args.manifest.resolve(),args.revision,args.output,freeze_learning=args.freeze_learning))
