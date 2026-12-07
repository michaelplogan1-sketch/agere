"""Deterministic evidence and status counts for explicitly scoped received reviews."""
import re

from . import primary_findings
from .care_review_intake import DISCIPLINES
from .structured_workflows import Workflow, period


DISCIPLINE = '|'.join(sorted(DISCIPLINES, key=len, reverse=True))
SCOPE = (r'(?P<discipline>'+DISCIPLINE+r') (?P<topic>[a-z][a-z0-9-]{1,39}) reviews at '
         r'(?P<site>[a-z][a-z0-9-]{1,39}) from 20\d{2}-\d{2}-\d{2} through 20\d{2}-\d{2}-\d{2}')
DETAIL = re.compile(r'(?:for|in) '+SCOPE+r', (?:list|show) the latest received version per review with '
                    r'status, finding code, and exact record id(?:s)?\. keep all records tied for latest\.?')
COUNT = re.compile(r'(?:for|in) '+SCOPE+r', count reviews by latest received status including zero groups\. '
                   r'show confirmed, deferred, not documented, and multiple latest records\.?')
REVIEW_TOPIC = re.compile(r'\b(?P<discipline>'+DISCIPLINE+r') (?P<topic>[a-z][a-z0-9]*(?:-[a-z0-9]+)+) (?:(?:received|recorded) )?reviews?\b')
NAMED_SITE = re.compile(r'\bsite-[a-z0-9]+(?:-[a-z0-9]+)*\b')
CURRENT_REVIEW = re.compile(r'\b(?:latest|most recent|newest) (?:received |recorded )?(?:revision|version)s?\b')
EXACT_RECORD = re.compile(r'\b(?:exact|original) (?:original )?(?:source )?record ids?\b')
TIE_GROUP = re.compile(r'\bmultiple latest records\b|\btied latest records\b[^.]{0,60}\b(?:separate|distinct) group\b')
REVIEW_WORDS = ('need want tell use using return display breakdown count counts group groups grouped zero zeros newest latest most recent version versions revision '
                'received recorded review reviews site dates date event source snapshot status statuses code finding '
                'exact original record records id ids row rows keep preserve retained tied ties separate distinct '
                'multiple confirmed deferred not documented even when including include')

LATEST = """WITH ranked AS (
             SELECT review_id,patient_id,event_date,status,finding_code,record_id,
                    dense_rank() OVER (PARTITION BY review_id,event_date,patient_id ORDER BY revision DESC) AS version_rank
             FROM received_care_review WHERE site=:site AND discipline=:discipline AND topic=:topic
              AND event_date BETWEEN :start AND :end
              AND available_date<=(SELECT value FROM meta WHERE key='as_of')
          ), latest AS (SELECT * FROM ranked WHERE version_rank=1)"""
DETAIL_SQL = LATEST + """ SELECT review_id,event_date,status,finding_code,record_id
                        FROM latest ORDER BY event_date,review_id,record_id"""
COUNT_SQL = LATEST + """, outcomes AS (
              SELECT CASE WHEN count(*)>1 THEN 'multiple latest records' ELSE min(status) END status
              FROM latest GROUP BY review_id,event_date,patient_id
            ), wanted(status) AS (VALUES ('confirmed'),('deferred'),('not documented'),('multiple latest records'))
            SELECT w.status,count(o.status) AS reviews FROM wanted w LEFT JOIN outcomes o USING(status)
            WHERE EXISTS (SELECT 1 FROM received_care_review WHERE site=:site AND discipline=:discipline AND topic=:topic
                          AND available_date<=(SELECT value FROM meta WHERE key='as_of'))
            GROUP BY w.status ORDER BY w.status"""


def source_ids(columns, rows):
    """Expose the original-record foreign keys emitted by the reviewed detail query."""
    index = columns.index('record_id')
    return list(dict.fromkeys(row[index] for row in rows))


def compile_review(question):
    text = ' '.join(question.split())
    window = period(text)
    if window is None:
        return None
    detail = DETAIL.fullmatch(text)
    match = detail or COUNT.fullmatch(text)
    if match is not None:
        discipline, topic, site = match['discipline'], match['topic'], match['site']
    else:
        phrasing = review_scope(text)
        if phrasing is None:
            return None
        discipline, topic, site, detail = phrasing
    params = dict(discipline=discipline, topic=topic.upper(), site=site.upper(),
                  start=window[0], end=window[1])
    if detail:
        return Workflow('received_care_review_records', DETAIL_SQL, params, ('record_id',), ('finding_code',))
    return Workflow('received_care_review_status_counts', COUNT_SQL, params, ('status',))


def review_scope(text):
    topics = list(REVIEW_TOPIC.finditer(text))
    sites = list(dict.fromkeys(NAMED_SITE.findall(text)))
    if len(topics)!=1 or len(sites)!=1 or not CURRENT_REVIEW.search(text):
        return None
    topic = topics[0]
    wording = NAMED_SITE.sub('',text[:topic.start()]+text[topic.end():])
    if not primary_findings.covers(wording,REVIEW_WORDS) or not re.search(r'\bti(?:ed|es)\b',text):
        return None
    detail = bool(EXACT_RECORD.search(text) and 'finding code' in text and 'status' in text)
    counts = (bool(re.search(r'\b(?:how many|count|breakdown)\b',text)) and
              all(phrase in text for phrase in ('confirmed','deferred','not documented')) and bool(TIE_GROUP.search(text)))
    if detail==counts:
        return None
    return topic['discipline'],topic['topic'],sites[0],detail
