"""Independent source checks for computations with a population or payment grain."""
from datetime import date
from ...contracts import digest
from ..clinical import ask_context


def bind(result, kind, checked):
    """Seal visible rows and exact citations, including evidence appended after rendering."""
    answer=result['answer']
    record=dict(kind=kind,checked=checked,view=view(answer),question=digest(result['question']))
    ask_context.remember('source_reconciliation',record)
    result['planner_receipt']['reconciliation']=record


def view(answer):
    return digest({k:answer.get(k) for k in ('headline','sources','evidence_tables','table','status')})


def verify(context,result):
    records=[o['evidence'] for o in context.get('observations',[]) if o['kind']=='source_reconciliation']
    stamp=(result.get('planner_receipt') or {}).get('reconciliation')
    # A prior turn can have a different reconciliation. Check the current
    # question only, with no carry-over of the preceding answer.
    relevant=[r for r in records if r.get('question')==digest(result.get('question'))]
    if not relevant and not stamp:
        return True
    return bool(stamp and stamp in relevant and stamp['checked'] and stamp['view']==view(result.get('answer') or {})
                and stamp['question']==digest(result.get('question')))


def valid_day(s):
    try:
        return date.fromisoformat(s).isoformat()==s
    except (ValueError,TypeError):
        return False


def attribution(db,month,cutoff,rows):
    """Use date bounds rather than substring matching. Compare the membership, not just counts."""
    start=date.fromisoformat(month+'-01')
    end=date(start.year+int(start.month==12),start.month%12+1,1)
    truth={}
    unassigned=set()
    for pid,prac,day,available,key in db.execute(
            'SELECT patient_id,attribution_practice_id,coverage_start,available_date,record_id FROM enrollment_span '
            'WHERE coverage_start>=? AND coverage_start<?',(start.isoformat(),end.isoformat())):
        if not valid_day(available) or not valid_day(day):
            return False
        if available>cutoff:
            continue
        if not (prac or '').strip():
            unassigned.add(pid)
            continue
        if not pid or not key or key in truth:
            return False
        truth[key]=(pid,prac,day,available)
    if len(rows)!=len(truth) or {r[-1]:tuple(r[:-1]) for r in rows}!=truth:
        return False
    sets={}
    for pid,practice,*_ in truth.values():
        sets.setdefault(practice,set()).add(pid)
    members=set().union(*sets.values())
    return dict(distinct=len(members),by_practice={k:len(v) for k,v in sets.items()},
                membership_digest=digest(sorted((p,k) for k,v in sets.items() for p in v)),
                unassigned_only=len(unassigned-members),overlap=sum(map(len,sets.values()))-len(members))


def payments(db,params,rows):
    """A status never supplies the sign. Count each original financial record once."""
    expected={}
    credit=debit=0
    for rid,status,av,amount,service in db.execute(
            'SELECT record_id,claim_status,available_date,paid_cents,service_from FROM payer_adjudication '
            'WHERE payer_claim_id=:claim AND patient_id=:patient',params):
        if service!=params['service']:
            continue
        if not valid_day(av):
            return False
        if av>params['cutoff']:
            continue
        if (not rid or rid in expected or type(amount) is not int
                or (str(status).casefold() in ('reversal','reversed','void','voided') and amount>0)):
            return False
        expected[rid]=(status,av,amount)
        if amount<0:
            debit-=amount
        else:
            credit+=amount
    if len(rows)!=len(expected) or {r[0]:tuple(r[1:]) for r in rows}!=expected:
        return False
    if credit-debit!=sum(row[-1] for row in rows):
        return False
    return dict(events=len(rows),credit_cents=credit,debit_cents=debit,net_cents=credit-debit)


def corrected_roster(db,bindings,threshold,spans,values):
    """Do the denominator and eligible lab membership agree with a separate join?"""
    import math
    expected={}
    observed={}
    for patient,start,av,key in db.execute(
            "SELECT patient_id,coverage_start,available_date,record_id FROM enrollment_span "
            "WHERE coverage_start LIKE :month||'-%'",bindings):
        if not valid_day(av) or not valid_day(start):
            return False
        if av>bindings['cutoff']:
            continue
        if not patient or not key or key in expected:
            return False
        expected[key]=(patient,start,av)
    if len(expected)!=len(spans) or {r[-1]:tuple(r[:-1]) for r in spans}!=expected:
        return False
    eligible={r[0] for r in expected.values()}
    for pid,value,unit,av,key,status,current,issue in db.execute(
            """SELECT m.patient_id,m.value,m.unit,m.available_date,m.record_id,m.result_status,
                      m.result_current,m.correction_link_issue
               FROM measurement m JOIN (SELECT DISTINCT patient_id FROM enrollment_span
                      WHERE coverage_start LIKE :month||'-%' AND available_date<=:cutoff) r
               ON r.patient_id=m.patient_id WHERE m.concept='egfr'""",bindings):
        if (status!='corrected' or current!=1 or issue is not None or
                unit!='mL/min/1.73m2' or value is None):
            continue
        if not valid_day(av):
            return False
        if av>bindings['cutoff']:
            continue
        if (not key or key in observed or key in expected or pid not in eligible
                or type(value) not in (int,float) or not math.isfinite(value)):
            return False
        observed[key]=(pid,value,unit,av)
    if len(observed)!=len(values) or {r[-1]:tuple(r[:-1]) for r in values}!=observed:
        return False
    below={pid for pid,value,*_ in observed.values() if value<threshold}
    return dict(denominator=len(eligible),below=len(below),
                membership_digest=digest([sorted(eligible),sorted(below)]))
