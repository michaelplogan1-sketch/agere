"""Opt-in GPT fallback for a registered synthetic warehouse and a scoped SQL request."""
import hashlib
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from contextlib import closing

from .. import gateway, phi_route
from ..clinical import cost_telemetry
from ..economics import usage_cost
from . import ledger, models, store

MODEL = 'gpt-5.4-2026-03-05'
PLANNER = 'gpt-5.4-mini-2026-03-17'
ENDPOINT = 'https://api.openai.com/v1/chat/completions'


def subscription_planner(*, first_line=False):
    """Opt in only through an operator's already registered economical synthetic configuration."""
    location = os.environ.get('AGERE_GPT_WAREHOUSE_CONFIG')
    if not location:return False
    try:
        config = json.loads(Path(location).read_text())
    except (OSError, ValueError):
        return False
    return (config.get('synthetic') is True and config.get('read_only_planner')=='economical'
            and config.get('subscription_planner')=='haiku_first'
            and (not first_line or config.get('ask_policy')=='haiku_with_evidence'))


def eligible(cohort, sources):
    config_path = os.environ.get('AGERE_GPT_WAREHOUSE_CONFIG')
    if not config_path or cohort is not None or 'member_month' not in sources:
        return False
    if phi_route.phi_flagged() or os.environ.get('AGERE_HOSTED') == '1':
        return False
    try:
        config = json.loads(Path(config_path).read_text())
        approved = Path(config['build']) / 'stack' / 'semantic.sqlite3'
        return config.get('synthetic') is True and store.path().samefile(approved)
    except (OSError, KeyError, ValueError):
        return False


def registered_scope(cohort, personal=False):
    """Enable the economical planner only on an operator-registered synthetic source."""
    location = os.environ.get('AGERE_GPT_WAREHOUSE_CONFIG')
    if not location or phi_route.phi_flagged() or os.environ.get('AGERE_HOSTED') == '1':
        return False
    try:
        config = json.loads(Path(location).read_text())
        if config.get('synthetic') is not True or config.get('read_only_planner') != 'economical':
            return False
        database = store.path().resolve(strict=True)
        if database.samefile(Path(config['build']) / 'stack' / 'semantic.sqlite3'):
            return True
        if not personal or cohort is None or len(cohort) != 1:
            return False
        chart = config.get('synthetic_planner_charts', {}).get(str(database), {})
        if chart.get('patient') != cohort[0]:
            return False
        with database.open('rb') as stream:
            return hashlib.file_digest(stream, 'sha256').hexdigest() == chart.get('sha256')
    except (OSError, ValueError, KeyError, TypeError):
        return False


def complete(model, system, user, timeout=90):
    if model not in (MODEL, PLANNER) or phi_route.phi_flagged() or os.environ.get('AGERE_HOSTED') == '1':
        raise models.ProviderUnavailable('The configured synthetic GPT route is unavailable.')
    from . import provider_availability
    blocked = provider_availability.blocked('openai')
    if blocked:
        raise models.ProviderLimit('GPT access is on hold: '+blocked)
    secret = os.environ.get('OPENAI_API_KEY')
    owner = cost_telemetry.OWNER.get()
    if not secret or owner is None:
        raise models.ProviderUnavailable('The GPT route requires a credential and an attributed question.')
    if 'json' not in (system+' '+user).casefold():
        system += '\nReturn exactly one JSON object.'
    body = {'model':model, 'messages':[{'role':'system','content':system}, {'role':'user','content':user}],
            'response_format':{'type':'json_object'}, 'reasoning_effort':'low' if model == PLANNER else 'medium', 'store':False}
    wire = json.dumps(body, ensure_ascii=False).encode()
    key = hashlib.sha256(owner.question_id.encode() + b'\0' + wire).hexdigest()
    credential = hashlib.sha256(('openai:' + secret).encode()).hexdigest()
    started = time.monotonic()
    path = cost_telemetry.QuestionLedgerPath(owner.ledger_path, owner.question_id, owner)
    with closing(gateway.BudgetLedger(path)) as journal:
        with gateway._BILLING_LOCK:
            if credential in gateway._BILLING_FAILURES:
                raise models.ProviderLimit('GPT credential is blocked after an authorization or billing rejection.')
        probe = gateway._throughput_admit(credential, 'openai', model, key)
        success = False
        try:
            cached = journal.reserve(key, 'openai', model)
            result = cached
            if cached is None:
                usage = None
                try:
                    request = urllib.request.Request(ENDPOINT, data=wire, headers={
                        'Content-Type':'application/json', 'Authorization':'Bearer ' + secret})
                    with urllib.request.urlopen(request, timeout=timeout) as response:
                        raw = json.load(response)
                    u = raw['usage']
                    cached_input = (u.get('prompt_tokens_details') or {}).get('cached_tokens', 0)
                    if not 0 <= cached_input <= u['prompt_tokens']:
                        raise ValueError('Invalid cached input count from GPT')
                    usage = {'input_tokens':u['prompt_tokens']-cached_input, 'cache_read_input_tokens':cached_input,
                             'output_tokens':u['completion_tokens']}
                    if raw.get('model') != model or len(raw['choices']) != 1:
                        raise ValueError('Unexpected GPT model revision or response count')
                    text = raw['choices'][0]['message']['content']
                    if not isinstance(text,str) or not text.strip():
                        raise ValueError('GPT returned no text')
                    result = {'text':text,'usage':usage}
                except Exception as exc:
                    journal.finish(key,response={'usage':usage} if usage is not None else None,error=type(exc).__name__,seconds=time.monotonic()-started)
                    if isinstance(exc,urllib.error.HTTPError):
                        try: error=json.loads(exc.read()).get('error',{})
                        except (TypeError,ValueError): error={}
                        code=error.get('code') if isinstance(error,dict) else None
                        kind=error.get('type') if isinstance(error,dict) else None
                        if exc.code in (401,402,403) or code in ('insufficient_quota','credit_balance_exhausted') or kind=='insufficient_quota':
                            provider_availability.hold('openai','provider rejected the credential or its credit balance')
                            with gateway._BILLING_LOCK: gateway._BILLING_FAILURES[credential]=key
                            raise models.ProviderLimit('GPT authorization or billing limit reached') from None
                        if exc.code==429:
                            gateway._throughput_rejected(credential,key,exc.headers,probe)
                            raise models.ProviderLimit('GPT rate limit reached') from None
                    raise
                journal.finish(key,response=result,seconds=time.monotonic()-started)
            success = True
        finally:
            gateway._throughput_release(credential,probe,success)
    usage = result['usage']
    return result['text'], {'model':model, 'tokens':0 if cached else ledger.tokens(usage),
            'usd':0.0 if cached else usage_cost(model,usage)['estimated_usd'], 'seconds':round(time.monotonic()-started,3),
            'cache_hit':cached is not None, 'route':'openai_chat_completions'}

