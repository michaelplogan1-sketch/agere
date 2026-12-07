"""Stdio tools for a single Ask request. The app owns the live database connection and evidence."""
import json
import os
from pathlib import Path
import secrets
import sys
import time

STRING = {'type':'string'}
STRINGS = {'type':'array','items':STRING}
IDS = {'type':'array','items':{'type':'integer','minimum':1}}
FINDING = {'type':'object','properties':{'parts':IDS,'text':STRING,'sources':STRINGS,'tables':IDS,
           'quotes':{'type':'array','items':{'type':'object','properties':{'record_id':STRING,'quote':STRING},
           'required':['record_id','quote']}},'display':IDS,
           'cells':{'type':'array','items':{'type':'object','properties':{'table':{'type':'integer','minimum':1},
           'keys':{'type':'object'},'values':{'type':'object'}},'required':['table','keys','values']}}},'required':['parts','text','sources','tables']}


def tool(name, description, properties, required):
    return {'name':name,'description':description,'inputSchema':{'type':'object','properties':properties,
            'required':required,'additionalProperties':False},'annotations':{'readOnlyHint':True,
            'destructiveHint':False,'openWorldHint':False}}


TOOLS = [
    tool('describe','Get exact columns for named relations in this registered source.',{'tables':STRINGS},['tables']),
    tool('query','Execute independent SQLite SELECTs. Call with several queries at once. Earlier completed tables are ask_result_N.',
         {'queries':{'type':'array','items':STRING,'minItems':1,'maxItems':8}},['queries']),
    tool('read','Open original notes by returned record IDs. The application can use its note reader.',{'ids':STRINGS},['ids']),
    tool('deliver','Check the proposed findings against actual source reads before sending. If accepted, finish. If returned for repair, use the records tools for the outstanding findings.',
         {'findings':{'type':'array','items':FINDING},'replace':{**IDS,'description':'Optional prior finding numbers to replace in order. Other findings stay in the pending proposal.'},'open':{'type':'array','items':{'type':'object',
          'properties':{'part':{'type':'integer','minimum':1},'requested_output':STRING,'next_read':STRING},
          'required':['part','requested_output','next_read'],'additionalProperties':False},
          'description':'Only requested outputs still requiring an executable read. Put a supported limit in findings.'}},['findings','open']),
    tool('clarify','Pause only for a consequential user choice. Give the question and what the alternatives change.',
         {'question':STRING,'choices':STRINGS},['question','choices'])
]


def atomic(path, value):
    tmp=path.with_suffix('.tmp')
    with tmp.open('x',encoding='utf-8') as stream:
        json.dump(value,stream,ensure_ascii=False,default=str)
    os.replace(tmp,path)


def call(directory, name, args):
    # The parent supplies a fresh mode-0700 directory. Never accept a path or a
    # command from a tool argument. Atomic renames expose only complete messages.
    key=secrets.token_hex(16)
    atomic(directory/(key+'.request'),{'name':name,'arguments':args})
    reply=directory/(key+'.reply')
    end=time.monotonic()+180
    while time.monotonic()<end:
        if reply.is_file():
            return json.loads(reply.read_text())
        if not directory.is_dir():
            break
        time.sleep(.04)
    raise TimeoutError('The investigation no longer owns an active request.')


def serve(directory):
    names={t['name'] for t in TOOLS}
    for line in sys.stdin:
        ident=None
        try:
            msg=json.loads(line)
            ident=msg.get('id')
            if ident is None: continue
            params=msg.get('params',{})
            method=msg.get('method')
            if method=='initialize':
                result={'protocolVersion':params.get('protocolVersion','2024-11-05'),'capabilities':{'tools':{}},
                        'serverInfo':{'name':'Agere scoped records','version':'1'}}
            elif method=='tools/list': result={'tools':TOOLS}
            elif method=='tools/call' and params.get('name') in names:
                value=call(directory,params['name'],params.get('arguments',{}))
                result={'content':[{'type':'text','text':json.dumps(value,ensure_ascii=False,default=str,separators=(',',':'))}]}
            elif method=='ping': result={}
            else: raise ValueError('Unknown records tool.')
            response={'jsonrpc':'2.0','id':ident,'result':result}
        except (ValueError,KeyError,OSError,TypeError) as exc:
            response={'jsonrpc':'2.0','id':ident,'error':{'code':-32602,'message':str(exc)[:220]}}
        print(json.dumps(response),flush=True)


if __name__=='__main__':
    serve(Path(sys.argv[1]).resolve(strict=True))
