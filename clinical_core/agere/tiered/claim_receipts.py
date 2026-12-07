"""Count the same service-date population at separate claim availability cutoffs."""
from contextlib import closing
from datetime import date
import re

from ..clinical import answer_release, healthcare_learning
from . import primary_findings, store

DAY = r'\d{4}-\d{2}-\d{2}'
PAYER = re.compile(r'\bWH-PAYER-[A-Z0-9-]+\b', re.I)
SERVICE = re.compile(rf'\bservice dates?\s+(?:from\s+|between\s+)?({DAY})\s+(?:through|to|and)\s+({DAY})\b', re.I)
AS_OF = re.compile(rf'\b(?:as of|available by|received by|visible by|by)\s+({DAY})(?:\s+and\s+({DAY}))?\b', re.I)
COUNTS = re.compile(r'\b(?:how many|counts?|compare)\b', re.I)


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
