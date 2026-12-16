"""Source-bound monthly appointment and vaccine activity from versioned event feeds."""
from contextlib import closing
import json
import os
import re
import sqlite3

from ...contracts import digest
from ..clinical import ask_context, evaluation
from . import bottles, ledger, primary_findings as findings, reconciliation, reviewed_transfer, store
from .structured_workflows import Workflow
from . import monthly_registry

SCHEDULE = 'schedule_outcomes'
VACCINE = 'vaccine_activity'
STREAM = {SCHEDULE: 'appointments', VACCINE: 'immunizations'}
KEPT = {'fulfilled', 'attended', 'arrived'}
KNOWN = {SCHEDULE: KEPT | {'no_show','cancelled','rescheduled','booked'},
         VACCINE: {'administered','completed','not-done','entered-in-error','historical','refused'}}
GIVEN = {'completed','administered'}
MONTH = re.compile(r'(?<![\w-])(?:19|20)\d\d-(?:0[1-9]|1[0-2])(?![\w-])')
COMMON = set(('for how many were and in show counts totals count by the include source records '
              'cite please report of what number give me').split())


def candidate(question):
    return bool(MONTH.search(question) and re.search(
        r'\b(?:appointments?|vaccines?|immunizations?)\b',question,re.I))


def local_antecedent(question):
    """The object of received is a dose in this very question."""
    return bool(re.fullmatch(
        r'(?:in \d{4}-\d{2},? )?how many vaccine (?:doses|shots) were (?:administered|given) '
        r'and how many distinct patients received them[?.]?', ' '.join(question.lower().split())))


def intent(question):
    """Accept both required quantities, one month, no extra filter or metric."""
    text = ' '.join(question.lower().split())
    domain = SCHEDULE if re.search(r'\bappointments?\b',text) else VACCINE
    if domain == VACCINE and not re.search(r'\b(?:vaccines?|immunizations?)\b',text):
        return None
    if 'them' in text and not local_antecedent(text):
        return None
    months = MONTH.findall(text)
    if len(months) != 1:
        return None
    text = reviewed_transfer.normalize(domain, text)
    # Strip politeness only at the beginning. Never ignore a qualifier at the end.
    text = re.sub(r'^(?:could you |can you )(?:please )?(?:tell me |give me )?', '', text)
    text = re.sub(r'\busing dated records\b','',text)
    body = text.replace(months[0],'').replace('no-shows','no shows').replace('no-show','no show')
    if re.search('[^a-z ,.?]',body):
        return None
    words = set(body.replace(',',' ').replace('.',' ').replace('?',' ').split()) - COMMON
    if not re.search(r'\b(?:how many|count|counts|number|totals|show|give|report)\b',body):
        return None
    if domain == SCHEDULE:
        if (words - {'appointment','appointments','scheduled','date','kept','no','shows'}
                or 'kept' not in words or not re.search(r'\bno shows?\b',body)
                or not re.search(r'\b(?:scheduled in|by scheduled date)\b',text)
                or re.search(r'\bno (?!shows?\b)',body)):
            return None
    elif (words - {'vaccine','vaccines','immunizations','doses','administered','distinct','patients','received','them'}
          or 'doses' not in words or 'administered' not in words or 'distinct patients' not in body):
        return None
    return domain, months[0]


def plan(domain,month,cutoff):
    # Rank all visible versions before filtering on service month. Moving a slot
    # out of the month or correcting a dose must invalidate the old outcome.
    if domain == SCHEDULE:
        key = "json_extract(payload,'$.appointment_id')"
        date = "substr(coalesce(json_extract(payload,'$.scheduled_date'),json_extract(payload,'$.slot_start')),1,10)"
        status = "json_extract(payload,'$.status')"
    else:
        key = "coalesce(json_extract(payload,'$.source_fhir_reference'),json_extract(payload,'$.immunization_id'))"
        date = 'event_date'
        status = "json_extract(payload,'$.administration_status')"
    sql = f"""WITH versions AS (
        SELECT patient_id, json_extract(payload,'$.source_system') AS source,
               {key} AS entity, {date} AS service_day, {status} AS outcome,
               available_date, record_id, coalesce(json_extract(payload,'$.version_seq'),0) AS seq
        FROM record WHERE stream='{STREAM[domain]}' AND available_date<=:cutoff
    ), ranked AS (
        SELECT *,row_number() OVER (
            PARTITION BY source,entity ORDER BY available_date DESC,seq DESC
        ) AS position FROM versions
    )
    SELECT patient_id,source,entity,service_day,outcome,available_date,record_id
    FROM ranked WHERE position=1 AND substr(service_day,1,7)=:month AND service_day<=:cutoff
    ORDER BY source,entity"""
    return Workflow(domain+'/1',sql,dict(month=month,cutoff=cutoff),('source','entity'))


def check(db,domain,params,rows):
    """Rebuild membership from the received ledger independent of JSON SQL and ranking."""
    latest, owners, versions, ids = {}, {}, set(), set()
    records = db.execute('SELECT patient_id,event_date,available_date,record_id,payload FROM record WHERE stream=?',
                         (STREAM[domain],))
    for index,(pid,event,available,rid,raw) in enumerate(records):
        if index>=100000:
            # Bound the independent in-memory pass. A truncated ledger cannot prove totals.
            raise OverflowError('Activity exceeds the synchronous reconciliation limit')
        if not reconciliation.valid_day(available):
            return None
        if available > params['cutoff']:
            continue
        body = json.loads(raw)
        if not isinstance(body,dict):
            return None
        source = body.get('source_system')
        if domain == SCHEDULE:
            key = body.get('appointment_id')
            day = (body.get('scheduled_date') or body.get('slot_start') or '')[:10]
            status = body.get('status')
        else:
            key = body.get('source_fhir_reference') or body.get('immunization_id')
            day,status = event,body.get('administration_status')
        if not all(isinstance(x,str) and x.strip() for x in (source,key,rid,pid)):
            return None
        seq = body.get('version_seq',0)
        identity = (source,key)
        order = available,seq
        if (type(seq) is not int or seq<0 or rid in ids or (identity,order) in versions
                or owners.setdefault(identity,pid)!=pid or not reconciliation.valid_day(day)):
            return None
        ids.add(rid)
        versions.add((identity,order))
        if identity not in latest or order > latest[identity][0]:
            latest[identity] = order,(pid,source,key,day,status,available,rid)
    truth = [row for _,row in latest.values() if row[3][:7]==params['month'] and row[3]<=params['cutoff']]
    if (not truth or len(rows)!=len(truth) or any(r[4] not in KNOWN[domain] for r in truth)
            or {r[-1]:r for r in truth}!={r[-1]:tuple(r) for r in rows}):
        return None
    members = {}
    if domain == SCHEDULE:
        members['kept'] = {r[1:3] for r in truth if r[4] in KEPT}
        members['no-shows'] = {r[1:3] for r in truth if r[4]=='no_show'}
    else:
        members['doses administered'] = {r[1:3] for r in truth if r[4] in GIVEN}
        members['distinct patients'] = {r[0] for r in truth if r[4] in GIVEN}
    return dict(records=len(truth),membership=digest(sorted(truth)),stream=STREAM[domain],
                tallies={name:len(values) for name,values in members.items()})


def summarize(domain,rows):
    if domain == SCHEDULE:
        return {'kept':sum(r[4] in KEPT for r in rows),'no-shows':sum(r[4]=='no_show' for r in rows)}
    doses = [r for r in rows if r[4] in GIVEN]
    return {'doses administered':len(doses),'distinct patients':len({r[0] for r in doses})}


def answer(question):
    parsed = intent(question)
    if not parsed or store.foreign() or store.mapping():
        return None
    domain,month = parsed
    enabled = os.environ.get('AGERE_BOTTLED','on')=='on'
    template = domain+' month {month} snapshot {cutoff}'
    hit = None
    try:
        with closing(store.connect()) as db:
            cutoff = store.as_of(db)
            if not reconciliation.valid_day(cutoff) or month>cutoff[:7]:
                return None
            registry = monthly_registry.plan(db,domain,month,cutoff)
            workflow = registry or plan(domain,month,cutoff)
            canonical = template.format(**workflow.params)
            if enabled:
                book = bottles.Bottles()
                with closing(book.db):
                    hit = book.match(canonical,statuses=('validated_native',),native_workflow=workflow)
            recipe,params = hit or ({'sql':workflow.sql},workflow.params)
            rows = findings.read(db,recipe['sql'],params)
            proof = (monthly_registry.verify(db,domain,params,rows,KNOWN[domain],KEPT,GIVEN)
                     if registry else check(db,domain,params,rows))
    except (ValueError,TypeError,sqlite3.Error,OverflowError,store.RecipeError):
        return None
    method = ('Final status per scheduled appointment. Kept includes arrived, attended and fulfilled.'
              if domain==SCHEDULE else
              'Count completed or administered primary records once per dose and once per distinct recipient. Historical entries excluded.')
    if not proof or proof['tallies']!=summarize(domain,rows):
        reason = 'No unambiguous source records for this month. Verify the source identifiers, version order, dates and statuses.'
        return findings.deliver(question,None,'scoped_structured_sql',{},None,reason,[],method,unmet=[reason])
    missing = proof.get('undated',0)
    if missing and not re.search(r'\busing dated records\b',question,re.I):
        reason = (f'{missing} records have no usable date. '
                  'Please specify “using dated records” to exclude them from the monthly counts.')
        return findings.deliver(question,None,'scoped_structured_sql',{},None,reason,[],method,unmet=[reason])
    counts = summarize(domain,rows)
    proof.update(counts=counts,month=month,as_of=cutoff)
    tier = 'bottles' if hit else 'scoped_structured_sql'
    if domain==SCHEDULE:
        kept, missed = counts['kept'],counts['no-shows']
        summary = f"{kept} kept, {missed} no-show{'s' if missed!=1 else ''}"
    else:
        doses, patients = counts['doses administered'],counts['distinct patients']
        summary = (f"{doses} dose{'s' if doses!=1 else ''} administered, "
                   f"{patients} distinct patient{'s' if patients!=1 else ''}")
    headline = f'{month} as of {cutoff}: {summary}.'
    table = findings.table('Final received '+STREAM[domain],('Patient','Source','Event ID','Service day',
                            'Status','Available date','Record ID'),rows)
    tables = [table]
    if missing:
        headline += f" Excluded {missing} undated record{'s' if missing!=1 else ''} in the source."
    slots = proof.get('slot_witnesses',[])
    if slots:
        tables.append(findings.table('Slot dates supplied by earlier versions',
                                     ('Event ID','Scheduled date','Record ID'),slots))
    result = findings.deliver(question,None,tier,{},None,headline,tables,method)
    result['answer']['sources'] = [row[-1] for row in rows+slots]
    # Even a zero requires all the final status records to justify the absence.
    items = [dict(id=key, request=key, status='resolved', value=value,
                  evidence_ids=result['answer']['sources']) for key,value in counts.items()]
    ask_context.evidence_checklist(domain,params,items,required=tuple(counts),
                                  source_versions={r[-1]:digest(tuple(r)) for r in rows+slots})
    reconciliation.bind(result,domain,proof)
    receipt = result['planner_receipt']
    receipt['recipe'] = dict(sql=recipe['sql'],params=params)
    receipt['steps'] = [dict(tier=tier,component='native_sql',outcome='validated',usd=0.0)]
    if hit:
        receipt['recipe']['bottle_id'] = recipe['id']
    if enabled and not ledger.hosted() and not evaluation.active():
        book = bottles.Bottles()
        with closing(book.db):
            if hit:
                book.used(recipe['id'],question,params)
            else:
                specs = {k:dict(type='text',value=v) for k,v in params.items()}
                book.add(canonical,dict(sql=workflow.sql,params=specs,rebind=tuple(params),grain=list(workflow.grain),
                         question_template=template),dict(ok=True,checks=[dict(name='exact_version_membership',ok=True)]),
                         dict(question=canonical,model='native_sql',native_workflow=workflow.name,
                              native_workflow_source=str(store.path().resolve())),status='validated_native')
    return result
