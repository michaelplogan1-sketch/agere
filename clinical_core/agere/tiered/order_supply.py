"""Describe the written supply on a physically isolated, order-only medication chart."""
import json
import math
import re

from . import chart_series


def duration(order, directions, quantity, unit):
    supplied = (order.get('dispenseRequest') or {}).get('expectedSupplyDuration') or {}
    if supplied.get('code') in ('d', 'wk') and isinstance(supplied.get('value'), (float, int)):
        return supplied['value'] * (7 if supplied['code'] == 'wk' else 1), 'written days per fill'
    if not isinstance(quantity, (float, int)) or quantity <= 0 or len(directions) != 1:
        return None, None
    sig = directions[0]
    doses = sig.get('doseAndRate', [])
    dose = doses[0].get('doseQuantity', {}) if len(doses) == 1 else {}
    if not unit or dose.get('unit') != unit or not isinstance(dose.get('value'), (float, int)) or dose['value'] <= 0:
        return None, None
    timing = sig.get('timing', {}).get('code', {})
    hours = re.fullmatch(r'every (\d+) (?:hr|hours?)', timing.get('text', ''), re.I)
    if not hours or int(hours[1]) <= 0:
        return None, None
    days = quantity * int(hours[1]) / (24 * dose['value'])
    as_needed = sig.get('asNeededBoolean') or sig.get('asNeededCodeableConcept') or re.search(r'\bas needed\b|\bPRN\b', sig.get('text',''), re.I)
    return days, 'days at maximum written use' if as_needed else 'days at written frequency'


def answer(question, patient, db, catalog):
    q = question.casefold()
    if not (re.search(r'\b(?:each|every|all) (?:of (?:my|the) )?(?:orders?|prescriptions?|medicines?|medications?)\b', q)
            and re.search(r'\bsupply\b|\brun out\b|\bran out\b|\brunning out\b', q)):
        return None
    # A specialist can settle a question only when every clause concerns the
    # same all-order inventory. Other subjects and restrictions stay with Ask.
    clauses = [part for part in re.split(r'[?;.!]|\b(?:and|then)\b',q) if part.strip()]
    if any(not re.search(r'suppl|refill|filled|fill\b|run out|ran out|running out|exhaust|cost|paid|pay\b|price|copay|pick.?up', part) for part in clauses):
        return None
    if re.search(r'\b(?:before|since|between|after|last year|last month|only|except|titrate|adjust|recommend|should|side effects?|compare|blood pressure|labs?|diagnos\w*)\b',q):
        return None
    if re.search(r'\bas of\b',q) and not re.search(r'\b(?:today|now)\b',q):
        return None
    received = {k for k,_ in catalog['streams']}
    if not received <= {'patients','vitals','prescriptions'} or 'prescriptions' not in received:
        return None
    allowed = {'meta','patient','record','measurement','medication','prescription'}
    if not set(catalog['columns']) <= allowed:
        return None
    columns = catalog['columns'].get('prescription', [])
    if 'first_fill_date' not in columns or 'fills_received' not in columns:
        return None
    if db.execute('SELECT 1 FROM prescription WHERE first_fill_date IS NOT NULL OR fills_received>0 LIMIT 1').fetchone():
        return None
    raw = db.execute('SELECT record_id, event_date, payload FROM record WHERE patient_id=? AND stream=\'prescriptions\' ORDER BY event_date,record_id', (patient,)).fetchall()
    if not 0 < len(raw) <= 150:
        return None
    rows = []
    known = []
    for rid, day, payload in raw:
        try:
            order = json.loads(payload)
        except (TypeError,ValueError):
            return None
        if order.get('resourceType') != 'MedicationRequest':
            return None
        medicine = (order.get('medicationCodeableConcept') or {}).get('text') or (order.get('medicationReference') or {}).get('display')
        directions = order.get('dosageInstruction', [])
        words = ' '.join(sig.get('patientInstruction') or sig.get('text','') for sig in directions)
        terms = order.get('dispenseRequest') or {}
        qty = terms.get('quantity') or {}
        repeats = terms.get('numberOfRepeatsAllowed')
        if repeats is None:
            stated = set(re.findall(r'\brefills?\s*:\s*(\d+)\b', words, re.I))
            if len(stated) == 1:
                repeats = int(stated.pop())
        days, basis = duration(order, directions, qty.get('value'), qty.get('unit'))
        total = days * (1 + repeats) if days is not None and isinstance(repeats,int) and repeats >= 0 else None
        if total is not None and math.isfinite(total) and order.get('status') != 'entered-in-error':
            known.append(f"{medicine or 'Unnamed order'} ({day}) authorizes {total:g} {basis} across the original fill and all authorized repeats.")
        rows.append([day,medicine,order.get('status'),qty.get('value'),qty.get('unit'),repeats,days,total,basis,words,rid])
    text = ('This chart records written orders. It has no dispensing, pickup, claim or payment records. '
            'It cannot establish what you paid, when you started a supply, or which medicines have actually run out. ')
    text += ' '.join(known) + ' ' if known else ''
    text += 'Each order appears below. A missing duration means the chart does not establish a written supply length. As-needed use can extend a supply beyond the duration at maximum use.'
    table = dict(title='Written supply by original order',columns=['Order date','Medicine','Source status','Quantity per fill','Unit','Authorized repeats','Days per fill','Days with all repeats','Calculation basis','Written instructions','Source record'],rows=rows)
    result = chart_series.delivered(question,patient,text,[table],[],'patient_order_supply')
    result['planner_receipt']['source_records'] = [row[-1] for row in rows]
    from ..clinical import answer_release
    answer_release.bind_computation(question,result,'patient_order_supply',[patient])
    return result
