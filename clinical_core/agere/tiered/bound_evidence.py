"""Bind user-specified scope and dates to source-backed observations for Ask.

The planner assigns roles to dates and selects requested operations. SQL owns cohort
membership, dates, result status, and record links. No model-generated SQL or
reference answers are used by these operations.
"""
from contextvars import ContextVar
import calendar
from datetime import date
import json
import re
import sqlite3

from ..clinical import ask_context, clinical_tasks, patient_ids
from . import models, store

PRACTICE = re.compile(r'\bWH-PRACTICE-[\w]+\b',re.I)
ROSTER = re.compile(r'\b(?:PCP|primary[- ]care)\b',re.I)
MONTHS = {v.casefold():i for i in range(1,13) for v in (calendar.month_name[i],calendar.month_abbr[i])}
MONTH = '|'.join(sorted(MONTHS,key=len,reverse=True))

def calendar_months(text):
    """Identify calendar references without turning the auxiliary verb 'may' into a month."""
    text = text.casefold()
    months = []
    for match in re.finditer(r'\b(?:'+MONTH+r')\b',text):
        name = match[0]
        if name == 'may':
            before = text[:match.start()].rstrip()
            after = text[match.end():].lstrip()
            calendar_use = (re.match(r'(?:\d{1,4}\b|[-–]|through\b|to\b|and\s+(?:'+MONTH+r')\b)', after)
                            or re.search(r'\b(?:in|of|during|for|from|through|to|since|by|until|ending|ended|including|before|after|last|this|next)$', before)
                            or re.search(r'\b(?:'+MONTH+r')\s*(?:and|[-–])$', before)
                            or not after or after[0] in '.,?;:')
            if not calendar_use:
                continue
        months.append(MONTHS[name])
    return list(dict.fromkeys(months))

FINAL = "result_current=1 AND lower(result_status) IN ('final','corrected','amended') AND excluded_reason IS NULL"
BP_CLASSES = ('ace_inhibitor','arb','arni','calcium_channel_blocker','beta_blocker','hf_evidence_based_beta_blocker',
              'thiazide_diuretic','loop_diuretic','mra','alpha1_blocker','central_alpha2_agonist','vasodilator')


def practitioners(question):
    if not ROSTER.search(question) or not re.search(r'rosters?|panels?|assigned|empanel',question,re.I):
        return []
    return sorted(set(k.upper() for k in PRACTICE.findall(question)))


def roster_table(question,db):
    practices=practitioners(question)
    if not practices:return []
    params={f'practice{i}':practice for i,practice in enumerate(practices)}
    literals=','.join('(:'+key+')' for key in params)
    sql='WITH requested(practice) AS (VALUES '+literals+""")
        SELECT r.practice,count(p.patient_id) AS assigned_people_before_clinical_filters
        FROM requested r LEFT JOIN patient p ON upper(p.pcp_practice_id)=r.practice
        GROUP BY r.practice ORDER BY r.practice"""
    return [packet(db,'PCP panel denominator before applying clinical eligibility',sql,params)]


def dates_in(question):
    """Include implied range years only if the question supplies one unambiguous year."""
    years=set(re.findall(r'\b(?:19|20)\d{2}\b',question))
    days=set(re.findall(r'\b(?:19|20)\d\d-\d\d-\d\d\b',question))
    for m in re.finditer(r'\b('+MONTH+r')\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b(?:,?\s+((?:19|20)\d\d))?',question,re.I):
        year=m[3] or (next(iter(years)) if len(years)==1 else None)
        if year:
            try: days.add(date(int(year),MONTHS[m[1].lower()],int(m[2])).isoformat())
            except ValueError: pass
    return days,years


_completed_packets = ContextVar('completed_specialist_packets', default=None)

def collect_packets(operation, *args, cohort=None):
    """Return completed source tables even when a later part of the same specialist declines."""
    collected = []
    token = _completed_packets.set(collected)
    try:
        selected = operation(*args)
    except (ValueError, store.RecipeError, sqlite3.OperationalError) as exc:
        if isinstance(exc,sqlite3.OperationalError) and not str(exc).lower().startswith(('no such table:', 'no such column:')):
            raise
        ask_context.remember('source_binding_unresolved', {'reason':str(exc)[:300]}, cohort=cohort)
        selected = []
    finally:
        _completed_packets.reset(token)
    if selected:
        return selected
    # A declined specialist cannot endorse a final interpretation. Expose only
    # the rows actually read, with the predicates which define their scope.
    return [{**{k:v for k,v in item.items() if k != 'computed_report'},
             'outstanding':'Partial specialist evidence. Check which parts of the original question these rows cover.'}
            for item in collected]


def packet(db,title,sql,params,*,notes=False):
    cols,rows=store.run('SELECT * FROM ('+sql+') LIMIT 201',params,db)
    if len(rows)>200:
        raise ValueError('The selected '+title+' exceeds the bounded evidence table. Use a grouped or paginated query.')
    item = dict(source=title,sql=sql,params=dict(params),columns=cols,rows=rows,bound=True,review_notes=notes)
    completed = _completed_packets.get()
    if completed is not None:
        completed.append(item)
    return item


def chart_tables(question,db,person):
    """Annual complete BP readings, dated fills and finalized A1c for an explicitly bounded chart."""
    q=question.lower()
    if not (re.search(r'blood pressure|\bbp\b',q) and re.search(r'a1c',q)):
        return []
    yrs=re.search(r'\b((?:19|20)\d\d)\s*(?:through|to|[-–])\s*((?:19|20)\d\d)\b',q)
    relative = re.search(r'\b(?:last|past|previous)\s+(?:(\d{1,2}|two|three|four|five|few)(?:\s+of)?|couple(?:\s+of)?)\s+years?\b',q)
    if dates_in(q)[0] or bool(yrs) == bool(relative):
        return []
    if yrs:
        if yrs[1] > yrs[2]:
            return []
        start,end = yrs[1]+'-01-01',yrs[2]+'-12-31'
    else:
        words = {'two':2,'three':3,'four':4,'five':5,'few':3,'couple':2}
        number = relative[1] or 'couple'
        years = int(number) if number.isdigit() else words[number]
        if years < 1:
            return []
        end = store.as_of(db)
        if not end:
            return []
        cutoff = date.fromisoformat(str(end)[:10])
        start = cutoff.replace(year=cutoff.year-years, day=min(cutoff.day,calendar.monthrange(cutoff.year-years,cutoff.month)[1])).isoformat()
    params=dict(person=person,start=start,end=end)
    bp="""WITH pairs AS (
        SELECT patient_id,event_date,record_id,MAX(CASE WHEN concept='systolic_bp' THEN value END) systolic_mmHg,
        MAX(CASE WHEN concept='diastolic_bp' THEN value END) diastolic_mmHg
        FROM measurement WHERE patient_id=:person AND event_date BETWEEN :start AND :end AND unit='mmHg'
        AND concept IN ('systolic_bp','diastolic_bp') AND typeof(value) IN ('real','integer')
        AND excluded_reason IS NULL AND coalesce(result_current,1)=1 GROUP BY patient_id,event_date,record_id
        HAVING count(DISTINCT concept)=2), latest AS (
        SELECT *,dense_rank() OVER(PARTITION BY substr(event_date,1,4) ORDER BY event_date DESC) day_rank FROM pairs)
        SELECT event_date,systolic_mmHg,diastolic_mmHg,record_id FROM latest WHERE day_rank=1 ORDER BY event_date,record_id"""
    labs="""WITH values_in_period AS (
        SELECT event_date,value_canonical AS a1c_percent,record_id FROM measurement
        WHERE patient_id=:person AND concept='hba1c' AND unit_canonical='%' AND value_canonical IS NOT NULL
        AND event_date BETWEEN :start AND :end AND """+FINAL+"""), bounds AS (
        SELECT min(event_date) first_date,max(event_date) last_date FROM values_in_period)
        SELECT f.event_date AS first_date,f.a1c_percent first_percent,f.record_id first_result_id,
        l.event_date last_date,l.a1c_percent last_percent,l.record_id last_result_id,
        round(l.a1c_percent-f.a1c_percent,2) AS change_percentage_points
        FROM bounds JOIN values_in_period f ON f.event_date=first_date JOIN values_in_period l ON l.event_date=last_date"""
    records=[packet(db,'Last paired blood pressure each year',bp,params),
             packet(db,'First and last finalized A1c in the requested period',labs,params)]
    if re.search(r'(?:blood[- ]pressure|\bbp).{0,32}(?:fluid|diuretic)|(?:fluid|diuretic).{0,32}blood[- ]pressure',q):
        classes=','.join("'"+d+"'" for d in BP_CLASSES)
        fills="""WITH events AS (SELECT DISTINCT coalesce(nullif(rxnorm_ingredient,''),lower(drug_name)) ingredient,
                min(drug_name) drug_name,fill_date,record_ids,min(fill_id) fill_id FROM fill WHERE patient_id=:person AND fill_date BETWEEN :start AND :end
                AND (drug_class IN ("""+classes+""") OR therapeutic_category IN ('diuretic','antihypertensive')) GROUP BY ingredient,fill_date,record_ids),
                ranked AS (SELECT *,row_number() OVER(PARTITION BY ingredient ORDER BY fill_date,fill_id) first,
                row_number() OVER(PARTITION BY ingredient ORDER BY fill_date DESC,fill_id DESC) last FROM events)
                SELECT max(CASE WHEN last=1 THEN drug_name END) medication,ingredient AS ingredient_key,
                min(fill_date) first_observed_fill,max(fill_date) last_observed_fill,
                max(CASE WHEN first=1 THEN fill_id END) first_fill_id,max(CASE WHEN last=1 THEN fill_id END) last_fill_id,
                max(CASE WHEN first=1 THEN record_ids END) first_source_records,max(CASE WHEN last=1 THEN record_ids END) last_source_records
                FROM ranked GROUP BY ingredient ORDER BY medication"""
        dispensing=packet(db,'Pharmacy dispensing by ingredient; fills do not establish actual use',fills,params)
        records.append(dispensing)
        if re.search(r'actual(?:ly)?|taking|adheren',q) and dispensing['rows']:
            from ..clinical.dose import drug_key
            drugs={key.split('_')[0] for row in dispensing['rows'] if (key:=drug_key(row[0]))}
            if drugs:
                selector='SELECT patient_id,record_id,event_date FROM clinical_note WHERE patient_id=:person AND event_date BETWEEN :start AND :end ORDER BY event_date,record_id'
                try:
                    add_decision_notes(question,db,records,selector,params,drugs=sorted(drugs))
                except (ValueError,store.RecipeError) as exc:
                    dispensing['outstanding']=str(exc)
        if yrs and not any(r.get('outstanding') for r in records):
            dispensing['computed_report'] = chart_timeline(yrs[1], yrs[2], records)
    elif re.search(r'\b(?:medications?|medicines?|meds|taking|prescriptions?)\b',q):
        meds = """WITH observed AS (SELECT *,row_number() OVER (
            PARTITION BY drug_name,evidence,status ORDER BY event_date,record_id) first_seen,
            row_number() OVER (PARTITION BY drug_name,evidence,status ORDER BY event_date DESC,record_id DESC) last_seen
            FROM medication WHERE patient_id=:person AND event_date BETWEEN :start AND :end)
            SELECT drug_name,evidence,status,min(event_date) AS first_observed_date,
            max(event_date) AS last_observed_date,count(*) AS source_rows,
            max(CASE WHEN first_seen=1 THEN record_id END) AS first_record,
            max(CASE WHEN last_seen=1 THEN record_id END) AS last_record
            FROM observed GROUP BY drug_name,evidence,status ORDER BY drug_name,evidence,status"""
        records.append(packet(db,'Dated medication evidence by drug, source type and recorded status',meds,params))
        fills = """WITH observed AS (SELECT drug_name,fill_date,record_ids,
            row_number() OVER(PARTITION BY drug_name ORDER BY fill_date,fill_id) first_seen,
            row_number() OVER(PARTITION BY drug_name ORDER BY fill_date DESC,fill_id DESC) last_seen
            FROM fill WHERE patient_id=:person AND fill_date BETWEEN :start AND :end)
            SELECT drug_name,min(fill_date) AS first_fill,max(fill_date) AS last_fill,
            max(CASE WHEN first_seen=1 THEN record_ids END) AS first_fill_records,
            max(CASE WHEN last_seen=1 THEN record_ids END) AS last_fill_records
            FROM observed GROUP BY drug_name ORDER BY drug_name"""
        records.append(packet(db,'Dated pharmacy dispensing by medication',fills,params))
    if relative:
        for item in records:
            item['source'] += f' ({start} through {end})'
        records[0]['outstanding'] = (f'The chart snapshot ends on {end}. Show the scope {start} through {end}, '
            'the latest paired BP in each observed year and the documented medication evidence types. '
            'A recorded order or fill alone cannot establish use.')
    return records


def chart_timeline(first_year, last_year, records):
    """Render each observed value with its own date. Keep what the notes say distinct from fills."""
    pressure, a1c, fills = records[:3]
    sections = [f'Your chart from {first_year} through {last_year}.']
    if pressure['rows']:
        readings = [f'{day} ({systolic:g}/{diastolic:g} mmHg)' for day,systolic,diastolic,_ in pressure['rows']]
        sections.append('Last paired blood pressure for each year with a reading: ' + ', '.join(readings) + '.')
    else:
        sections.append('No paired blood pressure was recorded in this period.')
    if a1c['rows']:
        for first, before, _, last, after, _, change in a1c['rows']:
            direction = 'decreased' if change < 0 else 'increased' if change > 0 else 'was unchanged'
            sections.append(f'Your finalized A1c {direction}, from {before:g}% on {first} to {after:g}% on {last}.')
    else:
        sections.append('The chart has no finalized A1c in this period to compare.')
    if fills['rows']:
        details = []
        for drug, _, first, last, *_ in fills['rows']:
            interval = f'first and last {first}' if first == last else f'first {first}, last {last}'
            details.append(f'{drug} ({interval})')
        sections.append('Your recorded blood-pressure or fluid medicine fills were ' + ', '.join(details) + '.')
    else:
        sections.append('No blood-pressure or fluid medicine fills were found in the requested period.')
    sections.append('A pharmacy fill establishes dispensing. It cannot establish whether you took the medicine.')
    if any(item.get('excerpts') for item in records):
        sections.append('The dated note excerpts below show what you reported about use at particular visits. '
                        'They cannot confirm every dose or continuous use between visits.')
    return ' '.join(sections)


def patient_filter(ids,params):
    keys=[]
    for i,pid in enumerate(ids):
        key='person'+str(i);params[key]=pid;keys.append(':'+key)
    return ','.join(keys)


def hf_tables(question,db,spec,practices):
    days,years=dates_in(question)
    start,end=spec['note_start'],spec['note_end']
    indices=spec['supply_dates']
    if not (isinstance(indices,list) and 0<len(indices)<=8 and set([start,end,*indices])<=days and start<=end):
        raise ValueError('Use stated dates for the note interval and each distinct fill-coverage date.')
    threshold=spec['ef_at_most']
    if type(threshold) not in (int,float) or not 0<threshold<=100 or not re.search(r'(?<!\d)'+re.escape(f'{threshold:g}')+r'\s*%',question):
        raise ValueError('The numerical EF threshold must occur in the question.')
    params={'start':start,'end':end,'threshold':threshold}
    marks=patient_filter(practices,params)
    base="""WITH panel AS (SELECT patient_id,pcp_practice_id FROM patient WHERE upper(pcp_practice_id) IN ("""+marks+""")),
        ranked AS (SELECT p.*,f.value ef_percent,f.event_date ef_date,f.record_id ef_note_id,
        row_number() OVER(PARTITION BY p.patient_id ORDER BY f.event_date DESC,n.available_date DESC,f.record_id DESC) seq
        FROM panel p JOIN note_fact f ON f.patient_id=p.patient_id JOIN clinical_note n ON n.record_id=f.record_id AND n.patient_id=p.patient_id
        WHERE f.fact_type='ejection_fraction' AND typeof(f.value) IN ('integer','real') AND f.stream='notes'
        AND coalesce(f.negated,0)=0 AND f.experiencer='patient' AND f.temporality='current'
        AND f.event_date BETWEEN :start AND :end AND n.available_date<=:end),
        cohort AS (SELECT e.*, (SELECT c.record_id FROM condition c WHERE c.patient_id=e.patient_id
        AND (c.icd10 LIKE 'I50%' OR c.concept IN ('heart_failure','heart_failure_reduced_ef'))
        AND coalesce(c.is_diagnosis,1)=1 AND coalesce(c.diagnosis_date,c.event_date,c.recorded_date)<=:end
        AND c.available_date<=:end ORDER BY c.available_date DESC,c.record_id LIMIT 1) diagnosis_id
        FROM ranked e WHERE seq=1 AND ef_percent<=:threshold)"""
    scope=packet(db,'Eligible patients on the named PCP rosters',base+"""
        SELECT patient_id,pcp_practice_id,ef_percent,ef_date,ef_note_id,diagnosis_id FROM cohort
        WHERE diagnosis_id IS NOT NULL ORDER BY patient_id""",params)
    bounds=[]
    for i,day in enumerate(sorted(set(indices))):
        key='day'+str(i);params[key]=day;bounds.append('(:'+key+')')
    # Apply eligibility once. Coverage dates are a separate dimension of the same patient set.
    mapping=','.join("('"+drug+"','"+pillar+"')" for pillar,classes in clinical_tasks.PILLARS.items() for drug in classes)
    supply=base+', dates(review_date) AS (VALUES '+','.join(bounds)+'), drug_pillars(drug_class,pillar) AS (VALUES '+mapping+"""),
        pillars AS (SELECT DISTINCT pillar FROM drug_pillars),
        covered AS (SELECT DISTINCT f.patient_id,d.review_date,m.pillar,f.drug_name,f.fill_date,
        date(f.fill_date,'+'||(f.days_supply-1)||' days') AS inclusive_end,f.record_ids
        FROM cohort c JOIN fill f ON f.patient_id=c.patient_id JOIN drug_pillars m ON m.drug_class=f.drug_class
        JOIN dates d ON d.review_date BETWEEN f.fill_date AND date(f.fill_date,'+'||(f.days_supply-1)||' days')
        WHERE c.diagnosis_id IS NOT NULL AND f.days_supply>0 AND EXISTS (
        SELECT 1 FROM json_each(f.supply_evidence) x JOIN record r ON r.record_id=json_extract(x.value,'$.record_id')
        AND r.patient_id=f.patient_id WHERE r.available_date<=d.review_date AND json_extract(x.value,'$.days_supply')=f.days_supply))
        SELECT c.patient_id,d.review_date,p.pillar,CASE WHEN f.patient_id IS NULL THEN 'no covering recorded fill'
        ELSE 'recorded supply' END AS coverage,f.drug_name,f.fill_date,f.inclusive_end,f.record_ids
        FROM cohort c CROSS JOIN dates d CROSS JOIN pillars p LEFT JOIN covered f
        ON f.patient_id=c.patient_id AND f.review_date=d.review_date AND f.pillar=p.pillar
        WHERE c.diagnosis_id IS NOT NULL ORDER BY c.patient_id,d.review_date,p.pillar,f.fill_date"""
    out=[scope,packet(db,'Pillar supply at each review date; supply does not establish use or discontinuation',supply,params)]
    note_year=spec.get('decision_note_year')
    # Preserve an explicit note-year requirement even if the planner omits its optional slot.
    stated=re.search(r'\b(20\d{2})\s+(?:clinical |patient |pharmacy |cardiology )?notes?\b',question,re.I)
    if stated:
        note_year=stated[1]
    if note_year and str(note_year) in years and scope['rows']:
        ids=[r[0] for r in scope['rows']]
        args={'begin':str(note_year)+'-01-01','through':min(str(note_year)+'-12-31',max(indices))}
        people=patient_filter(ids,args)
        selector=f"""SELECT patient_id,record_id,event_date FROM clinical_note WHERE patient_id IN ({people})
        AND event_date BETWEEN :begin AND :through AND available_date<=:through ORDER BY patient_id,event_date,record_id"""
        try:
            add_decision_notes(question,db,out,selector,args)
        except (ValueError,store.RecipeError) as exc:
            scope['outstanding']=str(exc)
    elif len(set(indices)) == 2:
        earlier, later = sorted(set(indices))
        supply_record = out[1]
        by_member = {}
        for member, day, pillar, coverage, drug, filled, end_date, _ in supply_record['rows']:
            supplies = by_member.setdefault(member, {}).setdefault(day, {}).setdefault(pillar, [])
            if coverage == 'recorded supply':
                supplies.append(f'{drug} filled {filled}, inclusive end {end_date}')
        changes = []
        for member, dates in by_member.items():
            for pillar, fills in dates[earlier].items():
                if fills and not dates[later][pillar]:
                    changes.append(f'{member} had {pillar} supply on {earlier} ({", ".join(fills)}) and no covering recorded fill on {later}.')
        summary = (f'The same {len(scope["rows"])} eligible patients on the requested PCP rosters were assessed on '
                   f'{earlier} and {later}. ' + (' '.join(changes) if changes else 'No member lost recorded pillar coverage between those two dates.') +
                   ' The table shows each member and pillar at both dates, with the original fill dates and inclusive supply ends. '
                   'These observations cannot establish whether the patient or clinician stopped a drug.')
        supply_record['computed_report'] = summary
    return out


def add_decision_notes(question,db,out,selector,params,*,drugs=()):
    """Select bounded verbatim passages for a clinical interpretation, keeping all note IDs."""
    cols,rows=store.run(selector,params,db)
    if len(rows)>400:
        raise ValueError('The note interval requires the population note reader.')
    # Retrieve clinical source text first. Screen sentences as locators only; the reader
    # receives the selected original records and can check context, negation and timing.
    original=store.texts([row[1] for row in rows],db)
    medication=r'\bdos(?:e|ing)|\btitrat|\bincreas|\buptitrat|\bup-titrat'
    decision=r'defer|delay|hold|held|confirm|verif|clarif|tolerat|limit|unable|could not|did not|not increas|unchanged'
    if drugs:
        medication=r'\b(?:'+'|'.join(re.escape(word) for word in drugs)+r')\b'
        decision=r'reports?|states?|says|not (?:been |being )?(?:used|tak|restart)|taking|stopped|discontinued|adheren|missed'
    snippets={}
    for _,rid,_ in rows:
        body=original.get(rid,{}).get('text','')
        parts=[part.strip() for part in re.split(r'(?<=[.!?])\s+|\n',body)]
        spans=[part for part in parts if re.search(medication,part,re.I) and re.search(decision,part,re.I)]
        if spans:
            snippets[rid]=list(dict.fromkeys(spans))
    if drugs:
        # A chart history needs representative dated self-reports and changes in
        # what was reported. Never infer continuous adherence between two reports.
        endpoints={}
        for rid,spans in snippets.items():
            for span in spans:
                for drug in drugs:
                    if not re.search(r'\b'+re.escape(drug)+r'\b',span,re.I):
                        continue
                    state=('nonuse_or_uncertainty' if re.search(r'\bnot|stop|miss|unsure|uncertain',span,re.I) else 'use_report')
                    group=endpoints.setdefault((drug,state),[])
                    group.append(rid)
        selected_ids={rid for values in endpoints.values() for rid in (values[0],values[-1])}
        snippets={rid:v for rid,v in snippets.items() if rid in selected_ids}
    selected=list(snippets)
    args=dict(params)
    if selected:
        if len(selected)>35:raise ValueError('The selected decision notes require the population reader.')
        keys=[]
        for i,rid in enumerate(selected):
            key='note'+str(i);args[key]=rid;keys.append(':'+key)
        sql='SELECT * FROM ('+selector+') WHERE record_id IN ('+','.join(keys)+')'
    else:
        sql='SELECT * FROM ('+selector+') WHERE 0'
    title='Examples of first and last documented medication-use reports by ingredient and report type' if drugs else 'Records located for the dose-decision review'
    evidence=packet(db,title,sql,args,notes=True)
    evidence.update(excerpts=snippets,screened=len(rows),reader_task='Select the explicit current medication dose decision and the stated reason. Distinguish a deferred increase from a verified change or an unrelated statement about a medicine.')
    if drugs:
        evidence['reader_task']='Select the dated patient report of actual use, nonuse, or uncertainty for '+', '.join(drugs)+'. Distinguish a prescription from taking the medicine.'
    out.append(evidence)


def followup_tables(question,db,spec,people):
    anchors=spec['anchors'];drug=spec['drug'].casefold();lab=spec['lab_concept'].casefold();window=spec['window_days']
    days,_=dates_in(question)
    if (not isinstance(anchors,list) or not 0<len(anchors)<=16 or {a['patient'] for a in anchors}!=set(people)
            or any(a['date'] not in days for a in anchors)):
        raise ValueError('The patient and date of each index event must be supplied by the request.')
    if not re.fullmatch(r'[a-z][a-z -]{1,65}',drug) or drug not in question.casefold():
        raise ValueError('Use the requested medication name.')
    from . import chart_packets
    if lab not in chart_packets.measurements(question) or type(window) is not int or not 1<=window<=365:
        raise ValueError('Use the requested lab and interval.')
    from ..clinical.request_language import NUMBER_WORDS
    # Normalize a textual interval with the same language parser as the other clinical requests.
    interval=re.sub(r'\b('+'|'.join(NUMBER_WORDS)+r')\b',lambda m:NUMBER_WORDS[m[0]],question.casefold())
    if not re.search(r'\b'+str(window)+r'[- ]+days?\b',interval):
        raise ValueError('The requested follow-up interval must be identifiable.')
    params={'medicine':drug,'lab':lab,'days':window}
    binds=[]
    for i,item in enumerate(anchors):
        params['p'+str(i)]=item['patient'];params['d'+str(i)]=item['date'];binds.append(f'(:p{i},:d{i})')
    base='WITH requested(patient_id,plan_date) AS (VALUES '+','.join(binds)+"""), starts AS (
        SELECT DISTINCT a.patient_id,a.plan_date,n.record_id,n.encounter_id,t.evidence_text AS documented_plan
        FROM requested a JOIN note_therapy_change t ON t.patient_id=a.patient_id AND t.event_date=a.plan_date
        JOIN clinical_note n ON n.patient_id=a.patient_id AND n.record_id=t.record_id
        WHERE lower(t.target) LIKE '%'||:medicine||'%' AND t.action='start')"""
    out=[packet(db,'Medication start plan in the received note',base+' SELECT * FROM starts ORDER BY patient_id,plan_date',params,notes=True)]
    out.append(packet(db,'First recorded dispensing on or after the plan date',base+""", dispensing AS (
        SELECT s.*,f.fill_date,f.drug_name,f.record_ids,dense_rank() OVER(PARTITION BY s.record_id ORDER BY f.fill_date) pos
        FROM starts s LEFT JOIN fill f ON f.patient_id=s.patient_id AND f.fill_date>=s.plan_date
        AND lower(f.drug_name) LIKE '%'||:medicine||'%')
        SELECT DISTINCT patient_id,plan_date,record_id AS note_id,fill_date,drug_name,
        CAST(julianday(fill_date)-julianday(plan_date) AS INTEGER) days_to_fill,record_ids
        FROM dispensing WHERE pos=1 ORDER BY patient_id,fill_date""",params))
    out.append(packet(db,'Final lab, linked order, and relationship to the prescribing note',base+""", labs AS (
        SELECT m.patient_id,m.record_id,m.event_date,m.value_canonical,m.unit_canonical FROM measurement m
        WHERE concept=:lab AND value_canonical IS NOT NULL AND """+FINAL+""")
        SELECT s.patient_id,s.plan_date,s.record_id AS note_id,m.event_date AS lab_date,
        CAST(julianday(m.event_date)-julianday(s.plan_date) AS INTEGER) days_after_plan,
        m.value_canonical AS result,m.unit_canonical AS unit,m.record_id AS result_id,o.record_id AS order_id,
        o.event_date AS order_date,clinical_field(o.record_id,s.patient_id,'requested_tests_local') AS ordered_tests,
        s.encounter_id AS note_encounter,source_link_value(o.record_id,s.patient_id,'encounter_id') AS order_encounter,
        CASE WHEN o.record_id IS NULL THEN NULL ELSE EXISTS(SELECT 1 FROM link e WHERE
        (e.record_id=s.record_id AND e.target_record_id=o.record_id) OR (e.record_id=o.record_id AND e.target_record_id=s.record_id))
        END AS direct_note_order_link
        FROM starts s LEFT JOIN labs m ON m.patient_id=s.patient_id AND m.event_date>s.plan_date
        AND m.event_date<=date(s.plan_date,'+'||:days||' days')
        LEFT JOIN link l ON l.record_id=m.record_id AND l.field='laboratory_order_record_id'
        LEFT JOIN record o ON o.record_id=l.target_record_id AND o.patient_id=s.patient_id AND o.stream='laboratory_orders'
        ORDER BY s.patient_id,m.event_date,m.record_id""",params))
    return out


def claim_lineage(question, db):
    """Offer an executed annual version reconciliation with explicit parameters for the planner to check."""
    from . import aco
    q = question.casefold()
    if 'claim' not in q or not re.search(r'original.claim|replacem|predecessor|supersed', q):
        return []
    if not re.search(r'current', q) or not re.search(r'final[- ]paid', q):
        return []
    days, years = dates_in(question)
    types = [v for v in ('professional','institutional') if v in q]
    membership = aco.requested_event_membership(question, db)
    if days or len(years) != 1 or len(types) != 1 or not membership or len(membership['named_payers']) != 1:
        return []
    if not db.execute("SELECT 1 FROM sqlite_temp_master WHERE name='ask_claim_predecessor'").fetchone():
        return []
    year = int(next(iter(years)))
    params = dict(start=f'{year}-01-01', end=f'{year+1}-01-01', payer=membership['named_payers'][0], kind=types[0])
    sql = """WITH scoped AS (
      SELECT v.*, CASE WHEN found_predecessor_id IS NOT NULL AND predecessor_type=:kind
                     AND predecessor_status='superseded_by_replacement' THEN 1 ELSE 0 END AS linked
      FROM ask_claim_predecessor v JOIN ask_member_period m
        ON m.patient_id=v.patient_id AND m.attribution_payer_id=v.payer_id
       AND m.attribution_month=substr(v.service_from,1,7)
      WHERE v.service_from>=:start AND v.service_from<:end AND v.payer_id=:payer
        AND v.claim_type=:kind AND v.final_status='paid' AND v.version_status='current' AND v.counts_in_metrics=1
    ) SELECT count(*) AS attributed_replacements_with_original_id,
       count(DISTINCT replacement_id) AS distinct_replacements,
       count(*) FILTER (WHERE linked=1) AS linked_superseded_claims,
       count(paid_change_cents) FILTER (WHERE linked=1) AS both_amounts_known,
       count(*) FILTER (WHERE linked=1 AND paid_change_cents>0) AS paid_higher,
       count(*) FILTER (WHERE linked=1 AND paid_change_cents<0) AS paid_lower,
       count(*) FILTER (WHERE linked=1 AND paid_change_cents=0) AS paid_equal,
       sum(paid_change_cents) FILTER (WHERE linked=1) AS signed_change_cents,
       round((sum(paid_change_cents) FILTER (WHERE linked=1))/100.0,2) AS signed_change_dollars FROM scoped"""
    table = packet(db, f'{year} {params["payer"]} current final-paid {types[0]} replacements, attributed in service month', sql, params)
    row = table['rows'][0]
    if row[0] != row[1]:
        return []  # Ambiguous source IDs must be investigated before summing changes.
    table['computed_report'] = (f'Among {row[0]} distinct {types[0]} replacement claims with a received original ID, '
        f'{row[2]} linked to a superseded {types[0]} claim for the same patient and payer. '
        f'{row[3]} linked pairs had both paid amounts recorded. Of those, {row[4]} were higher, '
        f'{row[5]} lower and {row[6]} equal. ' +
        (f'The signed change was {row[8]:+,.2f} US dollars.' if row[8] is not None else 'No signed dollar change can be calculated from recorded pairs.') +
        f' Counts use {params["payer"]} attribution in the replacement service month during {year}.')
    return [table]


def selected_patient_sources(question, db, people):
    """Collect small original-source tables for a named patient and their referenced note."""
    from . import chart_packets, note_selection
    if len(people)!=1 or not re.search(r'\b(?:notes?|visit summaries|discharge summar\w*|document\w*)\b',question,re.I):
        return []
    # Do not replace the semantic planner for a question that has not named
    # either a note ID or a bounded set of dates. A quoted note ID is accepted
    # only if it belongs to the same patient in this scoped connection.
    params={'subject':people[0]}
    ids=set(re.findall(r'\b[A-Za-z0-9]+-R-[A-Za-z0-9]+\b',question))
    if len(ids)==1:
        params['record_id']=ids.pop()
        query='SELECT record_id,patient_id,event_date,document_type,source FROM document WHERE record_id=:record_id AND patient_id=:subject'
        cols,rows=store.run(query,params,db)
        if len(rows)!=1:
            return []
        anchor=dict(sql=query,params=dict(params),columns=cols,rows=rows)
    else:
        anchors=note_selection.anchored_notes(question,db,people)
        if not anchors or len(anchors[0]['rows'])>3:
            return []
        anchor=anchors[0]
    note={**anchor,'source':'Original note candidates for the named patient and supplied identifier or dates. Keep only the relevant note and its source date.',
          'bound':True,'review_notes':True,'input_only':True}
    params={'subject':people[0]}
    analytes=chart_packets.measurements(question)
    out=[]
    def collect_small(sql, explanation):
        columns, rows = store.run(sql+' LIMIT 33',params,db)
        if len(rows)<=32 and len(json.dumps(rows,default=str).encode())<=6500:
            out.append(dict(sql=sql,params=params,columns=columns,rows=rows,bound=True,review_notes=False,
                            input_only=True,source=explanation))
    if re.search(r'\b(?:appointments?|booked|rescheduled|kept)\b',question,re.I):
        fields={row[1] for row in db.execute('PRAGMA table_info(appointment)')}
        cols=[c for c in ('appointment_id','scheduled_date','booked_date','final_status','kept','purpose') if c in fields]
        if {'patient_id','appointment_id','scheduled_date'}<=fields:
            collect_small('SELECT '+','.join(cols)+' FROM appointment WHERE patient_id=:subject ORDER BY scheduled_date,appointment_id',
                          'Complete booked appointment history for this patient. Check the requested scheduled dates and reported kept status. It cannot establish appointments outside the received source.')
    if not analytes and re.search(r'\b(?:tests?|labs?|results?|specimens?)\b',question,re.I):
        fields={row[1] for row in db.execute('PRAGMA table_info(measurement)')}
        if {'patient_id','concept','name','loinc','event_date'}<=fields:
            collect_small('SELECT concept,name,loinc,count(*) AS recorded_results,min(event_date) AS first_date,'
                          'max(event_date) AS last_date FROM measurement WHERE patient_id=:subject '
                          'GROUP BY concept,name,loinc ORDER BY concept,name,loinc',
                          'All distinct received test codes and names for this patient across dates. Absent tests have no matching structured measurement in this source. A listed test requires a dated lookup if the request is time-limited.')
    if analytes:
        values={f'measure{i}':name for i,name in enumerate(analytes)}
        fields={row[1] for row in db.execute('PRAGMA table_info(measurement)')}
        cols=[c for c in ('record_id','concept','name','event_date','recorded_date','available_date','result_current',
              'result_status','excluded_reason','value','value_text','value_censor','unit','reference_range','abnormal_flag','value_canonical','unit_canonical') if c in fields]
        if {'record_id','concept','patient_id','event_date'}<=fields:
            select='SELECT '+','.join(cols)+' FROM measurement WHERE patient_id=:subject AND concept IN ('+','.join(':'+k for k in values)+') ORDER BY event_date,record_id'
            args={**params,**values}
            columns, rows = store.run(select+' LIMIT 33',args,db)
            if len(rows)<=32 and len(json.dumps(rows,default=str).encode())<=6500:
                out.append(dict(sql=select,params=args,columns=columns,rows=rows,bound=True,review_notes=False,input_only=True,
                       source='All stored observations for this patient with mapped concepts '+', '.join(analytes)+'. Includes earlier and later observations, all statuses and units. Filter to the requested time and status. Other lab codes remain queryable.'))
    if re.search(r'\b(?:fills?|dispens\w*|refills?|days.suppl\w*)\b',question,re.I):
        fields={row[1] for row in db.execute('PRAGMA table_info(fill)')}
        cols=[c for c in ('fill_id','fill_date','drug_name','drug_class','days_supply','supply_end','gap_after_prev_supply','sources') if c in fields]
        if {'fill_id','patient_id','fill_date','drug_name'}<=fields:
            select='SELECT '+','.join(cols)+' FROM fill WHERE patient_id=:subject ORDER BY fill_date,fill_id'
            columns,rows=store.run(select+' LIMIT 33',params,db)
            if len(rows)<=32 and len(json.dumps(rows,default=str).encode())<=6500:
                out.append(dict(sql=select,params=params,columns=columns,rows=rows,bound=True,review_notes=False,input_only=True,
                       source='All observed dispensings for the named patient. Use the requested drug, date and supply window. Dispensing does not establish actual use.'))
        # A long fill history does not require paying the writer to page
        # through every weekly transaction to answer an existence question.
        # Keep the first and last observed dates and supply end by named drug.
        dates,unused_years=dates_in(question)
        interval=sorted(dates) if len(dates)==2 and re.search(r'\b(?:through|between|from)\b',question,re.I) else []
        for table,day,extra in (
            ('fill','fill_date','min(days_supply) AS shortest_recorded_supply,max(days_supply) AS longest_recorded_supply,max(supply_end) AS last_supply_end'),
            ('prescription','ordered_date','min(days_supply) AS shortest_order_supply,max(days_supply) AS longest_order_supply,max(last_fill_date) AS last_linked_fill')):
            needed={'patient_id','drug_name',day,'days_supply','supply_end' if table=='fill' else 'last_fill_date'}
            if not needed<={col[1] for col in db.execute('PRAGMA table_info('+table+')')}:
                continue
            args=dict(params)
            where=' WHERE patient_id=:subject'
            if interval:
                where+=' AND '+day+' BETWEEN :start AND :end'
                args.update(start=interval[0],end=interval[1])
            sql=('SELECT drug_name,count(*) AS source_records,min('+day+') AS first_date,max('+day+
                 ') AS last_date,'+extra+' FROM '+table+where+' GROUP BY drug_name ORDER BY drug_name')
            columns,rows=store.run(sql+' LIMIT 41',args,db)
            if len(rows)<=40:
                out.append(dict(sql=sql,params=args,columns=columns,rows=rows,bound=True,input_only=True,
                    source='Complete '+table+' history grouped by the drug as recorded, '+
                           ('between '+interval[0]+' and '+interval[1] if interval else 'across all received dates')+
                           '. Absence here only means no matching recorded event on this clock. Dispensing cannot establish actual use.'))
    return [note,*out] if out else []


def therapy_review_sources(question, db, people):
    """Supply independently observed dispensings, note decisions and findings for a named person."""
    if (len(people)!=1 or not re.search(r'\b(?:dispens\w*|fills?)\b',question,re.I)
            or not re.search(r'\b(?:therapy|therapies|medicine\w*|medication\w*|gdmt|pillars?)\b',question,re.I)
            or not re.search(r'\b(?:barriers?|reasons?|defer\w*|tolerat\w*|therapy change)\b',question,re.I)):
        return []
    params={'subject':people[0]}
    specs=[
        ('Dispensings by recorded class, across all received dates. A fill records dispensing only.',
         'SELECT drug_class,count(DISTINCT fill_id) AS fills,min(fill_date) AS first_fill,max(fill_date) AS last_fill,'
         'max(supply_end) AS latest_recorded_supply_end FROM fill WHERE patient_id=:subject GROUP BY drug_class'),
        ('Documented barriers with original assertion, timing and subject. An empty register does not rule out a reason in free text.',
         'SELECT gdmt_pillar,drug_class,barrier_type,assertion,negated,historical,hypothetical,experiencer,event_date,'
         'record_id,evidence_text FROM therapy_barrier WHERE patient_id=:subject ORDER BY event_date,record_id'),
        ('Recorded therapy decisions including deferred changes, their reasons and source passages.',
         'SELECT event_date,action,target,drug_class,reason,reason_source,record_id,evidence_text '
         'FROM note_therapy_change WHERE patient_id=:subject ORDER BY event_date,record_id'),
    ]
    ef_requested=bool(re.search(r'\b(?:lvef|hfref|ef|ejection fraction)\b',question,re.I))
    if ef_requested:
        specs.append(('Reported ventricular function, with original qualifiers. Report the measured value and any explicit '
                      'clinical characterization separately. A number alone cannot show that a clinician established a particular diagnosis.',
                      "SELECT event_date,record_id,value,unit,negated,temporality,experiencer,evidence_text FROM note_fact "
                      "WHERE patient_id=:subject AND fact_type='ejection_fraction' ORDER BY event_date,record_id"))
    found=[]
    for title,sql in specs:
        cols,rows=store.run('SELECT * FROM ('+sql+') LIMIT 41',params,db)
        if len(rows)<=40 and len(json.dumps(rows,default=str))<6500:
            found.append(dict(sql=sql,params=params,columns=cols,rows=rows,bound=True,input_only=True,source=title))
    # Use one copy of each original for document interpretation. Distinct notes
    # retain distinct identities even if they quote the same echo.
    locators=["SELECT record_id FROM note_therapy_change WHERE patient_id=:subject"]
    if ef_requested:
        locators.append("SELECT record_id FROM note_fact WHERE patient_id=:subject AND fact_type='ejection_fraction'")
    select=('SELECT patient_id,record_id,event_date FROM clinical_note WHERE patient_id=:subject AND record_id IN ('+
            ' UNION '.join(locators)+') ORDER BY event_date,record_id')
    cols,rows=store.run(select+' LIMIT 9',params,db)
    if 0<len(rows)<=8:
        found.append(dict(sql=select,params=params,columns=cols,rows=rows,bound=True,input_only=True,review_notes=True,
                          reader_task=question,source='Original notes for the selected patient and recorded therapy or function findings'))
    return found


def warehouse_tables(question,db,steps):
    """A planner binds semantic roles to the question's own literals, never to an answer key."""
    try:
        lineage = claim_lineage(question, db)
        if lineage:
            return lineage
        named = named_ckd_review(question, db)
        if named:
            return named
        clinic=next_clinic(question,db)
    except (ValueError,store.RecipeError) as exc:
        ask_context.remember('source_binding_unresolved',{'reason':str(exc)[:300]})
        clinic=[]
    if clinic:
        return clinic
    practices=practitioners(question)
    people=list(dict.fromkeys(p.upper() for p in patient_ids.NAMED_FORMAT.findall(question)))
    q=question.casefold()
    if practices and re.search(r'hfref|lvef|ejection fraction',q) and re.search(r'fill|suppl',q) and re.search(r'pillars?|gdmt',q):
        operator=hf_tables;subjects=practices
        form='{"note_start":"YYYY-MM-DD","note_end":"YYYY-MM-DD","ef_at_most":number,"supply_dates":["YYYY-MM-DD"],"decision_note_year":null or integer}'
        task=('Only use this operation for a PCP roster, documented heart failure, latest numeric LVEF in a patient note, '
              'an inclusive upper EF threshold, and a fill-supply assessment on one or more dates. '
              'Use the end of the EF eligibility interval for its record-availability cutoff. A supplied second review date applies to fills, not to cohort membership. '
              'Use decision_note_year only for an explicitly requested calendar year for dose decisions.')
    elif people and re.search(r'notes?|plans?',q) and re.search(r'fill|dispens',q) and re.search(r'final',q) and re.search(r'after',q):
        operator=followup_tables;subjects=people
        form='{"anchors":[{"patient":"exact ID","date":"YYYY-MM-DD"}],"drug":"drug name","lab_concept":"normalized lab name","window_days":integer}'
        task=('Only use this operation for a note documenting a medication start for each named patient on a specified date, '
              'first subsequent dispensing, and finalized lab results within a specified number of days after the plan. '
              'Preserve the original association of each patient to the date. It also supports order and panel linkage.')
    else:
        return selected_patient_sources(question,db,people) or therapy_review_sources(question,db,people)
    system=('Bind parameters for a read-only evidence operation. '+task+' The original question may request additional outputs. '
            'Return '+form+' only when this operation applies. Otherwise return {}. Do not answer the question.')
    try:
        text,step=models._claude(models.SLM,system,question,timeout=50,effort='low')
    except models.ProviderUnavailable as exc:
        ask_context.remember('source_binding_unresolved',{'reason':str(exc)[:300]})
        return []
    steps.append({**step,'tier':'source binding'})
    try:
        spec=models._json(text)
        if not spec:return []
        tables=operator(question,db,spec,subjects)
    except (ValueError,KeyError,TypeError,store.RecipeError) as exc:
        ask_context.remember('source_binding_unresolved',{'reason':str(exc)[:300]})
        return []
    ask_context.remember('bound_clinical_sources',{'source_parameters':spec,'subjects':subjects,
        'sources':[t['source'] for t in tables]})
    return tables


def visible_evidence(records):
    """Only findings from scoped source operations are human-facing, never speculative model queries."""
    result=[]
    for r in records:
        if r.get('bound') and not r.get('scope_check_required') and not r.get('input_only'):
            result.append({'title':r['source'],'columns':r['columns'],'rows':r['rows']})
    return result


def ckd_evidence(db, base, params):
    """Use the same as-of stages, supply and prior specialty encounters for any bound set of people."""
    work=base+""", stages AS (
        SELECT c.*,row_number() OVER(PARTITION BY c.patient_id ORDER BY c.event_date DESC,c.record_id DESC) seq
        FROM condition c JOIN people USING(patient_id) WHERE c.icd10 LIKE 'N18%' AND c.event_date<=:cutoff
        AND c.available_date<=:cutoff AND (c.is_diagnosis=1 OR (c.source_table='conditions' AND
        clinical_field(c.record_id,c.patient_id,'verification_status')='confirmed'))),
        meds AS (SELECT f.*,row_number() OVER(PARTITION BY f.patient_id ORDER BY f.fill_date DESC,f.fill_id DESC) seq
        FROM fill f JOIN people USING(patient_id) WHERE f.drug_class='sglt2_inhibitor' AND f.days_supply>0 AND :cutoff BETWEEN
        f.fill_date AND date(f.fill_date,'+'||(f.days_supply-1)||' days') AND EXISTS (SELECT 1 FROM json_each(f.supply_evidence) x
        JOIN record r ON r.record_id=json_extract(x.value,'$.record_id') AND r.patient_id=f.patient_id
        WHERE r.available_date<=:cutoff AND json_extract(x.value,'$.days_supply')=f.days_supply)),
        neph AS (SELECT v.*,row_number() OVER(PARTITION BY v.patient_id ORDER BY v.event_date DESC,v.encounter_id DESC) seq
        FROM visit v JOIN people USING(patient_id) JOIN clinician c ON v.attending_clinician_id=c.clinician_id
        WHERE v.status='completed' AND v.available_date<=:cutoff AND v.event_date<=:cutoff
        AND lower(c.specialty) IN ('nephrology','pediatric nephrology'))
        SELECT p.patient_id,s.icd10 AS latest_confirmed_ckd_code,s.event_date AS stage_date,s.record_id AS stage_record,
        CASE WHEN s.icd10 IS NULL THEN NULL WHEN replace(s.icd10,'.','') IN ('N1832','N184','N185','N186') THEN 1 ELSE 0 END AS stage_g3b_plus,
        m.drug_name AS sglt2i_covering_fill,m.fill_date,m.record_ids AS fill_records,
        n.event_date AS completed_nephrology,n.encounter_id AS nephrology_visit,
        CASE WHEN :months IS NULL THEN NULL WHEN n.event_date>=date(:cutoff,:months) THEN 1 ELSE 0 END AS nephrology_within_lookback,
        date(m.fill_date,'+'||(m.days_supply-1)||' days') AS supply_through
        FROM people p LEFT JOIN stages s ON s.patient_id=p.patient_id AND s.seq=1 LEFT JOIN meds m ON m.patient_id=p.patient_id
        AND m.seq=1 LEFT JOIN neph n ON n.patient_id=p.patient_id AND n.seq=1 ORDER BY p.patient_id"""
    return packet(db,'Recorded CKD stage, SGLT2i dispensing and latest completed nephrology encounter',work,params)


def named_ckd_review(question, db):
    q = question.casefold()
    if not (('ckd' in q or 'kidney' in q) and 'sglt2' in q and 'nephrol' in q):
        return []
    people = sorted(set(patient_ids.NAMED_FORMAT.findall(question.upper())))
    days, _ = dates_in(question)
    from .followup import month_window
    months = month_window(q)
    if not 1 <= len(people) <= 30 or len(days) != 1 or not months:
        return []
    params = {f'person{i}':p for i,p in enumerate(people)}
    literals = ','.join(':'+k for k in params)
    params.update(cutoff=days.pop(), months=f'-{months} months')
    base = 'WITH people AS (SELECT DISTINCT patient_id FROM patient WHERE patient_id IN ('+literals+'))'
    table = ckd_evidence(db, base, params)
    if {row[0] for row in table['rows']} != set(people):
        return []
    lines = []
    for patient,code,stage_day,stage_id,_,drug,fill_day,_,visit,visit_id,in_window,supply_end in table['rows']:
        flags = [name for name, missing in (('SGLT2 inhibitor supply',not drug),('nephrology follow-up',not in_window)) if missing]
        stage = f'{code} on {stage_day} ({stage_id})' if code else 'no confirmed stage located'
        fill = f'{drug} dispensed {fill_day}, supply through {supply_end}' if drug else 'no recorded covering SGLT2 inhibitor fill'
        specialist = f'{visit} ({visit_id})' if visit else 'none found through the review date'
        lines.append(f'{patient}. Latest confirmed structured CKD code: {stage}. Medication: {fill}. Latest completed nephrology visit: {specialist}. Recorded gaps: '+(', '.join(flags) if flags else 'none')+'.')
    table['computed_report'] = (f'As of {params["cutoff"]}, using a {months}-month follow-up window. '+
                                ' '.join(lines)+' Dispensing shows recorded supply. Actual use and care outside these records remain unknown.')
    if re.search(r'\b(?:documented|notes?|narratives?)\b',q):
        search = base + """ SELECT n.record_id,n.patient_id,n.event_date,n.available_date
          FROM people p JOIN clinical_note n ON n.patient_id=p.patient_id
          WHERE n.event_date<=:cutoff AND n.available_date<=:cutoff AND lower(coalesce(n.note_status,'')) NOT IN ('draft','void')"""
        _,rows = store.run(search+' ORDER BY n.event_date DESC,n.record_id LIMIT 401',params,db)
        # Screen originals via the authorized note reader. Candidates retain their
        # dates and identities. A lexical match cannot establish clinical stage.
        if len(rows)>400:
            table['outstanding']='Documented disease stage still requires review of the original notes.'
            return [table]
        docs = store.texts([r[0] for r in rows],db)
        latest, selected = {}, []
        for rid,person,day,_ in rows:
            body=docs.get(rid,{}).get('text','')
            if (day>=latest.get(person,'') and re.search(r'\b(?:ckd|chronic kidney disease)\b',body,re.I)
                    and re.search(r'\b(?:stage|g[1-5][ab]?)\b',body,re.I)):
                latest[person]=day
                selected.append(rid)
        if not selected or len(selected)>12:
            table['outstanding']='The bounded note selection did not resolve the latest documented CKD stage.'
            return [table]
        args={**params, **{f'note{i}':rid for i,rid in enumerate(selected)}}
        names=','.join(':note'+str(i) for i in range(len(selected)))
        notes=packet(db,'Latest available notes mentioning kidney disease and stage',
                     search+' AND n.record_id IN ('+names+') ORDER BY n.patient_id,n.record_id',args,notes=True)
        notes['reader_task'] = 'Which CKD stage does this note document for this patient, and does it describe current or historical disease?'
        notes['outstanding'] = 'Check stage in the dated clinical text and report its source. The structured diagnosis date can differ.'
        return [table,notes]
    return [table]


def needs_clinician_identity(question):
    text = question.casefold()
    return (bool(re.search(r"\b(?:my (?:next )?(?:(?:ckd|hf|heart failure|diabetes|kidney)\s+)?(?:patients|clinic|schedule|appointments|panel)|patients i(?: am|.m| will be) seeing)\b",text))
            and bool(re.search(r'\b(?:tomorrow|next (?:clinic|day|appointment)|following day)\b',text))
            and not re.search(r'\b(?:wh-clin-|dr[. ]+\w+|doctor [a-z]+|clinician (?:name|id)\s+\w+)',text))


def next_clinic(question,db):
    """Reconstruct booked work as known by the cutoff, then join dated CKD, fill and visit evidence."""
    q=question.casefold()
    if not (re.search(r'next\b.{0,25}(clinic|appointment|scheduled)|\btomorrow\b',q) and re.search(r'ckd|kidney',q)
            and 'sglt2' in q and 'nephrol' in q):
        return []
    owners=set(re.findall(r'\bWH-CLIN-[a-z0-9-]*[a-z0-9]\b',question,re.I))
    practices=set(PRACTICE.findall(question))
    days,_=dates_in(question)
    from .followup import month_window
    months = month_window(q)
    if len(owners)!=1 or len(practices)>1 or len(days)>1 or ('month' in q and months is None):
        return []
    if not days and dates_in(question)[1]:
        return []
    params={'owner':owners.pop(),'cutoff':days.pop() if days else store.as_of(db),
            'months':f'-{months} months' if months else None}
    scope='clinician_id=:owner COLLATE NOCASE'
    if practices:
        params['practice']=practices.pop()
        scope+=' AND organization_id=:practice COLLATE NOCASE'
    # A cancellation or move can have a different clinician or schedule date. Rank
    # all versions of qualifying appointment IDs before assigning the final roster.
    base="""WITH candidates AS MATERIALIZED (SELECT DISTINCT patient_id,appointment_id FROM ask_schedule_event
        WHERE available_date<=:cutoff AND scheduled_date>:cutoff AND """+scope+"""), versions AS (
        SELECT e.*,row_number() OVER(PARTITION BY e.patient_id,e.appointment_id ORDER BY e.available_date DESC,
        e.event_date DESC,e.record_id DESC) seq FROM candidates c JOIN ask_schedule_event e
        ON e.patient_id=c.patient_id AND e.appointment_id=c.appointment_id WHERE e.available_date<=:cutoff),
        booked AS (SELECT * FROM versions WHERE seq=1 AND lower(status)='booked' AND scheduled_date>:cutoff AND """+scope+"""),
        roster AS (SELECT * FROM booked WHERE scheduled_date=(SELECT min(scheduled_date) FROM booked))"""
    if 'tomorrow' in q:
        base = base.replace('scheduled_date=(SELECT min(scheduled_date) FROM booked)', "scheduled_date=date(:cutoff,'+1 day')")
    appointments=packet(db,'Next clinic day and bookings visible at the cutoff',base+""" SELECT scheduled_date,patient_id,
        appointment_id,clinician_id,organization_id,available_date,record_id AS booking_record FROM roster ORDER BY patient_id""",params)
    worklist = ckd_evidence(db, base+', people AS (SELECT DISTINCT patient_id FROM roster)', params)
    booking_rows = appointments['rows']
    if booking_rows:
        day = booking_rows[0][0]
        schedule = (f'The next recorded clinic day for {params["owner"]} was {day}. '
                    f'Booked appointments: {len(booking_rows)}. Distinct patients booked: {len(worklist["rows"])}.')
    else:
        schedule = f'No future booked clinic day for {params["owner"]} was found in the records visible at the cutoff.'
    if not months or 'tomorrow' in q:
        worklist['outstanding'] = ('Show the exact appointment date and latest recorded nephrology visit. '
            'A referral or earlier visit alone cannot establish ongoing follow-up. Apply the requested '
            'intersection of medication and nephrology findings and retain unknowns.')
        return [appointments, worklist]
    gaps = []
    both = 0
    for row in worklist['rows']:
        patient, code, stage_date, _, eligible, drug, _, _, _, _, visit, _ = row
        if eligible != 1 or (drug and visit):
            continue
        flags = []
        if not drug:
            flags.append('no recorded SGLT2 inhibitor fill covering the cutoff')
        if not visit:
            flags.append(f'no recorded completed nephrology visit in the preceding {months} months')
        both += len(flags) == 2
        gaps.append(f'{patient} ({code}, documented {stage_date}): ' + ' and '.join(flags) + '.')
    worklist['computed_report'] = (
        f'As of {params["cutoff"]}, {schedule[0].lower() + schedule[1:]} '
        f'Patients with confirmed CKD G3b or worse and at least one of the two recorded gaps: {len(gaps)}. '
        f'Patients with both gaps: {both}. ' + ' '.join(gaps) +
        ' The booking records establish scheduling only. Attendance after the cutoff was unknown.')
    return [appointments, worklist]


def finalized_measurement_request(question):
    """Admit only a single dated, named-patient lookup fully expressed by these fields."""
    from ..clinical.local_compiler import MEASUREMENT_ALIAS_ORDER
    people = set(patient_ids.NAMED_FORMAT.findall(question.upper()))
    dates, _ = dates_in(question)
    if len(people) != 1 or len(dates) != 1:
        return None
    text = patient_ids.NAMED_FORMAT.sub(' ', question.casefold())
    if not (re.search(r'\b(?:latest|most recent)\b',text) and re.search(r'\bfinal(?:ized|ised)?\b',text)
            and re.search(r'\b(?:before|prior to)\b',text)):
        return None
    # Removing the date as one unit keeps unrelated thresholds, ranges and counts visible.
    text = re.sub(r'\b(?:19|20)\d\d-\d\d-\d\d\b|\b(?:'+MONTH+r')\.?\s+\d{1,2}(?:st|nd|rd|th)?[,]?\s+(?:19|20)\d\d\b',' ',text)
    concepts = []
    for concept, names in MEASUREMENT_ALIAS_ORDER:
        text, hits = re.subn(r'(?<!\w)'+re.escape(names[0])+r'(?!\w)',' ',text)
        if hits and concept not in concepts:
            concepts.append(concept)
    vocabulary = set('for my on previsit pre visit appointment patient what were was are is the latest most recent finalized finalised final result results lab labs laboratory measurement measurements available visible before prior to at which date dates units unit and in use chart as we could have seen it that morning please show me give their with of'.split())
    if not concepts or set(re.findall(r'[\w]+',text))-vocabulary or re.search(r'[<>=/%]',text):
        return None
    return people.pop(), dates.pop(), concepts


def finalized_measurements(db, scope):
    patient, cutoff, concepts = scope
    if cutoff > store.as_of(db):
        return None
    params = {'patient':patient,'cutoff':cutoff}
    params.update({f'lab{i}':concept for i,concept in enumerate(concepts)})
    names = ','.join(':lab'+str(i) for i in range(len(concepts)))
    sql = f"""WITH eligible AS (
        SELECT m.*, dense_rank() OVER(PARTITION BY m.concept ORDER BY m.event_date DESC) AS recent
        FROM measurement m WHERE m.patient_id=:patient AND m.concept IN ({names})
        AND m.event_date<:cutoff AND m.available_date<:cutoff
        AND lower(m.result_status) IN ('final','corrected','amended')
        AND ((m.result_current=1 AND m.excluded_reason IS NULL) OR
            EXISTS (SELECT 1 FROM measurement successor WHERE successor.record_id=m.superseded_by_record_id
                    AND successor.patient_id=m.patient_id AND successor.available_date>=:cutoff
                    AND (m.excluded_reason IS NULL OR lower(m.excluded_reason)='superseded'))))
        SELECT patient_id,concept,name,event_date,available_date,value,value_censor,unit,record_id
        FROM eligible WHERE recent=1 ORDER BY concept,record_id"""
    table = packet(db, 'Latest finalized results available before the visit date',sql,params)
    # A missing, non-numeric, or unitless result needs the broader source reader.
    if ({r[1] for r in table['rows']} != set(concepts) or
            any(r[5] is None or not r[7] or r[6] not in (None,'','=','eq') for r in table['rows'])):
        return None
    findings = [f'{name or concept}: {value:g} {unit} on {day} (available {available}).'
                for _,concept,name,day,available,value,_,unit,_ in table['rows']]
    table['computed_report'] = f'For {patient}, using results available before {cutoff}: '+' '.join(findings)
    return table
