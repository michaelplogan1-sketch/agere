"""Read the original notes selected by a hospital cohort, event clock and explicit term window."""
import json
import re

from . import bound_evidence, scoped_analytics, store

def explicit_terms(question):
    words = re.search(r'\b(?:such as|the (?:words|terms))\s+([^:;.?!]{2,110}?)\s+(?:in (?:a |the |any )?(?:clinical |hospital )?note|in the (?:\d+)[- ]day)',question,re.I)
    if not words or not re.search(r'\b(?:mention|words?|keywords?|terms?)\b',question,re.I):
        return []
    raw = [p.strip(' ,"“”\'').lower() for p in re.split(r',|\s+(?:or|and)\s+',words[1]) if p.strip(' ,"“”\'')]
    return raw if 1<=len(raw)<=8 and all(re.fullmatch(r'[a-z]+(?:[- ][a-z]+){0,2}',p) for p in raw) else []

def note_window(question):
    m=re.search(r'\b(?:in|within|during) (?:the )?(\d{1,3}) days? (before|after) (?:the |each )?(admission start|admission|discharge)(?: date)?\b',question,re.I)
    if not m or not 0<int(m[1])<=366:
        return None
    return int(m[1]),m[2].lower(),('start_date' if m[3].lower().startswith('admission') else 'end_date')

def hospital_base(question,db):
    text=question.casefold()
    if (not re.search(r'\ball hospitals\b',text) or not re.search(r'\bknown (?:19|20)\d{2} inpatient\b',text)
            or not re.search(r'\b(?:all|including|with) subcodes\b',text)
            or re.search(r'\b(?:attributed|panel|payer|excluding|exclude|survivors?|adults?|children|transfers?)\b|\b(?:wh|whp|syn)-',text)):
        return None
    period=scoped_analytics.calendar_period(question)
    params={}
    diagnosis=scoped_analytics.clinical_codes(question,params)
    if not period or not diagnosis:
        return None
    params.update(start=period[0],end=period[1])
    return 'FROM visit_group WHERE has_inpatient=1 AND discharge_known=1 AND '+diagnosis,params

def collect(question,db):
    terms=explicit_terms(question)
    window=note_window(question)
    if not terms or not window:
        return []
    base=hospital_base(question,db)
    if not base:
        return []
    n,direction,field=window
    where,params=base
    params.update(earliest='-'+str(n)+' days' if direction=='before' else '+1 day',
                  latest='-1 day' if direction=='before' else '+'+str(n)+' days')
    # Strictly before/after excludes day zero. An inclusive or differently scoped request needs its own plan.
    if re.search(r'\bincluding (?:day (?:zero|0)|the (?:admission|discharge) (?:day|date))',question,re.I):
        return []
    cte="""WITH clocks(clock) AS (VALUES ('admission start date'),('discharge date')), base AS (
       SELECT visit_group_id,patient_id,start_date,end_date """+where+"""), episodes AS (
       SELECT c.clock,b.*,b."""+field+""" AS anchor_date FROM clocks c JOIN base b ON
       CASE WHEN c.clock='discharge date' THEN b.end_date ELSE b.start_date END BETWEEN :start AND :end) """
    sql=cte+"""SELECT e.clock,n.record_id,n.patient_id,e.visit_group_id AS index_id,e.anchor_date,
       n.event_date AS note_date,n.available_date FROM episodes e JOIN clinical_note n ON n.patient_id=e.patient_id
       AND n.event_date BETWEEN date(e.anchor_date,:earliest) AND date(e.anchor_date,:latest)
       ORDER BY e.clock,e.visit_group_id,n.event_date,n.record_id"""
    columns,rows=store.run('SELECT * FROM ('+sql+') LIMIT 201',params,db)
    if len(rows)>200:
        return []  # Leave the complete selection to paginated SQL.
    originals=store.texts([row[1] for row in rows],db)
    compiled=re.compile(r'(?<!\w)(?:'+'|'.join(re.escape(t) for t in terms)+r')(?!\w)',re.I)
    # A record shared by adjacent stays gets one text decision, while its patient and date
    # link is retained for each eligible anchor. Store the original selection independently.
    from ..clinical import ask_context
    ask_context.query_result(sql,params,columns,rows,None)
    decisions=[]
    for rid in dict.fromkeys(row[1] for row in rows):
        text=(originals.get(rid) or {}).get('text') or ''
        found=compiled.search(text)
        quote=text[max(0,found.start()-120):min(len(text),found.end()+150)] if found else None
        decisions.append([rid, bool(text.strip()), quote])
    params=dict(params,decisions=json.dumps(decisions))
    detail=sql[len(cte):].split(' ORDER BY ')[0]
    proven=cte+', links AS ('+detail+"""), source_reads AS (
        SELECT json_extract(value,'$[0]') AS rid,json_extract(value,'$[1]') AS readable,
          json_extract(value,'$[2]') AS quote FROM json_each(:decisions)) """
    title=(f'Clinical-note originals {n} days {direction} each indexed '+field.replace('_',' ')+
        '. Note counts use distinct received records. A literal term match does not establish an affirmed symptom or a causal reason. '
        'Terms as requested: '+', '.join(terms)+'. Unreadable originals remain unknown.')
    summary=bound_evidence.packet(db,title,proven+"""SELECT c.clock AS reporting_clock,
        (SELECT count(*) FROM episodes e WHERE e.clock=c.clock) AS index_stays,
        count(DISTINCT l.index_id) AS stays_with_a_note,count(DISTINCT l.record_id) AS notes_in_window,
        count(DISTINCT CASE WHEN s.quote IS NOT NULL THEN l.record_id END) AS notes_mentioning_a_term,
        count(DISTINCT CASE WHEN s.quote IS NOT NULL AND l.available_date<=l.anchor_date THEN l.record_id END) AS matching_notes_available_by_anchor,
        count(DISTINCT CASE WHEN s.readable=0 THEN l.record_id END) AS unreadable_originals
        FROM clocks c LEFT JOIN links l ON l.clock=c.clock LEFT JOIN source_reads s ON s.rid=l.record_id GROUP BY c.clock""",params)
    if not any(item[2] for item in decisions):
        return [summary]
    quotes=bound_evidence.packet(db,'Original wording around the requested terms',proven+"""SELECT DISTINCT l.record_id,l.patient_id,
        l.note_date,l.available_date,s.quote AS source_words FROM links l JOIN source_reads s ON s.rid=l.record_id
        WHERE s.quote IS NOT NULL ORDER BY l.note_date,l.record_id""",params)
    return [summary,quotes]

def result_status(question,db):
    """Partition an eligible episode once, including episodes with no result in the requested window."""
    from . import chart_packets
    text=question.casefold()
    if not ('set aside' in text and 'current' in text and re.search(r'\b(?:unclear|unknown|unverified)\b',text)):
        return []
    target=re.search(r'\bdays?\s+(\d{1,3})\s*(?:-|–|to|through)\s*(\d{1,3})\s+after (?:the |each )?discharge\b',text)
    if not target or int(target[1])>int(target[2]):
        return []
    concepts=chart_packets.measurements(question)
    base=hospital_base(question,db)
    if len(concepts)!=1 or not base or not db.execute("SELECT 1 FROM sqlite_temp_master WHERE name='ask_measurement_result'").fetchone():
        return []
    where,params=base
    params.update(concept=concepts[0],lo='+'+target[1]+' days',hi='+'+target[2]+' days')
    sql="""WITH stays AS (SELECT visit_group_id,patient_id,end_date """+where+""" AND end_date BETWEEN :start AND :end),
        linked AS (SELECT s.visit_group_id,m.record_id,m.unit,
               CASE WHEN m.review_state='current_final' AND typeof(m.value_canonical) IN ('real','integer') THEN 'usable'
                    WHEN m.review_state='current_final' THEN 'non_numeric'
                    ELSE m.review_state END AS observed_status
             FROM stays s JOIN ask_measurement_result m ON s.patient_id=m.patient_id AND m.concept=:concept
             AND m.event_date BETWEEN date(s.end_date,:lo) AND date(s.end_date,:hi)),
        per_stay AS (SELECT s.visit_group_id,count(l.record_id) AS n,count(DISTINCT l.observed_status) AS states,
                    count(CASE WHEN l.observed_status='usable' THEN 1 END) AS usable,
                    min(l.observed_status) AS only_status FROM stays s LEFT JOIN linked l USING(visit_group_id)
                    GROUP BY s.visit_group_id)
        SELECT count(*) AS eligible_discharges,count(CASE WHEN usable>0 THEN 1 END) AS at_least_one_usable,
          count(CASE WHEN n>0 AND states=1 AND only_status='set_aside' THEN 1 END) AS set_aside_only,
          count(CASE WHEN n>0 AND states=1 AND only_status='unverified' THEN 1 END) AS unclear_only,
          count(CASE WHEN n=0 THEN 1 END) AS no_record,
          count(CASE WHEN usable=0 AND n>0 AND (states<>1 OR only_status NOT IN ('set_aside','unverified')) THEN 1 END) AS other_or_mixed,
          (SELECT group_concat(DISTINCT unit) FROM linked) AS recorded_units FROM per_stay"""
    return [bound_evidence.packet(db,'Known inpatient discharges across all hospitals in the specified principal-code '
        'cohort. The requested measurement window uses discharge date. Absent status alone does not prove exclusion. '
        'Each stay counts once. Mixed unusable states are listed separately.',sql,params)]
