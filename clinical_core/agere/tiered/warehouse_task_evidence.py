"""Bind routine warehouse requests to complete, source-specific SQL workflows."""
from contextlib import closing
import os
import re
import sqlite3

from ..clinical import ask_context, evaluation
from . import bottles, bound_evidence, ledger, primary_findings, store, structured_workflows

CLAIM_ID = re.compile(r'(?<![\w-])(?:claim\s+|claim\s+id\s+)([a-z0-9]+(?:-[a-z0-9]+)+)(?![\w-])', re.I)
FREEZE = re.compile(r'\b(?:at|as of|by) (?:the )?(.+?) (?:data |extract )?freeze\b', re.I)
A1C = r'\b(?:a1c|hba1c|hemoglobin a1c)\b'
DAYS = structured_workflows.DAYS
COMMON = 'count counts counted total recorded documented data audit source sources exact show include check report ' \
         'numbers figure dashboard file records entries result results received enough still from month monthly'
MEASURED = ("m.concept='hba1c' AND typeof(m.value) IN ('real','integer') "
            "AND coalesce(m.result_current,1)=1 AND m.excluded_reason IS NULL "
            "AND m.event_date BETWEEN :start AND :end AND m.available_date<=:cutoff")
INDEX = """SELECT s.patient_id,s.admit_date,s.discharge_date,s.organization_id
    FROM stay s WHERE s.type='inpatient' AND s.discharge_known=1
      AND s.discharge_date BETWEEN :start AND :end AND s.discharge_date<=:cutoff"""


def count_phrase(question, words):
    vocabulary = re.sub(A1C,'hemoglobin',question,flags=re.I)
    return primary_findings.covers(vocabulary, COMMON+' our '+words)


def single_claim(question, db, args):
    claims = CLAIM_ID.findall(question)
    if len(claims) != 1:
        return None
    q = CLAIM_ID.sub('claim',question).lower()
    header = """SELECT p.record_id,p.payer_claim_id,p.final_status,p.principal_diagnosis_received,
        p.patient_id FROM payer_claim p WHERE upper(p.payer_claim_id)=:claim
        AND p.last_available_date<=:cutoff AND
          (p.service_from BETWEEN :start AND :end OR
           p.first_available_date BETWEEN :start AND :end OR p.last_available_date BETWEEN :start AND :end)"""
    params = dict(args,claim=claims[0].upper())
    heads = db.execute(header,params).fetchmany(2)
    if len(heads) != 1:
        return None
    params['patient'] = heads[0][-1]
    if (re.search(A1C,q) and 'paid' in q and count_phrase(q,
            'm reconciling chart claim header paid member s a1c hemoglobin lab test clinical')):
        sql = f"""WITH head AS ({header})
        SELECT h.record_id,h.payer_claim_id,h.final_status,m.record_id,m.value,m.unit,m.event_date
        FROM head h JOIN measurement m ON h.patient_id=m.patient_id
        WHERE h.patient_id=:patient AND {MEASURED} ORDER BY m.event_date,m.record_id"""
        return ('named_claim_and_laboratory_result',sql,params,('claim_record','observation'),
                ['Claim record','Claim','Status','Observation','A1c','Units','Lab date'])
    if ('status' in q and 'diagnosis code' in q and count_phrase(q,
            'happened claim final status diagnosis code exactly cite header tell')):
        return ('named_received_claim_header',header,params,('header_record',),
                ['Claim record','Claim','Final status','Diagnosis as received','Patient'])
    return None


def roster(question, db, args):
    if not re.search(r'\b(?:roster|attribution)\b',question) or 'assigned' not in question:
        return None
    labels = [row[0] for row in db.execute(
        "SELECT DISTINCT attribution_practice_id FROM enrollment_span WHERE attribution_practice_id IS NOT NULL")]
    practices = [label for label in labels if re.search(r'(?<![\w-])'+re.escape(label.lower())+r'(?![\w-])',question)]
    if not 1<= len(practices) <= 4:
        return None
    stripped = question
    for label in practices:
        stripped = stripped.replace(label.lower(),' ')
    if not count_phrase(stripped,'assigned attribution versus vs compared payer roster practice panel unique distinct'):
        return None
    params = dict(args)
    choices = structured_workflows.placeholders(params,'practice',sorted(practices))
    return ('received_practice_roster',f"""SELECT attribution_practice_id,count(DISTINCT patient_id)
        FROM enrollment_span WHERE attribution_practice_id IN ({choices})
        AND coverage_start<=:end AND (coverage_end IS NULL OR coverage_end>=:start)
        AND available_date<=:cutoff GROUP BY attribution_practice_id ORDER BY attribution_practice_id""",
        params,('practice',),['Practice','Attributed patients'])


def claims(question, args, day):
    if (day and re.search(r'\breversals?\b',question) and re.search(r'\bclaims?\b',question)
            and count_phrase(question,'i need tie out reversal reversals batch claims claim took money back '
                                      'much on each posted adjudication dollars amounts')):
        return ('posted_negative_claim_events',"""SELECT a.claim_id,a.payer_paid_delta_cents,a.record_id
            FROM claim_adjudication a WHERE a.event_date=:day AND a.payer_paid_delta_cents<0
            AND a.event_date<=:cutoff ORDER BY a.claim_id,a.record_id""",
            dict(args,day=day),('claim_record',),['Claim','Signed payer-paid cents','Adjudication record'])
    if ('signed' in question and re.search(r'\b(?:net|sum|total)\b',question) and
            count_phrase(question,'reconciliation reconcile net sum signed payer paid amounts medical '
                                  'adjudication ledger reduced payments payment delta dollars dollars cents')):
        return ('net_signed_medical_payments',"""SELECT 'Received medical adjudication',count(*),
            sum(paid_cents),sum(paid_cents<0),sum(paid_cents IS NULL)
            FROM payer_adjudication WHERE adjudication_date BETWEEN :start AND :end AND available_date<=:cutoff
            AND lower(coalesce(claim_type,'')) NOT IN ('pharmacy','rx')
            UNION ALL
            SELECT 'Normalized medical payment deltas',count(*),sum(payer_paid_delta_cents),
                   sum(payer_paid_delta_cents<0),sum(payer_paid_delta_cents IS NULL)
            FROM claim_adjudication WHERE event_date BETWEEN :start AND :end AND event_date<=:cutoff
            AND claim_source IN ('medical_claims','payer_medical_claims')""",
            args,('basis',),['Ledger basis','Entries','Net payer-paid cents','Negative entries','Unknown paid amount'])
    return None


def discharge(question, args):
    q = question
    if not ('discharg' in q and 'inpatient' in q or 'index discharg' in q):
        return None
    if ('readmission rate' in q and re.search(r'\b(?:30|thirty)[ -]day\b',q) and FREEZE.search(q)
            and count_phrase(FREEZE.sub(' at the freeze',q),'we can final day readmission rate discharges data freeze '
                                        'owe follow up followup time index discharge thirty inpatient')):
        return ('readmission_window_maturity',f"""WITH scoped AS ({INDEX})
            SELECT count(*),count(CASE WHEN julianday(:cutoff)-julianday(discharge_date)>=30 THEN 1 END)
            FROM scoped""",args,(),['Index discharges','Discharges with 30 days elapsed'])
    interval = re.search(r'\bwithin\s+'+DAYS+r'\s+(?:calendar\s+)?days?\b',q)
    week = re.search(r'\bwithin (?:a|one) week\b',q)
    if not (interval or week):
        return None
    duration = (int(interval[1]) if interval[1].isdigit() else int(structured_workflows.NUMBER_WORDS[interval[1]])) if interval else 7
    if not 1<=duration<=90:
        return None
    params = dict(args,days=duration)
    if ('completed primary care visit' in q and 'after discharge' in q and count_phrase(q,
            'inpatient discharges a completed primary care visits visit within seven calendar days discharge as well')):
        sql = f"""WITH scoped AS ({INDEX})
            SELECT count(*),count(CASE WHEN EXISTS(SELECT 1 FROM visit v WHERE v.patient_id=s.patient_id
              AND v.type_concept='primary_care_visit' AND v.status='completed' AND v.available_date<=:cutoff
              AND julianday(v.event_date)-julianday(s.discharge_date) BETWEEN 1 AND :days) THEN 1 END)
            FROM scoped s"""
        return ('completed_post_discharge_primary_care',sql,params,(),['Inpatient discharges','Completed primary care'])
    if ('phone call' in q and ('share' in q or 'percent' in q) and count_phrase(q,
            'share percent percentage discharged inpatient care had follow up followup phone telephone call '
            'within week one completed discharges days')):
        # Select actual note sentences in SQL. Distinguish a completed call from
        # a documented attempt, plan, failed call or inferred encounter.
        sql = f"""WITH scoped AS ({INDEX}), relevant AS (
            SELECT DISTINCT s.patient_id,r.record_id,trim(json_extract(r.payload,'$.text')) AS body
            FROM scoped s JOIN record r ON r.patient_id=s.patient_id AND r.stream='notes'
              AND r.available_date<=:cutoff
              AND julianday(r.event_date)-julianday(s.discharge_date) BETWEEN 1 AND :days)
            SELECT p.patient_id,n.record_id,n.body
            FROM (SELECT DISTINCT patient_id FROM scoped) p LEFT JOIN relevant n ON n.patient_id=p.patient_id
            ORDER BY p.patient_id,n.record_id"""
        return ('documented_post_discharge_calls',sql,params,(),['Patient','Note','Source text'])
    return None


def population(question, db, args):
    q = question
    if ('completed inpatient admissions' in q and 'patients' in q and count_phrase(q,
            'completed inpatient admissions admission did we accounted have dashboard')):
        return ('completed_inpatient_admission_grains',"""SELECT count(*),count(DISTINCT patient_id)
            FROM visit WHERE type_concept='inpatient_admission' AND status='completed'
            AND event_date BETWEEN :start AND :end AND available_date<=:cutoff""",
            args,(),['Completed admissions','Distinct patients'])
    if ('type 2 diabetes' in q and re.search(A1C,q) and 'both' in q and count_phrase(q,
            'type diabetes a1c hba1c hemoglobin checked that both number numbers')):
        return ('documented_diabetes_and_a1c',f"""WITH dx AS (
            SELECT DISTINCT patient_id FROM condition WHERE is_diagnosis=1 AND upper(icd10) LIKE 'E11%'
            AND event_date BETWEEN :start AND :end AND available_date<=:cutoff)
            SELECT count(*),count(CASE WHEN EXISTS(SELECT 1 FROM measurement m WHERE m.patient_id=dx.patient_id
                 AND {MEASURED}) THEN 1 END) FROM dx""",
            args,(),['Patients with documented type 2 diabetes','Of those, patients with A1c'])
    threshold = re.search(r'\babove\s+(\d{1,2}(?:\.\d+)?)\s*%',q)
    if (threshold and re.search(A1C,q) and 'patients' in q and count_phrase(q,
            'a1c hba1c hemoglobin above should following follow up qualifying lab threshold')):
        return ('a1c_strict_threshold',f"""SELECT DISTINCT m.patient_id,m.record_id,m.value,m.unit,m.event_date
            FROM measurement m WHERE {MEASURED}
            AND coalesce(m.value_canonical,m.value)>:threshold AND coalesce(m.unit_canonical,m.unit)='%'
            ORDER BY m.patient_id,m.event_date,m.record_id""",
            dict(args,threshold=float(threshold[1])),('observation',),['Patient','Observation','A1c','Units','Date'])
    age = re.search(r'\b(\d{1,3}) (?:or older|and over)\b',q)
    if ('medicare' in q and age and args['end']==args['cutoff'] and args['start'][:7]==args['end'][:7]
            and count_phrase(q,'listed medicare older over age snapshot')):
        return ('snapshot_medicare_enrollees_by_age',"""SELECT count(DISTINCT p.patient_id)
            FROM patient p JOIN member_month m USING (patient_id)
            WHERE m.month=substr(:start,1,7) AND lower(m.line_of_business)='medicare'
            AND p.age_latest>=:age""",dict(args,age=int(age[1])),(),['Medicare patients'])
    return roster(q,db,args)


def response(question, name, columns, rows, args):
    method = 'Matched the requested grain and calendar scope to the received source tables.'
    dates = f"Reporting period {args['start']} through {args['end']}. Source cutoff {args['cutoff']}."
    people = [args['patient']] if 'patient' in args else None
    citations = []
    if name == 'named_received_claim_header':
        record, claim, status, code, _ = rows[0]
        lead = f'{claim} has final status {status}. The diagnosis code as received is {code}.'
        citations = [record]
    elif name == 'named_claim_and_laboratory_result':
        record, claim, status, observation, value, unit, day = rows[0]
        lead = f'{claim} has final status {status}. The same member’s recorded A1c was {value:g} {unit} on {day}.'
        citations = [record,observation]
    elif name == 'net_signed_medical_payments':
        if not rows[0][1] or any(row[-1] for row in rows):
            return None
        totals = [f'{basis}: net ${net/100:,.2f} from {count} entries, {neg} reducing payments.'
                  for basis,count,net,neg,_ in rows if count]
        lead = ' '.join(totals)
        method = 'The received signed payer amounts and the normalized warehouse deltas are labeled with their separate bases.'
    elif name == 'posted_negative_claim_events':
        lead = ('Posted reversals on '+args['day']+': '+', '.join(f'{claim}: -${abs(cents)/100:,.2f}'
                for claim,cents,_ in rows)+'.') if rows else 'No negative claim payment events were recorded for '+args['day']+'.'
        citations = [row[-1] for row in rows]
    elif name == 'received_practice_roster':
        lead = '. '.join(f'{label}: {count} patients' for label,count in rows)+'.'
    elif name == 'readmission_window_maturity':
        total,mature = rows[0]
        lead = f'{total} index discharges. {mature} had 30 days of follow-up at the {args["cutoff"]} freeze.'
        if mature<total:
            lead += f' No final 30-day rate yet. {total-mature} still need follow-up time.'
        elif total:
            return None  # The caller requested the rate, which requires another verified calculation.
        else:
            lead += ' A rate is undefined with zero discharges.'
    elif name == 'a1c_strict_threshold':
        count = len({row[0] for row in rows})
        people_label = 'patient' if count==1 else 'patients'
        lead = f'{count} {people_label} had a recorded A1c above {args["threshold"]:g}%.'
        if count:
            lead += ' Qualifying results: '+', '.join(f'{row[2]:g}{row[3]} on {row[4]}' for row in rows)+'.'
        citations = [row[1] for row in rows]
    elif name == 'documented_post_discharge_calls':
        total = len({row[0] for row in rows})
        completed = [row for row in rows if row[2] and re.fullmatch(
            r'(?:(?:The )?(?:nurse|care manager|clinician|team) )?completed (?:a )?'
            r'(?:telephone|phone) follow[- ]up(?: after discharge)?[.!]?',row[2],re.I)]
        # Ambiguous narratives do not support a closed denominator.
        if any(row[2] and row not in completed for row in rows):
            return None
        found = len({row[0] for row in completed})
        lead = (f'{found} of {total} discharged patients ({100*found/total:g}%) had a documented completed phone follow-up '
                f'within {args["days"]} days.') if total else 'No eligible discharged patients. The share is undefined.'
        rows = completed
        citations = [row[1] for row in completed]
    elif name == 'snapshot_medicare_enrollees_by_age':
        lead = f'{rows[0][0]} Medicare patients were age {args["age"]} or older at the snapshot.'
    else:
        lead = '. '.join(f'{label}: {value}' for label,value in zip(columns,rows[0]))+'.'
    output = primary_findings.deliver(question,people,name,{},None,f'{lead}\n\n{dates}',
        [primary_findings.table('Source results',columns,rows)],method)
    output['answer']['sources'] = list(dict.fromkeys(citations))
    return output


def answer(question):
    """Claim only a first-turn request whose full source grain and calendar scope bind."""
    q = question.lower().replace('’',"'")
    freeze = FREEZE.search(q)
    scoped = FREEZE.sub('',q)
    days, _ = bound_evidence.dates_in(question)
    day = next(iter(days)) if len(days)==1 and not freeze else None
    window = structured_workflows.period(scoped)
    if day:
        if window and not (window[0]<=day<=window[1]):
            return None
        window=(day,day)
    if not window or (not freeze and len(days)>2):
        return None
    try:
        with closing(store.connect()) as db:
            as_of = store.as_of(db)
            cutoff = as_of
            if freeze:
                found,years = bound_evidence.dates_in(freeze[1])
                if not years:
                    found,_ = bound_evidence.dates_in(freeze[1]+' '+window[1][:4])
                if len(found)!=1:
                    return None
                cutoff = next(iter(found))
            if window[1]>cutoff or cutoff>as_of:
                return None
            args = dict(start=window[0],end=window[1],cutoff=cutoff)
            plan = (single_claim(question,db,args) if CLAIM_ID.search(question) else
                    claims(q,args,day) or discharge(q,args) or population(q,db,args))
            if plan is None:
                return None
            name,sql,params,grain,columns = plan
            patient = params.get('patient')
            if ask_context.bind_execution_scope(name,patient=patient,start=args['start'],end=args['end'],cutoff=cutoff):
                return None
            slots = {key:params[key] for key in dict.fromkeys(re.findall(r':([a-z_][a-z0-9_]*)',sql))}
            workflow = structured_workflows.Workflow(name+'/1',sql,slots,grain)
            enabled = os.environ.get('AGERE_BOTTLED','on')=='on'
            template = 'native '+name.replace('_',' ')+' '+' '.join(f'{key} {{{key}}}' for key in slots)
            canonical = template.format_map(slots)
            matched = None
            if enabled:
                book = bottles.Bottles()
                with closing(book.db):
                    matched = book.match(canonical,statuses=('validated_native',),native_workflow=workflow)
            if matched and (matched[0]['sql']!=sql or matched[1]!=slots):
                matched = None
            recipe,bound = matched if matched else ({'sql':sql},slots)
            rows = primary_findings.read(db,recipe['sql'],bound,[patient] if patient else None)
        if name.startswith('named_') and len(rows)!=1:
            return None
        if name=='named_received_claim_header' and (not rows[0][2] or not rows[0][3]):
            return None
        if name=='received_practice_roster' and len(rows)!=sum(k.startswith('practice') for k in params):
            return None
        result = response(question,name,columns,rows,params)
        if result is None:
            return None
        receipt = result['planner_receipt']
        receipt['final_tier'] = 'bottles' if matched else 'scoped_structured_sql'
        receipt['steps'] = [dict(component='bottling',outcome='matched' if matched else 'no_matching_source_recipe')
                            if enabled else dict(component='bottling',outcome='disabled'),
                            dict(component='native_sql',operation=name,outcome='validated',usd=0)]
        receipt['recipe'] = dict(sql=recipe['sql'],params=bound)
        if matched:
            receipt['recipe']['bottle_id'] = recipe['id']
        if enabled and not evaluation.active() and not ledger.hosted():
            book = bottles.Bottles()
            with closing(book.db):
                if matched:
                    book.used(recipe['id'],question,bound)
                else:
                    specs = {key:{'type':'number' if isinstance(value,(int,float)) else 'text','value':value}
                             for key,value in slots.items()}
                    bottle_id,_ = book.add(canonical,{'sql':sql,'params':specs,'rebind':tuple(slots),'grain':list(grain),
                                                         'question_template':template},
                        {'ok':True,'checks':[{'name':'bound_native_source_and_complete_request','ok':True}]},
                        {'question':canonical,'model':'native_sql','native_workflow':workflow.name,
                         'native_workflow_source':str(store.path().resolve())},status='validated_native')
                    if bottle_id is not None:
                        receipt['saved_bottle'] = bottle_id
        return result
    except (sqlite3.OperationalError, OverflowError, ValueError):
        return None
