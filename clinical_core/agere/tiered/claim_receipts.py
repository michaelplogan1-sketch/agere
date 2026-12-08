"""Count the same service-date population at separate claim availability cutoffs."""
from contextlib import closing
from datetime import date
import re
import sqlite3

from ..clinical import answer_release, ask_context, healthcare_learning, patient_ids
from . import bound_evidence, primary_findings, scoped_analytics, store

DAY = r'\d{4}-\d{2}-\d{2}'
PAYER = re.compile(r'\bWH-PAYER-[A-Z0-9-]+\b', re.I)
CLAIM_ID = re.compile(r'\b(?:WHN|WHL|WHX)-CLM-[a-z0-9]+\b', re.I)
HEADER_DAY = re.compile(rf'\bservice (?:start(?: date)?|date) (?:on |of )?({DAY})\b', re.I)
HEADER_TYPE = re.compile(r'\bclaim type\b', re.I)
HEADER_DIAGNOSIS = re.compile(r'\bprincipal diagnosis(?: code)?\b', re.I)
SERVICE = re.compile(rf'\bservice dates?\s+(?:from\s+|between\s+)?({DAY})\s+(?:through|to|and)\s+({DAY})\b', re.I)
AS_OF = re.compile(rf'\b(?:as of|available by|received by|visible by|by)\s+({DAY})(?:\s+and\s+({DAY}))?\b', re.I)
COUNTS = re.compile(r'\b(?:how many|counts?|compare)\b', re.I)
FILE_CUTOFF = re.compile(rf'\b(?:file |feed |extract |availability |receipt )?cutoffs?(?: dates?)?(?: of| on| is| are|:)?\s+({DAY})(?:\s+and\s+({DAY}))?\b', re.I)
FILE_WORDS = re.compile(r'\b(?:files?|feeds?|extracts?|cutoffs?|freeze|snapshots?|as of|available by|received by|visible by)\b', re.I)
TWO_FILES = re.compile(r'\b(?:both|two|each|first and second|earlier and later)\s+(?:(?:claims?|availability|file|feed|extract)\s+)?(?:files?|extracts?|feeds?|cutoffs?|snapshots?)\b', re.I)
FILE_MONTHS = re.compile(rf'\b(?:{bound_evidence.MONTH})(?:\s+\d{{4}})?\s+(?:and|versus|vs)\s+(?:{bound_evidence.MONTH})(?:\s+\d{{4}})?\s+(?:claims?\s+)?(?:files?|feeds?|extracts?|snapshots?)\b',re.I)
SERVICE_PERIOD = re.compile(rf'\bservice(?:s| dates?| starts?| window| period)?\s+(?:(?:starting|starts|from|during|in)\s+)*'
                            rf'((?:{bound_evidence.MONTH})(?:\s+(?:19|20)\d{{2}})?\s+(?:through|to|and)\s+(?:{bound_evidence.MONTH})\s+(?:19|20)\d{{2}}|'
                            rf'(?:{bound_evidence.MONTH})\s+(?:19|20)\d{{2}}\b(?!\s+(?:through|to)\s+(?:{bound_evidence.MONTH})))',re.I)
SERVICE_RANGE = re.compile(rf'\bservice(?:s| dates?| starts?| window| period)?\s+(?:(?:starting|starts|from|between)\s+)*({DAY})\s+(?:through|to|and)\s+({DAY})\b',re.I)
EVIDENCE_QUESTION = re.compile(r'\b(?:can|could|does|do|would|is|are)\b[^?.;]{0,130}\b(?:prove|show|establish|mean|confirm|infer|conclude|rule out|evidence)\b', re.I)
CARE_ABSENCE = re.compile(r'\b(?:no (?:care|visits?|services?|encounters?)|zero\b[^?.;]{0,64}\b(?:care|visits?|had a visit|services?|encounters?)|(?:did not|never) (?:get|receive|have|occur)|(?:without|missing|absen\w*|outside)\b[^?.;]{0,67}\b(?:care|visits?|services?|encounters?))\b', re.I)
SCOPE_WORDS = ('medical claim claims ids identifiers distinct unique difference members patients people service services dates '
    'date window range period starts starting count counts compare comparisons provide report calculate return total totals '
    'same fixed both two first second early earlier later each separate cutoff cutoffs file files feed feeds extract extracts '
    'snapshot snapshots freeze through supplied using use choose whichever counted should need specify comparing '
    'comparison month months available availability visible received receipt include appears included recorded data year '
    'enter clear missing intended indicate kind different still complete versus vs used member patient person')


def _clocks(question):
    literal = SERVICE_RANGE.findall(question)
    calendar = [scoped_analytics.calendar_period(match) for match in SERVICE_PERIOD.findall(question)]
    periods = list(dict.fromkeys([*literal,*(period for period in calendar if period)]))
    cutoffs = sorted({day for pattern in (AS_OF, FILE_CUTOFF) for pair in pattern.findall(question) for day in pair if day})
    return periods, cutoffs


def named_header(question):
    """Read the originally received type and diagnosis from a uniquely bound claim header."""
    people = {match.group(0) for match in patient_ids.NAMED_FORMAT.finditer(question)}
    claims = set(CLAIM_ID.findall(question))
    payers = set(PAYER.findall(question))
    days = set(HEADER_DAY.findall(question))
    requested = [(key, name) for pattern,key,name in (
        (HEADER_TYPE,'claim_type','Recorded claim type'),
        (HEADER_DIAGNOSIS,'principal_diagnosis','Received principal diagnosis code'),
    ) if pattern.search(question)]
    if not requested or any(len(values)!=1 for values in (people,claims,payers,days)):
        return None
    wording = question
    for value in (*people,*claims,*payers,*days):
        wording = wording.replace(value,'')
    if re.search(r'\d',wording) or not primary_findings.covers(wording,
            'give find look up read list return fetch tell identify received claim claims header payer service '
            'start date recorded type principal diagnosis code exact original cite citation record filed'):
        return None
    patient, claim, payer, day = (next(iter(values)) for values in (people,claims,payers,days))
    sql = """SELECT record_id,event_date,available_date,
               json_extract(payload,'$.claim_type') AS claim_type,
               json_extract(payload,'$.principal_diagnosis') AS principal_diagnosis
             FROM record WHERE patient_id=:patient AND stream='payer_medical_claims'
               AND json_extract(payload,'$.payer_claim_id')=:claim
               AND json_extract(payload,'$.payer_id')=:payer
               AND json_extract(payload,'$.service_from')=:day LIMIT 2"""
    params = {'patient':patient,'claim':claim,'payer':payer,'day':day}
    route = 'original_claim_header'
    if ask_context.bind_execution_scope(route,patient=patient,payer=payer,service_date=day):
        return None
    try:
        with closing(store.connect(cohort=[patient])) as db:
            rows = primary_findings.read(db,sql,params,[patient])
    except sqlite3.OperationalError:
        return None
    method = 'Read the requested fields from the original received claim header for this patient, payer and service date.'
    if len(rows)!=1:
        reason = ('The scope matched multiple received headers. A record ID or version is needed.' if rows else
                  'The received claim header could not be located with the requested patient, payer and service date.')
        return primary_findings.deliver(question,[patient],route,{},None,reason,[],method,unmet=[reason])
    rid, recorded, available, claim_type, diagnosis = rows[0]
    fields = {'claim_type':claim_type,'principal_diagnosis':diagnosis}
    lines,sources,findings,table_rows = [],[],[],[]
    for number,(key,name) in enumerate(requested,1):
        value = fields[key]
        fact = f'{name}: {value}.' if value else f'{name} was blank in the received claim header.'
        lines.append(f'{fact} [{number}]')
        sources.append({'number':number,'record_id':rid,'source_id':rid,'date':recorded,
                        'title':'Received claim header','field':key,'excerpt':str(value or '')})
        findings.append({'finding':fact,'citations':[number]})
        table_rows.append((rid,claim,name,value,available))
    result=primary_findings.deliver(question,[patient],route,{},None,' '.join(lines),
        [primary_findings.table('Original received claim header',
          ('Record ID','Payer claim ID','Field','Value','Available date'),table_rows)],method)
    result['answer']['sources']=[rid]
    result['record_citations']={'sources':sources,'findings':findings}
    return result


def source_limit(question):
    """Resolve a request about the evidentiary limit, before running a count or calling a provider."""
    words = PAYER.sub('',question)
    if not (re.search(r'\bclaims?\b',words,re.I) and EVIDENCE_QUESTION.search(words) and CARE_ABSENCE.search(words)
            and primary_findings.covers(words, SCOPE_WORDS + ' can could would does show establish eligible eligibility '
                'prove proves infer conclude mean conclusively confirm rule out evidence absence missing omit omits omitted '
                'lack lacking gaps incomplete outside later still rows row absent no not never nobody zero occurring '
                'happen happened occurred get receive care visit visits service services encounters encounter real actually '
                'received delivered observed explain relevant enough only alone without confidence unreported independently '
                'bill billed submitted claims silence truly tell happened none exactly everyone some before after arrived verify')
            and not re.search(r'\b(?:count|compare|list|calculate|identify|estimate)\b',words,re.I)):
        return None
    text = ('Received claims alone cannot establish that no care or visits occurred. '
            'A claim may arrive later, be billed elsewhere, or never appear in this feed. '
            'To establish whether care occurred, use independently documented encounters or service records with known coverage.')
    method = 'Applied the reviewed distinction between care delivery and claims availability.'
    result = primary_findings.deliver(question,None,'claims_evidence_limit',{},None,text,[],method)
    healthcare_learning.record_application(result,'research-cclf-runout',method)
    answer_release.bind_computation(question,result,'claims_evidence_limit')
    return result


def missing_scope(stack, question):
    from . import app

    payers = set(PAYER.findall(question.upper()))
    wording = PAYER.sub('',question)
    if not (len(payers) == 1 and FILE_WORDS.search(wording) and COUNTS.search(wording)
            and re.search(r'\bclaims?\b',wording,re.I)
            and primary_findings.covers(wording,SCOPE_WORDS)):
        return None
    periods, cutoffs = _clocks(question)
    required_cutoffs = 2 if TWO_FILES.search(wording) or FILE_MONTHS.search(wording) else 1
    missing_service = len(periods) != 1
    missing_cutoffs = not required_cutoffs <= len(cutoffs) <= 2
    if not (missing_service or missing_cutoffs):
        return None
    # Unknown timestamps with a third meaning (for instance first submission in June) cannot
    # be erased by treating this as the simple service-and-availability count on reply.
    labelled = {day for pair in periods for day in pair} | set(cutoffs)
    residual = set(re.findall(DAY,wording)) - labelled
    known_cutoffs = cutoffs if len(cutoffs) <= 2 else []
    target = ('other claims file cutoff date' if required_cutoffs == 2 and len(known_cutoffs) == 1 else
              'claims file cutoff dates' if required_cutoffs == 2 else 'claims file cutoff date')
    parts = ([target] if missing_cutoffs else []) + (['service start and end dates'] if missing_service else [])
    ask = 'Which ' + ' and '.join(parts) + ' should I use?'
    reason = 'The service-date window defines the population. The file cutoff defines which claims were available.'
    if not app._interactive(stack):
        return primary_findings.deliver(question,None,'claims_scope_required',{},None,ask,[],reason,unmet=[reason])
    context = {'payer':payers.pop(),'service':periods[0] if not missing_service else None,
               'cutoffs':known_cutoffs,'cutoffs_needed':required_cutoffs,
               'simple_receipt_count':not residual and not re.search(r'\b(?:receipt|received|available|visible)\s+(?:in|during|from)\b',wording,re.I)}
    result = app._clarify(stack,question,'reading',ask,reason,[],context=context)
    result['clarification_checkpoint']['tiered']['kind'] = 'claims_receipt_scope'
    return result


def resume_scope(question, context, text):
    from . import app

    periods, cutoffs = _clocks(text)
    service = context['service'] or (periods[0] if len(periods) == 1 else None)
    original_cutoffs = set(context['cutoffs'])
    reply_cutoffs = set(cutoffs)
    cutoffs = sorted(original_cutoffs | reply_cutoffs)
    labelled = {day for pair in periods for day in pair} | reply_cutoffs
    if (not context['simple_receipt_count'] or not service or not context['cutoffs_needed'] <= len(cutoffs) <= 2
            or (periods and (len(periods) != 1 or list(periods[0]) != list(service)))
            or (len(original_cutoffs) >= context['cutoffs_needed'] and reply_cutoffs - original_cutoffs)
            or set(re.findall(DAY,text)) - labelled or PAYER.search(text)
            or not primary_findings.covers(text,SCOPE_WORDS)):
        return app._not_answered(question,'Restate the complete claims question with explicit service dates and file cutoff dates.')
    start, end = service
    payer = context['payer']
    command = (f'Count distinct medical claims and distinct patients for {payer} for service dates '
               f'{start} through {end}, as of {" and ".join(cutoffs)}.')
    result = answer(command)
    if result is None:
        return app._not_answered(question,'The supplied dates or payer do not bind to a supported claims comparison in the received data.')
    result['question'] = question
    answer_release.bind_computation(question,result,'population_claim_receipts')
    return result


def answer(question):
    payers = set(PAYER.findall(question.upper()))
    periods = set(SERVICE.findall(question))
    cutoffs = sorted({day for pair in AS_OF.findall(question) for day in pair if day})
    if not (len(payers) == len(periods) == 1 and 1 <= len(cutoffs) <= 2 and COUNTS.search(question)
            and re.search(r'\bmedical claims?\b', question, re.I)
            and re.search(r'\b(?:patients|people|members)\b', question, re.I)):
        return None
    payer, = payers
    (start, end), = periods
    expected = {start, end, *cutoffs}
    if set(re.findall(DAY, question)) != expected:
        return None
    try:
        if any(date.fromisoformat(value).isoformat() != value for value in expected) or not start <= end <= cutoffs[0]:
            return None
    except ValueError:
        return None
    operands = PAYER.sub('', re.sub(DAY, '', question))
    if re.search(r'\d', operands) or not primary_findings.covers(operands,
            'medical claims claim distinct unique members visible service date dates compare received recorded '
            'counts count report appear present late arrivals explain receipt evidence cutoff cutoffs covered healthcare '
            'care nobody zero prove proves mean means fewer difference available availability receipts record records '
            'include listed denominator separately total totals earlier later lower higher changed arriving arrived'):
        return None
    args = {'payer': payer, 'start': start, 'end': end, 'cutoff0': cutoffs[0],
            'cutoff1': cutoffs[1] if len(cutoffs) == 2 else None}
    query = """WITH cutoffs(day) AS (SELECT :cutoff0 UNION ALL SELECT :cutoff1 WHERE :cutoff1 IS NOT NULL),
      received AS (SELECT payer_claim_id, patient_id, first_available_date FROM payer_claim
        WHERE payer_id=:payer AND service_from BETWEEN :start AND :end)
      SELECT day, count(DISTINCT CASE WHEN first_available_date <= day THEN payer_claim_id END),
                  count(DISTINCT CASE WHEN first_available_date <= day THEN patient_id END),
                  count(CASE WHEN first_available_date > day THEN 1 END),
                  count(CASE WHEN first_available_date IS NULL THEN payer_claim_id END)
      FROM cutoffs LEFT JOIN received ON 1=1
      GROUP BY day ORDER BY day"""
    with closing(store.connect()) as db:
        columns = {row[1] for row in db.execute('PRAGMA table_info(payer_claim)')}
        if (not {'payer_claim_id', 'patient_id', 'payer_id', 'service_from', 'first_available_date'} <= columns
                or cutoffs[-1] > store.as_of(db)
                or not db.execute('SELECT 1 FROM payer_claim WHERE payer_id=? LIMIT 1', (payer,)).fetchone()):
            return None
        rows = primary_findings.read(db, query, args)
    counts = ' '.join(f'As of {day}, {claims} distinct received medical claim IDs covered {people} distinct patients.'
                       for day, claims, people, _, _ in rows)
    text = (f'{payer}, service dates {start} through {end}. {counts} '
            'The service window stayed fixed. Each count uses the records available by its cutoff. '
            'A zero or lower count measures received evidence and does not show that no care occurred.')
    operation = 'population_claim_receipts'
    result = primary_findings.deliver(question, None, operation, {}, None, text,
        [primary_findings.table('Medical claims by availability cutoff', ('Availability cutoff', 'Distinct claim IDs received',
            'Distinct patients with a received claim', 'Claim rows first received after cutoff', 'Claim rows with unknown receipt date'), rows)],
        'Counted unique claim IDs and patients for the same service window using the received first-availability date.')
    healthcare_learning.record_application(result, 'research-cclf-runout',
        'Applied the distinction between service time and feed availability. This calculation uses the local first-availability field.')
    answer_release.bind_computation(question, result, operation)
    return result
