"""Source-bound latest HbA1c worklists and optional internal home-test review."""
from contextlib import closing
import re
import sqlite3

from . import ask_context, safety_data
from .age import age_at
from ..deliverables import answer_context

_SELECTION = re.compile(
    r'(?:please\s+)?(?:find|show|list|identify)\s+(?:me\s+)?(?:all\s+)?(?:the\s+)?patients\s+'
    r'(?:with(?:\s+an?)?|whose(?:\s+latest)?)\s+(?:latest\s+)?(?:hb)?a1c\s+'
    r'(?:(?:is|was)\s+)?(?:greater than|above|over|>)\s*(\d+(?:\.\d+)?)\s*%?', re.I)
_FOLLOW = re.compile(r'(?:\s*[,;.]\s*(?:and\s+)?(?:then\s+)?|\s+(?:and\s+)?then\s+)',re.I)

def request(question):
    match = _SELECTION.match(question.strip())
    if not match or not 0 <= float(match[1]) <= 100:
        return None
    tail = question.strip()[match.end():].strip()
    if not tail.strip('.?! '):
        return float(match[1]), None
    if not _FOLLOW.match(' '+tail) and not _FOLLOW.match(tail):
        return None
    action = re.sub(r'^[,;.\s]*(?:and\s+)?(?:then\s+)?','',tail,flags=re.I)
    if (not re.match(r'(?:simulate|start|launch|spin up|prepare)\b',action,re.I)
            or not re.search(r'\b(?:outreach|reach out)\b',action,re.I)
            or not re.search(r'\b(?:home|house)\b',action,re.I)
            or not re.search(r'\b(?:pcp|primary care)\b',action,re.I)
            or re.search(r'\b(?:only|except|exclude|among|younger|older|pregnan\w*|before|after|without|do not|never)\b',action,re.I)):
        return None
    return float(match[1]), action

_QUERY = """WITH usable AS (
    SELECT m.patient_id, m.record_id, date(m.event_date) AS event_day, m.available_date,
           m.value_canonical AS hba1c_percent, m.result_status
    FROM measurement m
    WHERE m.concept='hba1c'
      AND date(m.event_date)<=:as_of AND date(m.available_date)<=:as_of
      AND m.unit_canonical='%%' AND typeof(m.value_canonical) IN ('real','integer')
      AND m.value_canonical BETWEEN 0 AND 100
      AND (m.result_status IN ('final','corrected') OR m.result_status IS NULL)
      %s
), dated AS (
    SELECT usable.*,
       row_number() OVER (
           PARTITION BY patient_id
           ORDER BY event_day DESC,available_date DESC,record_id DESC
       ) AS latest,
       min(hba1c_percent) OVER (PARTITION BY patient_id,event_day) AS day_min,
       max(hba1c_percent) OVER (PARTITION BY patient_id,event_day) AS day_max
    FROM usable
)
SELECT p.patient_id, d.event_day AS a1c_date, d.record_id AS a1c_record_id,
       d.hba1c_percent, d.result_status, d.day_min, d.day_max,
       p.pcp_clinician_id,p.birth_date,
       CASE WHEN death.patient_id IS NOT NULL THEN 'recorded_deceased'
            WHEN d.patient_id IS NULL THEN 'no_usable_a1c'
            WHEN d.day_min>:threshold THEN 'above'
            WHEN d.day_max<=:threshold THEN 'at_or_below'
            ELSE 'same_day_threshold_conflict' END AS state
FROM patient p
LEFT JOIN dated d ON p.patient_id=d.patient_id AND d.latest=1
LEFT JOIN (SELECT DISTINCT patient_id FROM death WHERE death_date<=:as_of) death ON death.patient_id=p.patient_id
ORDER BY p.patient_id"""


def try_ask(stack, question):
    scope = request(question)
    if scope is None:
        return None
    threshold, action = scope
    source = answer_context.source_identity(stack.path)
    params = {'as_of': source['as_of'], 'threshold':threshold}
    with closing(safety_data.connect(stack.path)) as db:
        db.row_factory = sqlite3.Row
        query = _QUERY % safety_data.usable_measurement_sql(db,'m',point_values=True)
        results = list(db.execute(query,params))
    if source != answer_context.source_identity(stack.path):
        raise ValueError('The warehouse changed while selecting the A1c worklist.')
    rows = []
    for row in results:
        if row['state'] == 'above':
            item = {key:row[key] for key in ('patient_id','a1c_date','a1c_record_id','hba1c_percent',
                                             'result_status','day_min','day_max','pcp_clinician_id')}
            age = age_at(row['birth_date'],source['as_of'])
            rows.append({**item,'eligible_for_adult_demo':type(age) is int and age>=18,
                         'pcp_identified':bool(row['pcp_clinician_id'])})
    states = {state:sum(r['state']==state for r in results) for state in {r['state'] for r in results}}
    ask_context.remember('hba1c_selection', {'as_of':source['as_of'],'threshold':threshold,'source_counts':states})
    return {'question':question,'execution_snapshot':source,'results':[],
            'answer':{'status':'answered','answer_type':'patient_set','count':len(rows),
                      'patient_ids':[r['patient_id'] for r in rows],'table':rows,
                      'headline':f"{len(rows)} patients had a latest usable recorded A1c above {threshold:g}% as of {source['as_of']}.",
                      'limitations':['Selection uses available final, corrected or unspecified-status numeric results. '
                                     'Conflicting same-day results across the threshold and recorded deaths are excluded.',
                                     'The list supports clinical review. Source data alone cannot establish consent or suitability for home testing.'],
                      'source_counts':states,'missing':[],'verification':'observed_source_checks'},
            'planner_receipt':{'route':'native_hba1c_worklist','query':query,'parameters':params},
            'workflow':[{'kind':'simulation','program':'home_a1c','title':'Home A1c and PCP medication review','quote':action,'unresolved':[]}] if action else [],
            'new_paid_api_calls':0,'planning_economics':{'new_api_estimate_usd':0,'known_api_estimate_usd':0,'api_cost_known':True}}
