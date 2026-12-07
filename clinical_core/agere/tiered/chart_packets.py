"""Small source-backed evidence packets for the authenticated single-chart route."""
import json
import os
import re
import sqlite3
from . import store
from ..clinical import system_one

def measurements(question):
    """Resolve named measurements using the clinical compiler's vocabulary, longest alias first."""
    from ..clinical.local_compiler import MEASUREMENT_ALIAS_ORDER
    remaining = question.casefold()
    found = []
    for concept, aliases in MEASUREMENT_ALIAS_ORDER:
        pattern = r'(?<!\w)' + re.escape(aliases[0]) + r'(?!\w)'
        remaining, n = re.subn(pattern, ' ', remaining)
        if n and concept not in found:
            found.append(concept)
    return found

def scan_locator(question):
    """Match a cited document by title and a single date within the selected chart."""
    dates = set(re.findall(r'\b\d{4}-\d{2}-\d{2}\b', question))
    titles = re.findall(r'["“]([^"”]{2,180})["”]', question)
    if len(titles) == len(dates) == 1 and re.search(r'\b(?:document|fax|scan|letter)\b', question, re.I):
        return titles[0].strip(), dates.pop()
    return None

def kind(question):
    q=question.lower()
    if 'adt' in q and 'discharge' in q and 'appointment' in q and re.search(r'\bfirst\b',q):
        return 'post-discharge appointment'
    if scan_locator(question):
        return 'cited document'
    if re.search(r'\bproblem[- ]list\b', q):
        return 'problem list'
    if re.search(r'\bmedication[- ]list\b', q):
        return 'medication list'
    if 'pharmacy' in q and re.search(r'reject|denied|reversed', q):
        return 'pharmacy transactions'
    if re.search(r'\bfills?\b', q) and measurements(q):
        return 'fill and measurements'
    if re.search(r'\bprescription|\border(?:ed|s)?\b', q) and re.search(r'\blink(?:ed|age)?\b', q) and 'fill' in q and not re.search(r'unfilled|no linked fill', q):
        return 'order and linked fills'
    if re.search(r'\bprescri(?:bed|ption)|\border(?:ed|s)?\b',q) and re.search(r'\bpick(?:ed)? (?:it |them )?up\b|\bpickup\b|\bdispensed\b',q):
        return 'prescription fill status'
    if re.search(r'\ballerg(?:y|ies|ic)\b', q) and 'reaction' in q:
        return 'allergy'
    if re.search(r'\bappointment\b', q) and re.search(r'no.show|missed', q):
        return 'appointment'
    if re.search(r'ejection fraction|\blvef\b',q) and re.search(r'document|report|notes?',q):
        return 'numeric finding'
    if (re.search(r'\bquote\b|verbatim',q) and re.search(r'\b(?:note|report)\b',q)
            and len(set(re.findall(r'\b\d{4}-\d{2}-\d{2}\b',q)))==1):
        return 'dated quotation'
    if (not re.search(r'\b(?:notes?|claims?|prescriptions?|medications?|appointments?|admissions?|discharges?)\b|document text|verbatim', q)
            and measurements(q)):
        return 'measurement records'
    if re.search(r'\b(?:latest|last|most recent\w*)\b',q):
        if re.search(r'vaccin|immuniz',q):
            return 'immunization'
        if 'fill' in q and 'prescri' in q and re.search(r'unfilled|no linked fill|never linked|no fill',q):
            return 'unfilled order'
        if 'fill' in q and re.search(r'reconcil|days suppl',q) and not re.search(r'return|revers|reject',q):
            return 'dispensing'
        if re.search(r'positive social screen|positive social need',q):
            return 'social screen'
    return None

def prepare(question,db,patient,steps,*,source=None):
    """Only server-owned scalar fields leave the record store. Every query binds the chart patient."""
    which=source or kind(question)
    params={'person':patient}
    if which == 'fill and measurements':
        return (prepare(question,db,patient,steps,source='class fills')
                + prepare(question,db,patient,steps,source='measurement records'))
    if which == 'post-discharge appointment':
        bounds = re.search(r'days?\s+(\d{1,3})\s*(?:through|to|[-–—])\s*(\d{1,3})',question,re.I)
        if not bounds or int(bounds[1]) > int(bounds[2]) or 'inpatient' not in question.lower():
            return []
        params.update(first='+'+bounds[1]+' days',last='+'+bounds[2]+' days')
        sql = """WITH idx AS (SELECT discharge_date,visit_number FROM adt_visit WHERE patient_id=:person
                    AND final_patient_class='I' AND discharge_known=1 AND discharge_date IS NOT NULL
                    ORDER BY discharge_date DESC,visit_number DESC LIMIT 1)
                 SELECT i.discharge_date,a.scheduled_date,a.outcome,a.final_status,a.appointment_id,i.visit_number
                 FROM idx i LEFT JOIN appointment a ON a.patient_id=:person AND
                   a.scheduled_date BETWEEN date(i.discharge_date,:first) AND date(i.discharge_date,:last)
                 ORDER BY a.scheduled_date,a.appointment_id LIMIT 1"""
    elif which == 'class fills':
        from ..clinical.request_language import DRUG_ALIASES
        normalized=question.casefold().replace('-',' ')
        classes=sorted({tag for word,tags in DRUG_ALIASES.items()
                        if re.search(r'(?<!\w)'+re.escape(word)+r'(?!\w)',normalized) for tag in tags})
        sql="""SELECT fill_id,record_id,drug_name,drug_class,fill_date,days_supply FROM fill WHERE patient_id=:person"""
        if classes:
            names=[]
            for i,tag in enumerate(classes):
                key='drugclass'+str(i);params[key]=tag;names.append(':'+key)
            sql+=' AND drug_class IN ('+','.join(names)+')'
        sql+=' ORDER BY fill_date DESC,fill_id DESC'
    elif which == 'cited document':
        title, day = scan_locator(question)
        params.update(title=title, day=day)
        sql = """SELECT record_id, document_title, event_date, readable, unreadable_reason,
                        file_status, has_text_layer, text_chars
                 FROM scanned_document WHERE patient_id=:person AND event_date=:day
                 AND trim(document_title)=:title COLLATE NOCASE ORDER BY record_id"""
    elif which == 'problem list':
        sql = """SELECT record_id, icd10, label, clinical_status, first_recorded, last_confirmed,
                        onset_date, resolved_date, last_supporting_evidence
                 FROM problem_list_entry WHERE patient_id=:person ORDER BY last_supporting_evidence DESC,record_id DESC"""
    elif which == 'medication list':
        sql = """SELECT record_id, name, list_status, last_listed, last_fill_date,
                        days_since_fill, discrepancy FROM medication_list_entry
                 WHERE patient_id=:person ORDER BY last_listed DESC,name"""
    elif which == 'pharmacy transactions':
        sql = """SELECT record_id,event_date,drug_name,status,reject_code,reject_reason
                 FROM pharmacy_claim_event WHERE patient_id=:person
                 AND (reject_code IS NOT NULL OR reject_reason IS NOT NULL OR status IN ('rejected','denied','reversed'))
                 ORDER BY event_date DESC,record_id DESC"""
    elif which == 'order and linked fills':
        # The order and fill must both belong to this chart. Raw document text is never selected.
        sql = """SELECT o.record_id AS order_id, o.ordered_date, o.drug_name,
                        COUNT(DISTINCT f.record_id) AS linked_fill_records,
                        MIN(CASE WHEN f.record_id IS NOT NULL THEN l.fill_date END) AS first_linked_fill_date
                 FROM prescription o LEFT JOIN prescription_fill l ON l.order_record_id=o.record_id
                 LEFT JOIN record f ON f.record_id=l.fill_record_id AND f.patient_id=o.patient_id
                 WHERE o.patient_id=:person GROUP BY o.record_id,o.ordered_date,o.drug_name
                 ORDER BY o.ordered_date DESC,o.record_id DESC"""
    elif which == 'prescription fill status':
        sql="""SELECT o.record_id,o.ordered_date,o.drug_name,o.fill_status,o.fills_received,o.first_fill_date,o.last_fill_date,
                      json_extract(r.payload,'$.route') AS recorded_route,
                      json_extract(r.payload,'$.frequency') AS recorded_frequency,
                      json_extract(r.payload,'$.sig') AS recorded_directions
               FROM prescription o LEFT JOIN record r ON r.record_id=o.record_id AND r.patient_id=o.patient_id
               WHERE o.patient_id=:person ORDER BY o.ordered_date DESC,o.record_id"""
    elif which == 'measurement records':
        # Keep exact dates, status, exclusions and units. The writer can establish absence
        # only when the complete projected history fits; larger charts use scoped SQL.
        concepts = measurements(question)
        names = []
        for idx, concept in enumerate(concepts):
            key = 'analyte' + str(idx)
            params[key] = concept
            names.append(':' + key)
        available = {row[1] for row in db.execute('PRAGMA table_info(measurement)')}
        qualifiers = [field for field in ('value_text','value_censor','reference_range','abnormal_flag') if field in available]
        columns = ','.join(['record_id','concept','name','event_date','result_status','result_current',
                            'value','unit','excluded_reason',*qualifiers])
        sql = 'SELECT '+columns+' FROM measurement WHERE patient_id=:person AND concept IN ('+','.join(names)+')'
        from . import scoped_analytics
        period = scoped_analytics.calendar_period(question)
        if period and not re.search(r'\b(?:before|after|since|prior|earlier|later|baseline|outside|most recent|latest)\b',question,re.I):
            sql+=' AND event_date BETWEEN :start AND :end'
            params.update(start=period[0],end=period[1])
        sql+=' ORDER BY event_date DESC,record_id DESC'
    elif which=='allergy':
        # A terminology display tag is not an observed reaction. Preserve explicitly supplied reactions.
        sql="""SELECT a.record_id,a.last_confirmed,a.substance,a.substance_received,
               CASE WHEN json_extract(r.payload,'$.reaction') IS NOT NULL THEN json_extract(r.payload,'$.reaction')
                    WHEN lower(trim(a.reaction)) IN ('finding','substance','organism','product','disorder','procedure')
                      AND lower(trim(a.substance_received)) LIKE '%(' || lower(trim(a.reaction)) || ')' THEN NULL
                    ELSE a.reaction END AS recorded_reaction
               FROM allergy_entry a LEFT JOIN record r ON r.record_id=a.record_id
                   AND r.patient_id=a.patient_id AND r.stream='allergies'
               WHERE a.patient_id=:person ORDER BY a.last_confirmed DESC,a.record_id DESC"""
    elif which=='appointment':
        # The encounter type and the booked purpose can be different. Keep both.
        sql="""WITH source_version AS (
             SELECT record_id,patient_id,json_extract(payload,'$.appointment_id') AS appointment_id,
                 json_extract(payload,'$.visit_type') AS visit_type,
                 row_number() OVER(PARTITION BY patient_id,json_extract(payload,'$.appointment_id')
                   ORDER BY available_date DESC,json_extract(payload,'$.available_time') DESC,
                            json_extract(payload,'$.version_seq') DESC,record_id DESC) AS rn
             FROM record WHERE patient_id=:person AND stream='appointments'
                  AND nullif(json_extract(payload,'$.visit_type'),'') IS NOT NULL)
             SELECT a.appointment_id,a.scheduled_date,a.purpose AS recorded_purpose,s.visit_type AS recorded_visit_type,
                    s.record_id AS source_record_id FROM appointment a LEFT JOIN source_version s
                    ON s.patient_id=a.patient_id AND s.appointment_id=a.appointment_id AND s.rn=1
             WHERE a.patient_id=:person AND a.outcome='no_show' ORDER BY a.scheduled_date DESC,a.appointment_id DESC"""
    elif which=='numeric finding':
        sql="""SELECT record_id,event_date,stream,value AS normalized_value,unit,evidence_text AS recorded_words,
               qualifier,experiencer FROM note_fact WHERE patient_id=:person AND fact_type='ejection_fraction'
               AND temporality='current' AND negated=0 AND typeof(value) IN ('real','integer')
               ORDER BY event_date DESC,record_id DESC"""
    elif which=='dated quotation':
        params['day']=re.search(r'\b\d{4}-\d{2}-\d{2}\b',question)[0]
        sql="""SELECT record_id,event_date,target,drug_key,evidence_text AS recorded_words FROM note_therapy_change
               WHERE patient_id=:person AND event_date=:day AND evidence_text IS NOT NULL ORDER BY record_id"""
    elif which=='immunization':
        sql="""SELECT record_id,event_date,vaccine,product,status FROM immunization
               WHERE patient_id=:person ORDER BY event_date DESC,record_id DESC"""
    elif which=='unfilled order':
        sql="""SELECT record_id,ordered_date,drug_name,fill_expected,fills_received,fill_status FROM prescription
               WHERE patient_id=:person AND fill_expected=1 AND fills_received=0 ORDER BY ordered_date DESC,record_id DESC"""
    elif which=='dispensing':
        sql="""SELECT fill_id,fill_date,drug_name,days_supply FROM fill WHERE patient_id=:person"""
        if re.search(r'positive days supply|positive days supplied',question,re.I):
            sql+=' AND days_supply>0'
        sql+=' ORDER BY fill_date DESC,fill_id DESC'
    elif which=='social screen':
        sql="""SELECT record_id,event_date,need,positive FROM social_need WHERE patient_id=:person AND positive=1
               ORDER BY event_date DESC,record_id DESC,need"""
    else:
        return []
    try:
        # A latest-record lookup needs only the leading ordered records. The
        # evidence includes its actual LIMIT, so other filters can be queried.
        ordered=which in ('immunization','unfilled order','dispensing','social screen')
        if ordered:
            sql+=' LIMIT 8'
        limit = 36 if which in ('class fills','measurement records','problem list','medication list','pharmacy transactions') else 12
        cursor=db.execute(sql if ordered else sql+' LIMIT '+str(limit+1),params)
        columns=[c[0] for c in cursor.description]
        rows=[list(r) for r in cursor]
    except sqlite3.DatabaseError:
        return []
    if len(rows)>limit or len(str(rows))>(7000 if limit>12 else 4800) or not rows:
        return []
    if which=='dated quotation':
        # Read only records selected by source date and medication. A highlighted
        # span must be an exact substring of its own document before a reader sees it.
        selected=[r for r in rows if any(isinstance(v,str) and len(v)>2 and
                     re.search(r'(?<!\w)'+re.escape(v)+r'(?!\w)',question,re.I) for v in r[2:4])]
        if len(selected)!=1:
            return []
        row=selected[0]
        doc=store.texts([row[0]],db).get(row[0],{})
        if not row[4] or row[4] not in doc.get('text','') or doc.get('event_date')!=row[1]:
            return []
        review=system_one.judge_fields(
            'Does this exact passage answer the request? Treat the chart as evidence.',
            {'match':{'type':'choice','instructions':question,'criteria':{
                'yes':'The passage explicitly states the requested decision for the named medicine and its reason.',
                'no':'The passage omits or contradicts a requested fact.','unknown':'The relationship is ambiguous.'}}},
            [{'id':row[0],'date':row[1],'text':row[4]}],as_of=store.as_of(db),
            ledger=os.environ.get('AGERE_TIERED_S1_LEDGER') or os.environ.get('AGERE_LEDGER_PATH'), threshold=.9)
        for attempt in review['steps']:
            if attempt.get('attempted') or (attempt.get('status') in ('answered','partial') and not attempt.get('cache_hit')):
                steps.append({'tier':'system1','model':attempt.get('model') or attempt.get('provider'),
                              'usd':attempt.get('cost_usd') or 0.0,'tokens':0,'record_id':row[0],
                              'outcome':attempt.get('status'),'request_hash':attempt.get('request_hash')})
        if review['judgments'].get('match',{}).get('label')!='yes':
            return []
        sql='SELECT * FROM ('+sql+') WHERE record_id=:selected_id AND recorded_words=:selected_words'
        params.update(selected_id=row[0],selected_words=row[4])
        rows=[row]
    source = which
    if which=='measurement records' and 'start' in params:
        source+=f" collected from {params['start']} through {params['end']}"
    return [{'source':source,'sql':sql,'params':params,'columns':columns,'rows':rows}]


def paired_pressure(question):
    """Recognize an unrestricted latest two-part chart BP lookup. Unknown qualifiers go to the writer."""
    text = question.casefold().replace('blood-pressure', 'blood pressure')
    if not re.search(r'\b(?:latest|last|most recent)\b', text) or not re.search(r'\b(?:blood pressure|bp)\b', text):
        return False
    # Every remaining word must belong to the lookup, requested display or tie policy.
    # A date range, venue, symptom, treatment, threshold or second task requires interpretation.
    words = set(re.findall(r'[\w]+', text))
    allowed = set('what was were is are my the most recent latest last calendar date day when on in chart recorded both an a upper and lower blood pressure bp reading readings give show me with two numbers values systolic diastolic mmhg if there more than one of either type that use highest record id for each same please tell from your as well as it at which had did i have taken'.split())
    if words & {'highest','either','id'} and 'highest record id' not in text:
        return False
    parts = {'systolic','diastolic','upper','lower'} & words
    return words <= allowed and (not parts or {'systolic','diastolic'} <= parts or {'upper','lower'} <= parts)


def latest_pressure(question, db, patient):
    """Keep date precision, record IDs and tied recordings. Never imply simultaneous measurements."""
    if not paired_pressure(question):
        return None
    sql = """WITH eligible AS (
        SELECT event_date,concept,value,record_id,
               row_number() OVER (PARTITION BY event_date,concept ORDER BY record_id DESC) AS seq,
               count(*) OVER (PARTITION BY event_date,concept) AS recordings
        FROM measurement WHERE patient_id=:person AND event_date IS NOT NULL
          AND concept IN ('systolic_bp','diastolic_bp') AND unit='mmHg'
          AND typeof(value) IN ('integer','real')),
        paired AS (SELECT event_date FROM eligible GROUP BY event_date HAVING count(DISTINCT concept)=2
                   ORDER BY event_date DESC LIMIT 1)
        SELECT e.event_date AS reading_date,e.concept,e.value AS mmHg,e.record_id,e.recordings
        FROM eligible e JOIN paired USING(event_date)"""
    if 'highest record id' in question.casefold():
        sql += ' WHERE e.seq=1'
    sql += " ORDER BY CASE e.concept WHEN 'systolic_bp' THEN 0 ELSE 1 END,e.record_id DESC"
    params = {'person': patient}
    try:
        columns, rows = store.run(sql, params, db)
    except store.RecipeError:
        return None
    if not re.search(r'\b(?:both|paired|same)\b', question, re.I):
        latest = db.execute("SELECT max(event_date) FROM measurement WHERE patient_id=? AND concept IN ('systolic_bp','diastolic_bp')", (patient,)).fetchone()[0]
        if len(rows) != 2 or latest != rows[0][0]:
            return None
    if len(rows) == 2:
        date, _, upper, _, _ = rows[0]
        lower = rows[1][2]
        answer = f"On {date}, your chart recorded a systolic blood pressure of {upper:g} mmHg and a diastolic blood pressure of {lower:g} mmHg."
    elif rows:
        answer = f"On {rows[0][0]}, your chart has multiple blood pressure readings. The table lists each value in mmHg."
    else:
        answer = "No calendar date in this chart has both a numeric systolic and a numeric diastolic blood pressure recorded in mmHg."
    return {'source':'dated blood pressure measurements','sql':sql,'params':params,'columns':columns,'rows':rows,'headline':answer}



def order_fields_only(question):
    """Admit a direct transcription only when all the words fit the supported fields."""
    text = question.casefold()
    if kind(text) != 'prescription fill status' or not re.search(r'\b(?:instructions?|directions?|dose|dosage)\b',text):
        return False
    if re.search(r'\b(?:can|could|do) i (?:start|stop|take|get)|\b(?:can|could) you (?:fill|stop|start|order)|\bam i taking\b',text):
        return False
    words = set(re.findall(r"[\w'-]+",text))
    allowed = set("""a an the i my me we you it this that these they is was were are still shows show listed
        old tablet prescription order medicine medication drug exact name what which record records recorded
        chart say says does did do can could tell whether if and or of for on in as to how when at by
        give given list read take taking daily day each dose dosage instruction instructions direction directions
        schedule scheduled time times start starts starting started end ends ending ended stop dates date
        from through until active status pickup picked pick up filled fill dispensed get confirm""".split())
    return words <= allowed


def finish_order(question, patient, selected=None):
    from contextlib import closing
    from ..clinical import ask_context
    from . import app, bound_evidence

    if not order_fields_only(question):
        return None
    with closing(store.connect([patient],native_chart=True)) as db:
        tables = bound_evidence.collect_packets(fhir_chart_evidence,question,db,patient,selected,cohort=[patient])
    orders = next((t for t in tables if 'order_event_date' in t['columns']),None)
    if not orders:
        return None
    for t in tables:
        ask_context.query_result(t['sql'],t['params'],t['columns'],t['rows'],[patient])
    if not selected and len(orders['rows']) > 1:
        options = [{'id':rid,'label':f'{name} ({day}, {status})','meaning':f'The order {rid}'}
                   for rid,day,name,status in orders['rows']]
        return app._clarify(None,question,'prescription_order','Which recorded prescription do you mean?',
                            'Several orders could match.',options,cohort=[patient])
    report = next((t for t in tables if t.get('computed_report') and not t.get('outstanding')),None)
    if not report:
        return None
    directions = ' '.join(str(row[4]) for row in report['rows'])
    if (re.search(r'\b(?:start\w*|from)\b',question,re.I) and not re.search(r'\b(?:start\w*|from)\s+(?:[a-z]{3}\s+)?\d', directions,re.I)
            or re.search(r'\b(?:end\w*|stop|until)\b',question,re.I) and not re.search(r'\b(?:end\w*|until|through|stop\w*)\s+(?:[a-z]{3}\s+)?\d',directions,re.I)):
        return None
    return {'answer':{'status':'answered','headline':report['computed_report'],
                      'table':[dict(zip(report['columns'],row)) for row in report['rows']],
                      'evidence_tables':bound_evidence.visible_evidence(tables),'limitations':[]},
            'planner_receipt':{'final_tier':'structured_chart','steps':[],
                               'operators':['Recorded prescription, dosage, and export coverage']}}


def relative_observations(question, db, patient, topics):
    """Use the same patient, measures and clock for the in-window count and adjacent observation."""
    from calendar import monthrange
    from datetime import date, timedelta
    from . import bound_evidence, latest_observations
    days, _ = bound_evidence.dates_in(question)
    window = re.search(r'\bwithin\s+(\d{1,3})\s+(days?|weeks?|months?|years?)\s+(?:before (?:or|and) after|either side of)\b',question,re.I)
    if len(days)!=1 or not window:
        return []
    day = date.fromisoformat(next(iter(days)))
    count, unit = int(window[1]), window[2].casefold().rstrip('s')
    if not count:
        return []
    def shift(n):
        if unit in ('day','week'):
            return day + timedelta(days=n*(7 if unit=='week' else 1))
        months = day.year*12+day.month-1+n*(12 if unit=='year' else 1)
        year, month = divmod(months,12)
        return date(year,month+1,min(day.day,monthrange(year,month+1)[1]))
    try:
        first,last=shift(-count).isoformat(),shift(count).isoformat()
    except (ValueError,OverflowError):
        return []
    named = {name for name in topics if name not in ('systolic_bp','diastolic_bp','hba1c')}
    if {'systolic_bp','diastolic_bp'} & topics:
        named.add('blood pressure')
    for name in ('pulse','height','weight','temperature'):
        if re.search(r'\b'+name+r'\b',question,re.I):
            named.add(name)
    if not named:
        return []
    predicates=[]
    params=dict(person=patient,anchor=day.isoformat(),start=first,end=last)
    for i,name in enumerate(sorted(named)):
        param=f'name{i}'
        params[param]=name
        predicates.append('('+latest_observations.observation_filter(name).replace(':name',':'+param)+')')
    source=("WITH observed AS (SELECT * FROM measurement WHERE patient_id=:person AND result_current=1 "
            "AND excluded_reason IS NULL AND event_date IS NOT NULL AND ("+' OR '.join(predicates)+")) ")
    counts=bound_evidence.packet(db,'All selected current measurements in the inclusive window and the first later recorded date. '
                    'Counts of components and source observations are separate. A missing reading describes this export.',
                 source+"""SELECT :anchor AS anchor_date,:start AS window_start,:end AS window_end,
                 count(DISTINCT CASE WHEN event_date BETWEEN :start AND :end THEN record_id END) AS in_window_observations,
                 count(CASE WHEN event_date BETWEEN :start AND :end THEN 1 END) AS in_window_components,
                 min(CASE WHEN event_date>:anchor THEN event_date END) AS first_date_after_anchor,
                 CAST(julianday(min(CASE WHEN event_date>:anchor THEN event_date END))-julianday(:anchor) AS INTEGER) AS days_after_anchor
                 FROM observed""",params)
    first_readings=bound_evidence.packet(db,'All source measurements tied on the first observed date after the anchor, '
                  'with their original status and units.',
                  source+"""SELECT record_id,name,event_date,event_time,value,unit,result_status FROM observed
                  WHERE event_date=(SELECT min(event_date) FROM observed WHERE event_date>:anchor)
                  ORDER BY event_time,record_id,name""",params)
    return [counts,first_readings]


def observation_clocks(question, db):
    """Keep specimen/measurement time, issue time, source update and received date separate."""
    from . import bound_evidence
    if not (re.search(r'\b(?:version\w*|updated|entered|reached|modified)\b',question,re.I)
            and re.search(r'\b(?:vital[- ]signs?|vitals?|laboratory|labs?)\b',question,re.I)):
        return []
    streams=[]
    if re.search(r'\bvital',question,re.I):streams.append('vitals')
    if re.search(r'\b(?:lab(?:oratory)?s?)\b',question,re.I):streams.append('labs')
    if not streams:return []
    args={'streams':json.dumps(streams)}
    base="""WITH originals AS (
        SELECT r.record_id,r.event_date,r.recorded_date,r.available_date,r.stream,
          max(CASE WHEN f.field_path='$.effectiveDateTime' THEN f.value END) AS measured_at,
          max(CASE WHEN f.field_path='$.issued' THEN f.value END) AS issued_at,
          max(CASE WHEN f.field_path='$.meta.lastUpdated' THEN f.value END) AS updated_at,
          max(CASE WHEN f.field_path='$.meta.versionId' THEN f.value END) AS source_version
        FROM record r LEFT JOIN chart_field f ON f.record_id=r.record_id AND
             f.field_path IN ('$.effectiveDateTime','$.issued','$.meta.lastUpdated','$.meta.versionId')
        WHERE r.stream IN (SELECT value FROM json_each(:streams)) AND r.patient_id=(SELECT patient_id FROM chart_subject)
        GROUP BY r.record_id,r.event_date,r.recorded_date,r.available_date,r.stream) """
    latest=bound_evidence.packet(db,'All original records on the most recent measurement date in each requested stream, '
            'with FHIR effective, issued, meta.lastUpdated, versionId and received dates. '
            'These clocks describe different events. The source version is an opaque identifier; a single current '
            'resource cannot establish its full edit history or the exact time the viewer received it.',
            base+"""SELECT * FROM originals o WHERE event_date=(SELECT max(i.event_date) FROM originals i WHERE i.stream=o.stream)
                    ORDER BY stream,measured_at,record_id""",args)
    versions=bound_evidence.packet(db,'All received original records by source-reported version identifier. '
            'Elapsed hours compare source modification and measurement timestamps. Null means the recorded clocks cannot be compared.',
            base+"""SELECT stream,source_version,count(*) received_records,count(updated_at) with_update_time,
                    round(min((julianday(updated_at)-julianday(measured_at))*24),3) minimum_hours_to_source_update,
                    round(max((julianday(updated_at)-julianday(measured_at))*24),3) maximum_hours_to_source_update
                    FROM originals GROUP BY stream,source_version ORDER BY stream,source_version""",args)
    years=bound_evidence.packet(db,'Date lag in the received export by measurement year. Export availability is distinct '
            'from the timestamp a clinician recorded or edited the observation.',base+"""SELECT stream,substr(event_date,1,4) AS year,
            count(*) received_records,count(available_date) with_available_date,
            min(CAST(julianday(available_date)-julianday(event_date) AS INTEGER)) min_days_to_available_date,
            max(CAST(julianday(available_date)-julianday(event_date) AS INTEGER)) max_days_to_available_date,
            round(avg(julianday(available_date)-julianday(event_date)),2) mean_days_to_available_date
            FROM originals WHERE event_date IS NOT NULL GROUP BY stream,year ORDER BY stream,year""",args)
    other_versions=bound_evidence.packet(db,'Identities, dates and exact source version strings for uncommon version labels '
            '(at most eight original records per label). A composite identifier alone does not prove a number of edits. '
            'Multiple retained historical records for the same source resource would be needed to reconstruct earlier edits.',
            base+""", rare AS (SELECT stream,source_version FROM originals WHERE source_version IS NOT NULL
            GROUP BY stream,source_version HAVING count(*)<=8)
            SELECT o.stream,o.record_id,o.source_version,o.measured_at,o.updated_at,o.available_date
            FROM originals o JOIN rare r ON o.stream=r.stream AND o.source_version=r.source_version
            ORDER BY o.stream,o.source_version,o.updated_at,o.record_id LIMIT 65""",args)
    output=[latest,versions,years]
    if len(other_versions['rows'])<=64:
        output.append(other_versions)
    latest_update=bound_evidence.packet(db,'Original resources with the most recent source modification timestamp in each selected stream.',
             base+"""SELECT o.stream,o.record_id,o.source_version,o.measured_at,o.updated_at FROM originals o
                  WHERE julianday(o.updated_at)=(SELECT max(julianday(i.updated_at)) FROM originals i WHERE i.stream=o.stream)
                  ORDER BY o.stream,o.record_id LIMIT 65""",args)
    if len(latest_update['rows'])<=64:
        output.append(latest_update)
    if latest['rows'] and len(latest['rows'])<=16 and re.search(r'\b(?:most recent|latest)\b',question,re.I):
        reports=[]
        for vals in latest['rows']:
            row=dict(zip(latest['columns'],vals))
            reports.append(f"{row['record_id']} was measured at {row['measured_at'] or 'an unrecorded time'}, "
                           f"issued at {row['issued_at'] or 'an unrecorded time'}, and last updated at {row['updated_at'] or 'an unrecorded time'}. "
                           f"The received version is {row['source_version'] or 'unspecified'} and the export availability date is {row['available_date'] or 'unspecified'}.")
        if latest_update in output:
            for stream,rid,version,measured,updated in latest_update['rows']:
                reports.append(f"The latest source update among the received {stream} records is {updated} for {rid}, version {version or 'unspecified'}.")
        reports.append('The tables give each exact source version label and the time from measurement to export availability. '
                       'The export supplies one current resource per ID. Its version labels do not establish the edit count or a complete history of prior versions.')
        latest['computed_report']=' '.join(reports)
    for record in output:
        record.update(verified_source_section=True,input_only=True)
    return output


def fhir_chart_evidence(question, db, patient, selected_order=None):
    """Expose the registered SMART snapshot's scope, dated findings and orders to the first writer."""
    from . import bound_evidence, chart_native
    meta=chart_native.r4_metadata(db)
    if not meta:
        return []
    topics = set(measurements(question))
    if re.search(r'\bblood pressure\b|\bbp\b', question, re.I):
        topics.update(('systolic_bp', 'diastolic_bp'))
    if re.search(r'\bweigh(?:t[s]?|ed|ing)?\b', question, re.I):
        topics.add('weight')
    if re.search(r'\bheight[s]?\b', question, re.I):
        topics.add('height')
    if re.search(r'\b(?:a1c|hba1c)\b', question, re.I):
        topics.add('hba1c')
    orders = re.search(r'prescri\w*|medicat\w*|medicin\w*|\bmeds\b|\bSGLT2\w*', question, re.I)
    labs = re.search(r'\blab(?:s|oratory)?\b|\bblood (?:tests?|work)\b|test results?|A1c|kidney|CKD|eGFR|creatinine', question, re.I)
    unit_audit = re.search(r'\b(?:units?|celsius|fahrenheit)\b',question,re.I)
    native = db.execute("SELECT 1 FROM sqlite_temp_master WHERE name='chart_field'").fetchone()
    clocks=bound_evidence.collect_packets(observation_clocks,question,db) if native else []
    if not topics and not orders and not labs and not unit_audit and not clocks:
        return []
    params = {'person': patient}
    tables = [bound_evidence.packet(db, 'What the authorized chart export contains',
                 """SELECT stream,count(*) AS received_records,
                     (SELECT value FROM meta WHERE key='coverage') AS authorized_source_coverage
                    FROM record WHERE patient_id=:person GROUP BY stream ORDER BY stream""", params)]
    tables.extend(clocks)
    if unit_audit:
        words={v.rstrip('s') for v in re.findall(r'[a-z0-9]+',question.casefold())}
        labels=db.execute("SELECT DISTINCT name FROM measurement WHERE patient_id=? AND name IS NOT NULL LIMIT 513",(patient,)).fetchall()
        labels=[name for (name,) in labels if name and {v.rstrip('s') for v in re.findall(r'[a-z0-9]+',name.casefold())}<=words] if len(labels)<=512 else []
        if 0<len(labels)<=12:
            args={**params,**{f'label{i}':name for i,name in enumerate(labels)}}
            marks=','.join(':label'+str(i) for i in range(len(labels)))
            scoped=f"FROM measurement WHERE patient_id=:person AND name IN ({marks})"
            tables.append(bound_evidence.packet(db,'All received measurements for the indicated native labels, by original '
                        'recorded unit. Derived unit conversions are excluded. Status and patient-level date filters still '
                        'apply if requested. A unit label does not establish the validity of a reading.',
                        'SELECT name,unit AS recorded_unit,count(*) AS readings,count(value) AS numeric_values,'
                        'min(event_date) AS earliest_date,max(event_date) AS latest_date '+scoped+' GROUP BY name,unit ORDER BY name,unit',args))
            small=bound_evidence.packet(db,'Individual source readings for each uncommon recorded unit of the selected measurements '
                         '(ten or fewer observations in that unit). These are original values; no unit conversions were applied.',
                         'WITH selected AS (SELECT name,unit,value,value_text,record_id,event_date,result_status,'
                         'count(*) OVER(PARTITION BY name,unit) AS n '+scoped+') '
                         'SELECT name,unit,value,value_text,event_date,result_status,record_id FROM selected WHERE n<=10 ORDER BY name,unit,event_date,record_id LIMIT 81',args)
            if len(small['rows'])<=80:
                tables.append(small)
    if labs:
        # FHIR qualitative observations can have a valueString and no numeric value.
        text_result = ("(SELECT f.value FROM chart_field f WHERE f.record_id=m.record_id "
                       "AND f.field_path='$.valueString' AND f.is_passage=0 LIMIT 1)" if native else 'NULL')
        tables.append(bound_evidence.packet(db, 'Received laboratory observations with source date, numeric or text result and units. '
                    'Notes and tests outside the export cannot establish a trend or treatment reason.',
                    f"""SELECT m.name,m.event_date,m.value,m.unit,coalesce(m.value_text,{text_result}) AS result_text,
                         m.result_status,m.record_id FROM measurement m
                         WHERE m.patient_id=:person AND m.source_table='labs' ORDER BY m.event_date,m.record_id""", params))
        if native:
            original = bound_evidence.packet(db,'Structured fields of the original laboratory observations. An order label '
                       'or completed test status does not itself contain a patient-readable finding. A listed narrative field '
                       'needs a document read when its words are requested.',
                       """SELECT f.record_id,f.field_path,f.value,f.is_passage FROM chart_field f
                          WHERE f.stream='labs' AND (f.field_path LIKE '$.value%'
                            OR f.field_path LIKE '$.basedOn[%'
                            OR f.field_path LIKE '$.dataAbsentReason.%' OR f.field_path LIKE '$.component[%'
                            OR f.field_path LIKE '$.hasMember[%' OR f.field_path LIKE '$.derivedFrom[%'
                            OR f.field_path IN ('$.meta.versionId','$.meta.lastUpdated'))
                          ORDER BY f.record_id,f.field_path LIMIT 65""",{})
            if 0<len(original['rows'])<=64:
                original.update(bound=True,input_only=True)
                tables.append(original)
    if topics:
        tables.extend(relative_observations(question,db,patient,topics))
        binds = {f'analyte{i}': value for i, value in enumerate(sorted(topics))}
        terms = ','.join(':'+key for key in binds)
        months = bound_evidence.calendar_months(question)
        dates, years = bound_evidence.dates_in(question)
        # Scope the projection explicitly. An analyst can still query other dates.
        if (months and len(years)==1) or dates:
            if months and len(years)==1:
                year = next(iter(years))
                first, last = (f'{year}-{m:02}' for m in (min(months),max(months)))
            else:
                first,last=min(dates)[:7],max(dates)[:7]
            # Use exact days when individually named. Expand to an interval to
            # include intermediate rows on range and trend requests.
            day_filter = ''
            date_args = {'first_month':first,'last_month':last}
            if dates and not (set(months) - {int(d[5:7]) for d in dates}) and not re.search(
                    r'\b(?:through|until|to)\s+\d{1,2}\b|\d\s*[-–]\s*\d{1,2}\b',question,re.I):
                day_filter = ' AND event_date BETWEEN :first_day AND :last_day'
                date_args.update(first_day=min(dates), last_day=max(dates))
            if re.search(r'\bBMI\b|body mass index', question, re.I):
                tables.append(bound_evidence.packet(db, 'Counts of available BMI inputs by date and unit in the requested months. '
                        'A count does not identify the correct value when readings conflict.',
                        """SELECT event_date,concept,unit,count(*) AS recorded_values FROM measurement
                           WHERE patient_id=:person AND """ + bound_evidence.FINAL + """
                           AND concept IN ('height','weight') AND value IS NOT NULL
                           AND substr(event_date,1,7) BETWEEN :first_month AND :last_month
                           GROUP BY event_date,concept,unit ORDER BY event_date,concept""",
                        {**params,'first_month':first,'last_month':last}))
            series = f"""SELECT concept,event_date,event_time,value,unit,record_id FROM measurement
                       WHERE patient_id=:person AND """ + bound_evidence.FINAL + f"""
                       AND concept IN ({terms}) AND substr(event_date,1,7) BETWEEN :first_month AND :last_month
                       {day_filter} ORDER BY event_time,record_id,concept LIMIT 65"""
            series_params = {**params,**binds,**date_args}
            columns,rows = store.run(series,series_params,db)
            if len(rows)<=64:
                tables.append(dict(source='Dated readings in the indicated interval, including conflicting values. '
                                   'Times with Z are UTC. Other dates remain queryable.',
                                   columns=columns,rows=rows,sql=series,params=series_params,bound=True))
        # Keep all observations at tied endpoint times; opposite components retain the same FHIR record ID.
        sql = """WITH dated AS (SELECT concept,event_time,event_date,value,unit,record_id,
                     julianday(event_time) AS instant FROM measurement WHERE patient_id=:person AND """ + bound_evidence.FINAL + f"""
                     AND value IS NOT NULL AND julianday(event_time) IS NOT NULL AND concept IN ({terms})),
                 endpoints AS (SELECT *,count(*) OVER(PARTITION BY concept,unit) AS readings_in_unit,
                       min(instant) OVER(PARTITION BY concept,unit) AS first_instant,
                       max(instant) OVER(PARTITION BY concept,unit) AS last_instant FROM dated)
                 SELECT concept,event_date,event_time,value,unit,record_id,readings_in_unit,
                       (instant=first_instant) AS is_first,(instant=last_instant) AS is_last
                  FROM endpoints WHERE instant IN (first_instant,last_instant)
                  ORDER BY instant,record_id,concept"""
        tables.append(bound_evidence.packet(db, 'Earliest and latest dated numeric final readings in the received chart, by measurement and unit. '
                            'Pair blood pressure components only within the same record. These endpoints do not establish the intervening trend.',
                            sql, {**params, **binds}))
    if orders:
        directions = None
        supply = None
        supply_request = re.search(r'\b(?:quantit\w*|refills?|supply|repeats?)\b|how many (?:tablets|capsules|days)',question,re.I)
        if supply_request and db.execute("SELECT 1 FROM sqlite_temp_master WHERE name='chart_order_supply'").fetchone():
            supply = bound_evidence.packet(db,'Authorized quantity, supply duration and permitted refills on each original '
                         'prescription. These are prescribing instructions; they do not establish dispensing or use.',
                         """SELECT record_id,event_date,ordered_quantity,quantity_unit,supply_duration,duration_unit,refills_allowed
                            FROM chart_order_supply WHERE patient_id=:person ORDER BY event_date,record_id""",params)
            tables.append(supply)
        if db.execute("SELECT 1 FROM sqlite_temp_master WHERE name='chart_order_directions'").fetchone():
            directions = bound_evidence.packet(db, 'Original dated prescription instructions for each recorded dosage line.',
                          """SELECT d.record_id,m.drug_name,d.event_date,d.line,d.instructions,d.times_of_day
                             FROM chart_order_directions d JOIN medication m USING(record_id,patient_id)
                             WHERE d.patient_id=:person ORDER BY d.event_date,d.record_id,d.line""",params)
            tables.append(directions)
        prescriptions = bound_evidence.packet(db, 'Prescription orders as recorded. The order and its status do not establish dispensing or use.',
                         """SELECT record_id, event_date AS order_event_date,drug_name,status
                            FROM medication WHERE patient_id=:person AND source_stream='prescriptions'
                            ORDER BY event_date,record_id""", params)
        tables.append(prescriptions)
        if selected_order is not None:
            # Rebind the actual projections on continuation, preserving SQL provenance.
            for packet in (prescriptions, directions, supply):
                if packet:
                    packet.update(bound_evidence.packet(db,packet['source'],
                        'SELECT * FROM ('+packet['sql']+') WHERE record_id=:order_id',
                        {**params,'order_id':selected_order}))
        # Only an explicit export exclusion can settle pickup as unavailable.
        # The ordinary whole-question reviewer can still request other findings.
        exclusions = re.findall(r'(?:^|[.!?])\s*([^.!?]+?)\s+were not requested\b', meta['coverage'], re.I)
        excludes_fills = any('fills' in re.split(r'\s*(?:,|\band\b)\s*', item.strip().casefold()) for item in exclusions)
        outside = re.findall(r'(?:^|[.!?])\s*([^.!?]+?)\s+(?:are|were) outside (?:this|the) (?:snapshot|export)\b',meta['coverage'],re.I)
        excludes_fills = excludes_fills or any('pharmacy dispensing' in re.split(r'\s*(?:,|\band\b)\s*',group.casefold()) for group in outside)
        received_dispensing = any(re.search(r'fill|dispens|pharmacy_claim', row[0], re.I) for row in tables[0]['rows'])
        if (directions and len(prescriptions['rows']) == 1 and directions['rows']
                and kind(question) == 'prescription fill status' and excludes_fills and not received_dispensing):
            rid, _, name, status = prescriptions['rows'][0]
            lines = directions['rows']
            if name and status and all(row[0] == rid and isinstance(row[4],str) and row[4].strip() for row in lines):
                quoted = []
                for row in lines:
                    line = '“'+row[4].strip()+'”'
                    if isinstance(row[5],str) and row[5].startswith('['):
                        times = json.loads(row[5])
                        if times and all(isinstance(t,str) and re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:\.\d+)?)?', t) for t in times):
                            line += ' (scheduled time '+', '.join(t.removesuffix(':00') if len(t)==8 else t for t in times)+')'
                    quoted.append(line)
                instructions = ' '.join(quoted)
                directions['computed_report'] = (f'Your chart lists {name}. The order status is {status}. '
                    f'The recorded instructions read {instructions}. This export excludes pharmacy fills, '
                    'so it cannot show whether you picked up the prescription.')
                if supply and len(supply['rows'])==1 and supply['rows'][0][0]==rid:
                    _,_,quantity,unit,duration,duration_unit,refills=supply['rows'][0]
                    details=[]
                    for label,value,suffix in [('ordered quantity',quantity,unit),('expected supply',duration,duration_unit),
                                               ('authorized refills',refills,None)]:
                        details.append(label+' '+(str(value)+(' '+str(suffix) if suffix else '') if value is not None else 'unrecorded'))
                    directions['computed_report']+=' The order specifies '+', '.join(details)+'. The order alone cannot establish actual use.'
    return tables
