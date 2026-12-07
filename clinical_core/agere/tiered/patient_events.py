"""Patient-scoped event relationships for multi-part requests, using the native chart."""
import json
import re
import sqlite3
from contextlib import closing
from datetime import date, timedelta

from . import primary_findings as pf, scoped_analytics, store, warehouse_gpt


def laboratory(question,patient,db,days):
    rows=pf.read(db,"""SELECT record_id,event_date,json_extract(payload,'$.requested_tests_local')
        FROM record WHERE patient_id=? AND stream='laboratory_orders' ORDER BY event_date,record_id""",(patient,),[patient])
    if not rows or any(not d for _,d,_ in rows):return
    results=pf.read(db,"""SELECT record_id,event_date,result_status,result_current,excluded_reason FROM measurement
        WHERE patient_id=? AND source_table='labs' ORDER BY event_date,record_id""",(patient,),[patient])
    linked=pf.read(db,"""SELECT json_extract(n.payload,'$.laboratory_order_record_id'),
        json_extract(j.value,'$.original_source_record_id') FROM record n,json_each(n.payload,'$.observations') j
        WHERE n.patient_id=? AND n.stream='laboratory_result_notifications'""",(patient,),[patient])
    attempts=pf.read(db,"""SELECT json_extract(payload,'$.laboratory_order_record_id'),event_date,
        json_extract(payload,'$.collection_status'),json_extract(payload,'$.reason_reported'),record_id
        FROM record WHERE patient_id=? AND stream='laboratory_collection_attempts' ORDER BY event_date,record_id""",(patient,),[patient])
    ids={rid for rid,_,_ in rows}
    if any(oid not in ids or not day for oid,day,*_ in attempts):return
    by_order={}
    for order,record in linked:
        by_order.setdefault(order,set()).add(record)
    valid=[(rid,d) for rid,d,status,current,excl in results if d and not excl and current==1 and str(status).lower() in ('final','corrected','amended')]
    summary=[];collections=[];sentences=[]
    for oid,start,tests in rows:
        stop=(date.fromisoformat(start)+timedelta(days=days)).isoformat()
        within=[(rid,d) for rid,d in valid if start<=d<=stop]
        direct=[(rid,d) for rid,d in within if rid in by_order.get(oid,set())]
        summary.append([start,', '.join(json.loads(tests or '[]')),min((d for _,d in within),default=None),
                        len(within),min((d for _,d in direct),default=None),len(direct),oid])
        for key,day,status,reason,aid in attempts:
            if key!=oid:continue
            later=next(((rid,d) for rid,d in direct if d>day),None)
            next_date=later[1] if later else next((d for _,d in within if d>day),None)
            basis='Order-linked notification' if later else ('Date window only' if next_date else 'None in window')
            collections.append([start,day,status,reason,next_date,basis,oid,aid,later[0] if later else None])
            sentences.append(f'For the {start} order, the {day} collection was recorded as {str(status).replace("_"," ")} ({str(reason).replace("_"," ")}). '
                             +(f'The next usable result was dated {next_date} ({basis.lower()}).' if next_date else 'No later usable result was found in the window.'))
    n=len(summary);miss=sum(not row[3] for row in summary);confirmed=sum(bool(row[5]) for row in summary)
    explanation=' '.join(sentences) if sentences else 'No separate collection attempt was recorded for these orders.'
    explanation+=' A result dated in the window may fall near several orders. The linked column separately requires a notification naming both the order and the original result. A result for one test does not establish completion of every test on a panel.'
    statuses={}
    for _,day,status,current,excluded in results:
        label='Excluded by source' if excluded else ('Record no longer current' if current==0 else ('Usable dated final/amended/corrected' if current==1 and str(status).lower() in ('final','corrected','amended') and day else 'Status or date unconfirmed'))
        statuses[label]=statuses.get(label,0)+1
    return pf.deliver(question,[patient],'patient_lab_order_followthrough',dict(missing=miss,orders=n,days=days,linked_orders=confirmed),
        '{missing} of {orders} blood-test orders lacked a usable result within {days} days. Lab notifications explicitly link an in-window result to {linked_orders} of those orders.',
        explanation,[pf.table('Every order and its original results',['Ordered','Tests requested','First result in date window','Results in window','First explicitly linked result','Linked results','Order record'],summary),
        pf.table('Collection attempts and later results',['Order date','Attempt date','Status','Documented reason','Later usable result','Basis','Order record','Attempt record','Linked result record'],collections),
        pf.table('Status of all lab measurement rows in this chart',['Source classification','Rows'],sorted(statuses.items()))],
        'Native lab orders, same-patient measurements, order-addressed result notifications and collection attempts.')


def plain(value):
    return str(value).replace('_',' ') if value is not None else 'unrecorded'


def medication(question,patient,db,period):
    personal=[patient]
    original=pf.read(db,"""SELECT record_id,event_date,json_extract(payload,'$.encounter_id'),payload FROM record
        WHERE patient_id=? AND stream='reported_medication_entries' AND event_date BETWEEN ? AND ? ORDER BY event_date,record_id""",(patient,*period),personal)
    if not original:return
    encounters={(row[1],row[2]) for row in original}
    if len(encounters)!=1 or not original[0][2]:return
    day,enc=next(iter(encounters));reports=[(rid,json.loads(payload)) for rid,_,_,payload in original]
    interviews={p.get('interview_record_id') for _,p in reports if p.get('interview_record_id')}
    names={p['medication_name_reported'].casefold():p['medication_name_reported'] for _,p in reports}
    if len(names)!=len(reports):return
    native=pf.read(db,"""SELECT stream,event_date,record_id,payload FROM record WHERE patient_id=?
            AND stream IN ('medication_reconciliation','medication_review_decisions','original_regimen_decisions',
            'prescription_reassessment_decisions','medication_symptom_assessments') AND event_date>=? ORDER BY event_date,record_id""",(patient,day),personal)
    picked=pf.read(db,'SELECT drug_name,fill_date,fill_id FROM fill WHERE patient_id=? ORDER BY fill_date,fill_id',(patient,),personal)
    def ingredient(name):
        return re.split(r'\s+\d|\s+\[',name.casefold(),maxsplit=1)[0].strip()
    keys={ingredient(n) for n in names}
    if len(keys)!=len(names):return
    def matches(a,b):
        return ingredient(a)==ingredient(b)
    table_reports=[];decisions=[];assessments=[];history=[];fills=[];variants=[]
    for rid,p in reports:
        name=p['medication_name_reported']
        table_reports.append([name,p.get('use_statement'),p.get('dose_reported'),p.get('frequency_reported'),p.get('days_used_recalled'),rid])
        group=[(label,d,ref) for label,d,ref in picked if label and d and matches(label,name)]
        most=max((d for _,d,_ in group),default=None)
        fills.append([name,most,next((ref for _,d,ref in reversed(group) if d==most),None)])
        for label in sorted({a for a,_,_ in group}):
            d,ref=max((d,ref) for a,d,ref in group if a==label);variants.append([label,d,ref])
    for stream,d,rid,raw in native:
        v=json.loads(raw)
        if v.get('encounter_id')!=enc and v.get('interview_record_id') not in interviews:continue
        if stream=='medication_reconciliation':
            for item in v.get('medications',[]):
                if ingredient(item.get('name','')) in keys:
                    history.append([d,item['name'],item.get('reported_status'),item.get('days_used_reported'),item.get('report_window_days'),item.get('prescription_directions_text'),rid])
        elif stream=='medication_review_decisions':
            for e in v.get('entries',[]):
                if ingredient(e.get('medication_name','')) in keys:
                    decisions.append([d,e['medication_name'],stream,e.get('disposition'),e.get('reason') or e.get('current_use_statement'),rid])
        elif ingredient(v.get('medication_name','')) in keys:
            if stream=='medication_symptom_assessments':
                assessments.append([d,v['medication_name'],v.get('prior_concern_description'),v.get('current_report'),v.get('drug_causality_established'),v.get('clinical_disposition'),rid])
            else:decisions.append([d,v['medication_name'],stream,v.get('status'),v.get('reason'),rid])
    lines=["The original interview listed "+", ".join(p["medication_name_reported"] for _,p in reports)+"."]
    if all(not p.get("dose_reported") and not p.get("frequency_reported") for _,p in reports):
        lines.append("That interview did not confirm a dose or frequency for any of them.")
    for _,name,status,used,window,label,_ in history:
        if used is not None and window:
            lines.append(f'At the focused review you reported taking {name} on {used} of {window} days. The label directions were “{label}”.' if label else f'You reported {name} use on {used} of {window} days.')
    for _,name,kind,status,reason,_ in decisions:
        if kind!='medication_review_decisions':
            lines.append(f'{name}: {plain(status)}. {reason or ""}')
    for _,name,desc,current,causal,disposition,_ in assessments:
        lines.append(f'The symptom assessment names {name}. {desc or ""} {current or ""} '+('The assessment did not establish that the medicine caused the symptom.' if causal is False else f'Causation in this assessment: {plain(causal)}.'))
    lines.extend(f'{name}: '+(f'last recorded dispensing {last}.' if last else 'no dispensing found in the available pharmacy records.') for name,last,_ in fills)
    last=max((d for _,d,_ in picked if d),default=None)
    if last:lines.append(f'The last dispensing record anywhere in this chart is dated {last}. Later pickups are unknown.')
    return pf.deliver(question,personal,'patient_visit_medication_evidence',dict(visit=day,medicines=len(reports)),
        'The medication history at your {visit} visit listed {medicines} medicines.', ' '.join(lines),
        [pf.table('Original interview statements',['Medicine','Current use','Dose recalled','Frequency recalled','Days recalled','Source'],table_reports),
         pf.table('Focused review and label instructions',['Date','Medicine','Reported status','Days used','Window in days','Label directions','Source'],history),
         pf.table('Documented decisions',['Date','Medicine','Type','Decision','Reason or use statement','Source'],decisions),
         pf.table('Symptom assessment',['Date','Named medicine','Earlier concern','Current report','Causation established','Recorded disposition','Source'],assessments),
         pf.table('Last dispensing by medicine',['Original medicine','Last dispensing','Fill record'],fills),
         pf.table('Last dispensing by original pharmacy label',['Label','Last dispensing','Fill record'],variants)],
        'One dated history-taking encounter, records linked to it or its interview, and dispensing for the same medicines in this patient’s chart.')


def answer(question,patient):
    q=question.lower()
    plan=None
    window=re.findall(r'within (\d{1,3}) days?',q)
    if (len(window)==1 and re.search(r'blood tests?|lab(?:oratory)? tests?',q) and 'order' in q and 'result' in q
            and pf.covers(q,"looking look blood tests test lab laboratory doctors ordered order orders don t doesn results result chart within days day afterward afterwards explain example draw couldn could collected collection missed understand may link links directly not lack missing have draws show without")):
        plan=laboratory;scope=int(window[0])
    elif (re.search(r'medicine|medication|prescription',q) and re.search(r'pharmacy|pick(?:ed)? up|dispens',q) and
          re.search(r'report|told',q) and re.search(r'symptom|decid|decision',q) and 'visit' in q
          and pf.covers(q,"visit told medicines medicine medications medication taking report reported anyone decide decisions anything original link linked symptom symptoms pharmacy data last picked pick up each those show did")):
        scope=scoped_analytics.calendar_period(q)
        if scope and scope[0][:7]==scope[1][:7]:plan=medication
    if not plan or not warehouse_gpt.registered_scope([patient],personal=True):return
    try:
        with closing(store.connect(cohort=[patient])) as db:
            return plan(question,patient,db,scope)
    except (sqlite3.DatabaseError,ValueError,TypeError,KeyError,OverflowError,store.RecipeError) as e:
        from ..clinical import ask_context
        ask_context.remember('native_finding_handoff',dict(operation=plan.__name__,reason=str(e)[:200]),cohort=[patient])
