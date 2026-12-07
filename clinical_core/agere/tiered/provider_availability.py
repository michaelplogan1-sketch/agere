"""Share actual provider-access failures between workers on one registered synthetic pilot."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time

def state_path():
    location=os.environ.get('AGERE_GPT_WAREHOUSE_CONFIG')
    if not location:return None
    config=Path(location)
    try: registered=json.loads(config.read_text()).get('synthetic') is True
    except (OSError,ValueError): return None
    return config.parent/'pilot-runtime'/'provider-availability.sqlite3' if registered else None

def identity(provider):
    if provider=='openai':
        key=os.environ.get('OPENAI_API_KEY')
        return hashlib.sha256(('openai:'+key).encode()).hexdigest() if key else None
    return 'claude-subscription' if os.environ.get('AGERE_CLAUDE_TRANSPORT','subscription')=='subscription' else None

def blocked(provider):
    path,owner=state_path(),identity(provider)
    if not path or not owner or not path.is_file():return None
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=5)) as db:
        row=db.execute('select reason,available_after from provider_hold where owner=?',(owner,)).fetchone()
    if row and (row[1] is None or row[1]>time.time()):
        return row[0]
    return None

def hold(provider,reason,resume=None):
    path,owner=state_path(),identity(provider)
    if not path or not owner:return
    path.parent.mkdir(parents=True,exist_ok=True)
    with closing(sqlite3.connect(path,timeout=10)) as db,db:
        db.execute('create table if not exists provider_hold(owner text primary key,reason text not null,available_after real,recorded_at real not null)')
        db.execute('insert or replace into provider_hold values(?,?,?,?)',(owner,reason,resume,time.time()))
