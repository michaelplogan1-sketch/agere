"""A source-bound read-only tool for a single synthetic chart investigation."""
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

from . import chart_series, patient_source


TOOL = {'name':'read','description':'Read the selected patient chart using one or more SQLite SELECTs. Results have an ID, complete row count and a bounded preview. The app retains full rows for display.',
        'inputSchema':{'type':'object','required':['queries'],'properties':{'queries':{'type':'array','minItems':1,'maxItems':6,
        'items':{'type':'object','required':['title','sql'],'properties':{'title':{'type':'string'},'sql':{'type':'string'}}}}}},
        'annotations':{'readOnlyHint':True,'destructiveHint':False,'openWorldHint':False}}


def configuration(request_file):
    spec=json.loads(request_file.read_text())
    path=Path(spec['chart']).resolve(strict=True)
    settings=json.loads(Path(spec['config']).read_text())
    registry=settings.get('synthetic_planner_charts',{}).get(str(path),{})
    if settings.get('synthetic') is not True or registry.get('patient')!=spec['subject']:
        raise ValueError('Unregistered patient chart')
    with path.open('rb') as file:
        digest=hashlib.file_digest(file,'sha256').hexdigest()
    if registry.get('sha256')!=digest:
        raise ValueError('Chart snapshot changed')
    return path,spec['subject']


def serve(request_file):
    path,patient=configuration(request_file)
    history=request_file.with_name('reads.jsonl')
    cache={}
    if history.exists():
        for line in history.read_text().splitlines():
            row=json.loads(line)
            cache[row['sql']]=row
    with sqlite3.connect(path.as_uri()+'?mode=ro',uri=True) as db:
        db.execute('PRAGMA query_only=ON')
        if db.execute('SELECT patient_id FROM patient LIMIT 2').fetchall()!=[(patient,)]:
            raise ValueError('This chart is not physically isolated to the selected patient')
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        for fn in ('json_each','json_tree'):
            db.execute("SELECT key FROM "+fn+"('[]')").fetchall()
        tables.update(('json_tree','json_each'))
        def read_batch(args):
            queries=args.get('queries')
            if not isinstance(queries,list) or not 1<=len(queries)<=6:
                raise ValueError('Use one to six titled reads')
            results=[]
            budget=18000
            for query in queries:
                try:
                    sql=query['sql'].strip().rstrip(';')
                    if sql not in cache:
                        if len(cache)>=32:
                            raise ValueError('The bounded chart session is full. Use completed reads.')
                        cols,rows=chart_series.execute(db,sql,source_tables=tables)
                        item={'id':len(cache)+1,'title':str(query['title'])[:150],'sql':sql,'columns':cols,'rows':rows}
                        with history.open('a') as handle:
                            handle.write(json.dumps(item,separators=(',',':'))+'\n')
                        cache[sql]=item
                    item=cache[sql]
                    view,left=patient_source.preview(item['columns'],item['rows'],min(budget,10000))
                    budget-=min(budget,10000)-left
                    results.append({'read':item['id'],**view})
                except (AttributeError,KeyError,ValueError,sqlite3.Error,TypeError) as exc:
                    results.append({'error':str(exc)[:220]})
            return {'content':[{'type':'text','text':json.dumps(results,ensure_ascii=False,separators=(',',':'))}]}
        for line in sys.stdin:
            ident=None
            try:
                message=json.loads(line);ident=message.get('id')
                if ident is None:continue
                method=message.get('method');params=message.get('params',{})
                if method=='initialize':
                    out={'protocolVersion':params.get('protocolVersion','2024-11-05'),'capabilities':{'tools':{}},'serverInfo':{'name':'Agere patient chart','version':'1'}}
                elif method=='tools/list':out={'tools':[TOOL]}
                elif method=='tools/call' and params.get('name')=='read':out=read_batch(params.get('arguments',{}))
                elif method=='ping':out={}
                else:raise ValueError('Unsupported request')
                reply={'jsonrpc':'2.0','id':ident,'result':out}
            except (ValueError,TypeError,KeyError,sqlite3.Error) as exc:
                reply={'jsonrpc':'2.0','id':ident,'error':{'code':-32602,'message':str(exc)[:240]}}
            print(json.dumps(reply),flush=True)


if __name__=='__main__':
    serve(Path(sys.argv[1]).resolve(strict=True))
