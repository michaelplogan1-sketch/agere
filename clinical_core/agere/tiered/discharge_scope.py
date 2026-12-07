"""Bind an explicitly defined hospital discharge population before joining its outcomes."""
from dataclasses import dataclass
from datetime import date
import json
import re
import sqlite3



@dataclass(frozen=True)
class DischargeScope:
    sql: str
    counts: dict
    check_all: bool

    def prompt(self):
        return ("The original question defines this base discharge population. Code has counted distinct "
                "index visit groups before any outcome joins. These counts describe the base; apply any "
                "additional subgroup restrictions separately. Count index visits with an event once even "
                "if several events match. Keep earlier history available beyond the index date range. "
                "Use the index SQL as a CTE when it fits. "
                + json.dumps({'index_sql': self.sql, 'index_discharges_by_year': self.counts}))

    def mismatch(self, columns, rows):
        if not self.check_all or not rows:
            return None
        names = [str(c).lower().replace(' ', '_') for c in columns]
        labels = {'index_denominator', 'overall_index_denominator', 'eligible_discharges',
                  'eligible_discharge_count', 'eligible_index_discharges', 'index_stays', 'index_discharges', 'total_index_discharges'}
        denominators = [(i,n) for i,n in enumerate(names) if n in labels]
        if not denominators:
            return None
        year = next((i for i, n in enumerate(names) if n in ('year', 'discharge_year', 'index_year')), None)
        if year is None and len(rows) != 1:
            return None
        for row in rows:
            expected = sum(self.counts.values()) if year is None else self.counts.get(str(row[year]))
            for index, name in denominators:
                if expected is not None and row[index] != expected:
                    return (f"The column {name} gives {row[index]} but code counted {expected} eligible discharges for "
                            + ('the full window' if year is None else str(row[year]))
                            + ". Eligible discharges include those without the outcome. Express the requested "
                              "number with the event as a count of distinct index visits satisfying EXISTS. "
                              "An event count may differ when one index visit has several qualifying matches.")
        return None


def from_question(question, db):
    # Bind only positively identified intervals on the discharge date. Do not infer an index
    # date from a general calendar interval, a readmission interval or an admission date.
    text = ' '.join(question.split())
    if not (re.search(r'\binpatient visit groups?\b', text, re.I)
            and re.search(r'\ball hospitals\b', text, re.I)):
        return None
    dates = re.findall(r'\bknown discharges?\s+(?:from|between)\s+(\d{4}-\d{2}-\d{2})\s+(?:through|to|and)\s+(\d{4}-\d{2}-\d{2})', text, re.I)
    code_pattern = r'[A-TV-Z][0-9][A-Z0-9](?:\.[A-Z0-9]{1,4})?'
    matches = re.findall(r'\bprincipal\s+(?:(?:diagnos(?:is|es)|ICD-?10|codes?)\s+)*(' + code_pattern
                         + r'(?:\s*(?:,\s*(?:or\s+)?|\bor\s+)' + code_pattern + r')*)\b', text, re.I)
    if len(dates) != 1 or len(matches) != 1:
        return None
    try:
        begin, end = (date.fromisoformat(v) for v in dates[0])
    except ValueError:
        return None
    if begin > end:
        return None
    codes = re.findall(code_pattern, matches[0].upper())
    if not codes:
        return None
    with_children = bool(re.search(r'\b(?:including|with)\s+(?:ICD-?10\s+)?subcodes\b', text, re.I))
    norm = "upper(replace(trim(principal_icd10),'.',''))"
    # Values inserted below are canonical ISO dates and allow-listed ICD tokens.
    diagnosis = ' OR '.join((norm+" LIKE '"+code.replace('.','')+"%'") if with_children
                            else (norm+"='"+code.replace('.','')+"'") for code in codes)
    sql = ("SELECT visit_group_id, patient_id, start_date, end_date, disposition, organization_id "
           "FROM visit_group WHERE has_inpatient=1 AND discharge_known=1 "
           f"AND end_date BETWEEN '{begin}' AND '{end}' AND ({diagnosis})")
    totals = ("SELECT substr(end_date,1,4), count(DISTINCT visit_group_id) FROM (" + sql
              + ") GROUP BY substr(end_date,1,4)")
    # Only compare explicit full-denominator requests. The base is useful as context
    # even when the question asks for a rate inside a narrower cohort.
    full = bool(re.search(r'\boverall index denominator\b|\beligible discharge count\b', text, re.I))
    subgroup = re.search(r'\b(?:stratify|stratified|by (?:site|facility|hospital|payer|disposition)|discharged to|eligible (?:only|if))\b', text, re.I)
    if not full or subgroup:
        return None
    try:
        counts = dict(db.execute(totals))
    except sqlite3.OperationalError:
        return None
    return DischargeScope(sql, counts, True)
