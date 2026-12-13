"""Permanent launcher gate for native follow-up on independent synthetic imports."""
from contextlib import ExitStack, closing
import hashlib
import json
from pathlib import Path
import sqlite3
from time import monotonic
from uuid import uuid4

from bench.follow_up_transfer_sources import SITES, make


TOKEN_KEYS = ('input_tokens','output_tokens','cache_read_tokens','cache_write_tokens')


def save(path, value):
    path.write_text(json.dumps(value,indent=2,ensure_ascii=False)+'\n')


def read_db(path):
    return closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True))


def import_case(root, site):
    from clinical_core.agere.onboarding.workspace import Workspace
    from clinical_core.agere.onboarding import workspace_stack
    from clinical_core.agere.tiered import bottles, medication_follow_up, referral_follow_up, store

    slug=f'follow-up-check-{site[3]}-{uuid4().hex[:8]}'
    raw=root/'raw'/slug
    spec=make(raw,site)
    ws=Workspace.create(slug,str(raw),as_of=spec['as_of'],raw='none',root=root/'workspaces')
    summary=ws.run()
    assert summary['status']=='ready' and summary['verification'] and workspace_stack.prepare(ws)['supported']
    pipe=ws.dir/'pipeline'
    database=pipe/'semantic.sqlite3'
    with read_db(database) as db:
        people={}
        for number, mbi in spec['people'].items():
            person,=db.execute('SELECT DISTINCT patient_id FROM enrollment_span WHERE member_id=?',(mbi,)).fetchone()
            people[number]=person
        catalog=[]
        for table in ('record','retired_source_record'):
            for rid,person,stream,available,data in db.execute(
                    f'SELECT record_id,patient_id,stream,available_date,payload FROM {table}'):
                catalog.append({'id':rid,'patient':person,'stream':stream,'available':available,'payload':json.loads(data)})
        assert len(set(people.values()))==6 and all(row['payload'].get('synthetic') is True for row in catalog)
    med,ref = medication_follow_up,referral_follow_up
    med_params={'patient':people[1],'drug':spec['drug'],'cutoff':spec['as_of'],
                'start':spec['as_of'][:7]+'-07','end':spec['as_of'][:7]+'-15'}
    ref_params={'patient':people[5],'specialty':spec['referrals'][5]['specialty'],
                'cutoff':spec['as_of'],'reference':ref.NO_REFERENCE}
    with store.bind_stack(pipe):
        # Register the existing code-reviewed native plans before any Ask. Each
        # execution rechecks provenance, source path, SQL, grain and typed slots.
        book=bottles.Bottles(pipe/'bottles.sqlite3')
        with closing(book.db):
            for workflow,sql,template,grain,params in (
                    (med.WORKFLOW,med.SQL,med.TEMPLATE,med.GRAIN,med_params),
                    (ref.WORKFLOW,ref.CHART_SQL,ref.TEMPLATE,ref.GRAIN,ref_params)):
                recipe={'sql':sql,'question_template':template,'grain':grain,
                        'rebind':[name for name in params if '{'+name+'}' in template],
                        'params':{key:{'type':'text','value':value}
                                  for key,value in params.items()}}
                identity,error=book.add(template.format_map(params),recipe,{'ok':True,'basis':'native workflow contract'},
                    {'native_workflow':workflow,'native_workflow_source':str(database)},status='validated_native')
                assert identity and not error, error
    return ws, spec, people, catalog


def key_for(case, spec, people, catalog):
    """Reconcile the authored key against received rows without running product SQL."""
    fields={}
    medication=[]
    for member in case['members']:
        person=people[member]
        rows=[row for row in catalog if row['patient']==person and row['available']<=case['cutoff']]
        def cite(row, field, excerpt, source_id=None):
            fields[row['id']]=(field,excerpt,source_id)
        if case['kind'] in ('medication','note'):
            note,wording=spec['notes'][member]
            source,=[r for r in rows if r['payload'].get('source_document_id')==note]
            assert wording in source['payload']['text']
            cite(source,'text',wording,note)
            summary={'Patient':person,'Medication':spec['drug'],'As of':case['cutoff'],'Chart wording':wording}
            if case['kind']=='medication':
                count, transactions=case['expected'][member]
                participating=[r for r in rows if r['stream']=='payer_pharmacy_claims'
                               and r['payload']['drug_name']==spec['drug']
                               and case['start']<=r['payload']['fill_date']<=case['end']]
                assert {(r['payload']['rx_claim_id'],r['payload']['claim_status']) for r in participating}==set(transactions)
                paid={r['id'] for r in participating if r['payload']['claim_status']=='paid'}
                reversal={r['payload']['reverses_record_id'] for r in participating if r['payload']['claim_status']=='reversed'}
                assert reversal<=paid and len(paid-reversal)==count
                for row in participating:
                    cite(row,'claim_status',row['payload']['claim_status'],row['payload']['rx_claim_id'])
                for row in rows:
                    if row['stream']=='medication_orders':
                        payload=row['payload']
                        assert payload['medication_name'].casefold()==spec['drug']
                        cite(row,'order_status',payload['order_status'],payload['prescription_id'])
                summary['Paid fills after reversals']=count
            medication.append(summary)
        else:
            ref=spec['referrals'][member]
            order,=[r for r in rows if r['payload'].get('source_fhir_reference')==ref['order']]
            visit=[r for r in rows if r['payload'].get('source_fhir_reference')==ref['encounter']
                   and r['payload']['source_fhir_status']=='finished'
                   and order['id'] in r['payload']['based_on_record_ids']]
            assert bool(visit)==case['attended']
            evidence=visit if visit else [r for r in rows if r['payload'].get('source_fhir_reference')==ref['appointment']]
            assert len(evidence)==1
            for row in [order,*evidence]:
                cite(row,'source_fhir_status',row['payload']['source_fhir_status'],row['payload']['source_fhir_reference'])
            claims=[r for r in rows if r['stream']=='payer_medical_claims'
                    and case['start']<=r['payload']['service_from']<=case['end']]
            assert {r['payload']['payer_claim_id'] for r in claims}==set(case['claims'])
            for row in claims:
                cite(row,'claim_status',row['payload']['claim_status'],row['id'])
    return fields,medication


def check(result, case, key, pipe, expect_medgemma):
    fields, medications = key
    assert result['status']=='answered', (result.get('headline'),result.get('missing'))
    coverage=result['evidence_contract']
    assert coverage['completion_status']=='verified' and not coverage['open_requirements'], coverage
    assert coverage['request']['availability_cutoffs']==[case['cutoff']], coverage['request']
    answer=result['result']['answer']
    assert set(answer['sources'])==set(fields), answer['sources']
    citations=result['record_citations']['sources']
    seen={item['record_id']:(item['field'],item['excerpt'],item['source_id']) for item in citations}
    assert seen==fields,(seen,fields)
    assert all(f'[{item["number"]}]' in answer['headline'] for item in citations)
    if medications:
        assert answer['table']==medications,answer['table']
    else:
        lead=answer['headline']
        expected='documents a completed referral visit' if case['attended'] else 'No completed visit for this referral'
        assert expected in lead and f"{len(case['claims'])} received payer medical claim headers" in lead,lead
        claims,=[item['rows'] for item in answer['evidence_tables'] if item['title']=='Original received claim headers']
        assert len(claims)==len(case['claims']),claims
    receipt=result['cost_receipt']
    assert receipt['accounting_complete'] and receipt['paid_calls']==receipt['usd']==0,receipt
    assert not receipt['calls_by_model']
    with read_db(pipe/'answers.sqlite3') as db:
        row,=db.execute('SELECT payload FROM answer_costs WHERE question_id=?',(receipt['question_id'],)).fetchone()
    metered=json.loads(row)
    assert metered['api_calls']==0 and all(metered['tokens'][name]==0 for name in TOKEN_KEYS),metered
    context=result['action_context']['id']
    saved=json.loads((pipe/'answer-workspaces'/context/'answer.json').read_text())
    planner=saved.get('planner_receipt') or saved['result']['planner_receipt']
    steps=planner['steps']
    assert any(step.get('component')=='native_sql' and step['outcome']=='verified' for step in steps),steps
    bottle=any(step.get('component')=='bottling' and step.get('outcome')=='matched' for step in steps)
    assert bottle==(case['kind']!='note'),steps
    medgemma=[step for step in steps if step.get('component')=='medgemma2']
    if expect_medgemma and medications:
        assert len(medgemma)==len(medications) and all(step['accepted'] for step in medgemma),steps
        assert {step['record_id'] for step in medgemma}=={rid for rid,(field,_,_) in fields.items() if field=='text'}
    return {'exact_records':sorted(fields),'hosted_tokens':0,'paid_calls':0,'bottle':bottle,
            'route':result['final_tier'],'medgemma2_reads':len(medgemma)}


def run(origin, workspace_root, output, config, ask, *, freeze_learning=False, revision=None):
    output.mkdir(parents=True,exist_ok=False)
    assert config['synthetic']
    expect_medgemma=config['runtime']['environment'].get('AGERE_MEDGEMMA_CLINICAL_READING')=='on'
    plans=[]
    source_hashes={}
    with ExitStack() as aliases:
        for site in SITES:
            ws,spec,people,catalog=import_case(output,site)
            alias=workspace_root/ws.dir.name
            alias.symlink_to(ws.dir,target_is_directory=True)
            aliases.callback(alias.unlink)
            endpoint=f'/api/workspaces/{ws.dir.name}'
            assert ask(origin,endpoint,None)['status']=='ready'
            pipe=ws.dir/'pipeline'
            source_hashes[ws.dir.name]=hashlib.sha256((pipe/'semantic.sqlite3').read_bytes()).hexdigest()
            for case in spec['questions']:
                case={**case,'question':case['question'].format_map({f'p{k}':v for k,v in people.items()})}
                plans.append((endpoint,pipe,case,key_for(case,spec,people,catalog)))
        assert len(plans)==len({case['id'] for _,_,case,_ in plans})==20
        save(output/'sealed.json',[{'case':case,'exact_records':key[0],'rows':key[1]} for _,_,case,key in plans])
        results={}
        for endpoint,pipe,case,key in plans:
            start=monotonic()
            try:
                result=ask(origin,endpoint+'/ask',{'question':case['question'],
                    'conversation_id':'release-transfer-'+uuid4().hex},freeze_learning=freeze_learning)
                save(output/(case['id']+'.json'),result)
                scored=check(result,case,key,pipe,expect_medgemma)
                results[case['id']]={'status':'passed','seconds':round(monotonic()-start,4),**scored}
            except (AssertionError, OSError, KeyError, ValueError, TypeError, sqlite3.Error) as exc:
                results[case['id']]={'status':'failed','error':str(exc)}
            print('transfer',case['id'],results[case['id']]['status'],flush=True)
        for _,pipe,_,_ in plans:
            assert hashlib.sha256((pipe/'semantic.sqlite3').read_bytes()).hexdigest()==source_hashes[pipe.parent.name]
    passed=[row for row in results.values() if row['status']=='passed']
    summary={'revision':revision,'origin':origin,'inputs_sha256':hashlib.sha256((output/'sealed.json').read_bytes()).hexdigest(),
             'source_sha256':source_hashes,'verified':len(passed),'exact_citations':len(passed),
             'failures':sorted(key for key in results if results[key]['status']!='passed'),
             'bottle_hits':sum(row['bottle'] for row in passed),'medgemma2_reads':sum(row['medgemma2_reads'] for row in passed),
             'paid_calls_on_passed_cases':sum(row['paid_calls'] for row in passed),'cases':results}
    save(output/'transfer-check.json',summary)
    return summary
