"""Warehouse projections for explicit index populations. Ask checks the complete question
against the computed scope before presenting a projection as the final answer."""
import calendar
from datetime import date
import re

from ..clinical import clinical_tasks, patient_ids
from . import aco, bound_evidence, store


def calendar_period(question):
    """A single named calendar year, month, or inclusive range of months in one year."""
    text = question.casefold()
    years = set(re.findall(r'\b(?:19|20)\d{2}\b', text))
    if len(years) != 1 or re.search(r'\bfiscal|rolling|year.to.date|\b(?:last|past) \d+|\d{4}-\d{2}',text):
        return None
    year = int(years.pop())
    months = bound_evidence.calendar_months(text)
    if len(months) > 2 or (len(months) == 2 and months[0] >= months[1]):
        return None
    if len(months)==2 and not re.search(r'\b(?:'+bound_evidence.MONTH+r')\s+(?:through|to|and|[-–])\s+(?:'+bound_evidence.MONTH+r')\b',text):
        return None
    first,last = (months[0],months[-1]) if months else (1,12)
    return date(year,first,1).isoformat(),date(year,last,calendar.monthrange(year,last)[1]).isoformat()


def analytes(question):
    from ..clinical.local_compiler import MEASUREMENT_ALIAS_ORDER
    names = []
    for concept,aliases in MEASUREMENT_ALIAS_ORDER:
        term = re.escape(aliases[0]) + ('' if aliases[0].endswith('s') else 's?')
        question,hits = re.subn(r'(?<!\w)'+term+r'(?!\w)',' ',question,flags=re.I)
        if hits and concept not in names:
            names.append(concept)
    return names


def projection(db, scope, sql, params, interpretation=''):
    source = bound_evidence.packet(db,scope,sql,params)
    source['structured_fields'] = list(source['columns'])
    source['scope_check_required'] = True
    if interpretation:
        source['interpretation'] = interpretation
    return [source]


def index_projection(question, db, period):
    """The same index supplies event counts, distinct-person denominators and subsequent lab windows."""
    text = question.casefold()
    params = {'start':period[0], 'end':period[1]}
    if not re.search(r'\binpatient\b',text) or not re.search(r'discharg',text):
        return []
    from .clinical_packets import return_window_counts
    windows = return_window_counts(question, db)
    if windows:
        return windows
    diagnosis = clinical_codes(question, params)
    if not diagnosis:
        return []
    index = ('WITH idx AS (SELECT visit_group_id,patient_id,end_date FROM visit_group '
             'WHERE has_inpatient=1 AND discharge_known=1 AND end_date BETWEEN :start AND :end AND '+diagnosis+')')
    scope = (f'Known inpatient discharges between {period[0]} and {period[1]}, all sites and dispositions. '
             'Principal diagnosis code prefixes '+', '.join(v[:-1] for k,v in params.items() if k.startswith('code'))+'. ')
    concepts = analytes(question)
    if len(concepts)==1 and re.search(r'\b(?:final\w*|current)\b',text):
        window = re.search(r'\b(?:days?\s+(\d+)\s*(?:[-–—]|through|to)\s*(\d+)|(\d+)\s*(?:[-–—]|through|to)\s*(\d+)\s+days?)\s+(?:after|following|post)',text)
        if window:
            low,high = map(int, (window[1] or window[3],window[2] or window[4]))
            if not 0 <= low <= high <= 730:
                return []
            params.update(analyte=concepts[0],low=f'+{low} days',high=f'+{high} days')
            sql=index+""", flags AS (
                SELECT EXISTS(SELECT 1 FROM measurement m WHERE m.patient_id=i.patient_id
                    AND m.concept=:analyte AND """+bound_evidence.FINAL+"""
                    AND m.event_date BETWEEN date(i.end_date,:low) AND date(i.end_date,:high)) AS observed FROM idx i)
                SELECT count(*) AS eligible_index_discharges,count(CASE WHEN observed THEN 1 END) AS with_specimen,
                    round(100.0*sum(observed)/nullif(count(*),0),2) AS percent_with_specimen FROM flags"""
            return projection(db,scope+f'One count per index discharge with a current finalized {concepts[0]} specimen collected on days {low}–{high} inclusive.',sql,params)
    if re.search(r'more than one (?:qualifying |index |inpatient )*discharge|multiple qualifying discharges|repeat (?:patients|discharges)',text) and not concepts:
        sql=index+""", repeats AS (SELECT patient_id,count(*) AS stays FROM idx GROUP BY patient_id HAVING count(*)>1)
            SELECT count(*) AS people_with_multiple_discharges,coalesce(sum(stays),0) AS discharges_from_those_people,
                   (SELECT count(*) FROM idx) AS eligible_discharges FROM repeats"""
        return projection(db,scope+'Repeat means at least two qualifying index discharges for a person during that period.',sql,params)
    if re.search(r'\bfills?\b',text) and re.search(r'\b(?:four|4) (?:drug |medication )?(?:classes|pillars)',text):
        mapping=','.join("('"+drug+"','"+pillar+"')" for pillar,classes in clinical_tasks.PILLARS.items() for drug in classes)
        sql=index+', classes(drug,pillar) AS (VALUES '+mapping+"""), persons AS (SELECT DISTINCT patient_id FROM idx),
            exposure AS (SELECT DISTINCT f.patient_id,c.pillar FROM persons p JOIN fill f USING(patient_id)
                JOIN classes c ON c.drug=f.drug_class WHERE f.fill_date BETWEEN :start AND :end)"""
        if re.search(r'fewer than four|fewer than (?:all )?4|fills in all four|all four classes',text):
            sql+=""", breadth AS (SELECT p.patient_id,count(e.pillar) AS pillars FROM persons p LEFT JOIN exposure e
                ON e.patient_id=p.patient_id GROUP BY p.patient_id)
                SELECT count(*) AS distinct_cohort_people,count(CASE WHEN pillars=4 THEN 1 END) AS all_four_classes,
                       count(CASE WHEN pillars<4 THEN 1 END) AS fewer_than_four_classes FROM breadth"""
        else:
            sql+=""" SELECT c.pillar,count(e.patient_id) AS people_with_fill,(SELECT count(*) FROM persons) AS distinct_cohort_people
                FROM (SELECT DISTINCT pillar FROM classes) c LEFT JOIN exposure e ON e.pillar=c.pillar GROUP BY c.pillar ORDER BY c.pillar"""
        return projection(db,scope+'Received fills in the same calendar interval. Count unique people across ACE inhibitor, ARB and ARNI as a single RAAS class. The other three classes are evidence-based HF beta blocker, MRA and SGLT2 inhibitor.',sql,params,
                          'Fills establish dispensing. They do not establish ingestion, dose tolerance or maximum tolerated therapy.')
    return []


def clinical_codes(question, params):
    """Bind diagnosis prefixes from a principal-diagnosis request. Extra scope remains visible to the reviewer."""
    if not re.search(r'\bprincipal\b',question,re.I) or re.search(r'\bexact(?:ly)?\b.{0,18}(?:code|diagnos)',question,re.I):
        return None
    code = r'[A-Z]\d[A-Z0-9](?:\.[A-Z0-9]{1,4})?'
    clause = re.search(r'\bprincipal\s+(?:(?:diagnos(?:is|es)|icd-?10|codes?|of|in|the|was|is|were|are)\s+)*('
                       +code+r'(?:(?:\s*/\s*|\s+or\s+|\s*,\s*(?:or\s+)?)'+code+r')*)\b',question,re.I)
    if not clause:
        # A named principal diagnosis often precedes its parenthesized code
        # definition. Do not pick up codes from another clause or an exclusion.
        parenthetical = re.search(r'\bprincipal\s+([a-z -]{1,58}?)\s*\(\s*(?:(?:icd-?10(?:-cm)?|codes?|any)\s+)*('
                                  +code+r'(?:(?:\s*/\s*|\s+or\s+|\s*,\s*(?:or\s+)?)'+code+r')*)\b', question, re.I)
        if parenthetical and not re.search(r'\b(?:except|excluding|without|secondary|not|return|history)\b', parenthetical[1], re.I):
            clause = re.match(r'(.+)', parenthetical[2])
    if not clause:
        return None
    codes = list(dict.fromkeys(re.findall(code,clause[1].upper())))
    if not 1 <= len(codes) <= 8:
        return None
    for i,code in enumerate(codes):
        params[f'code{i}']=code+'%'
    return '('+' OR '.join(f'principal_icd10 LIKE :code{i}' for i in range(len(codes)))+')'


def overlapping_payers(question, db, period, payers):
    if len(payers)!=2 or not re.search(r'\boverlap\w*|\bboth\b',question,re.I):
        return []
    pays=bool(re.search(r'\b(?:claims?|paid|pay|payments?|spend(?:ing)?)\b',question,re.I))
    if pays and not ('current' in question.lower() and 'counted' in question.lower()
                     and re.search(r'final[- ]paid',question,re.I) and re.search(r'service[- ]from',question,re.I)):
        return []
    params={'a':payers[0],'b':payers[1],'month':period[0][:7]}
    sql="""WITH panel AS (SELECT patient_id, max(attribution_payer_id=:a) AS in_a,
        max(attribution_payer_id=:b) AS in_b FROM ask_member_period
        WHERE attribution_month=:month AND attribution_payer_id IN (:a,:b) GROUP BY patient_id),
        roster AS (SELECT :a AS payer, coalesce(sum(in_a),0) AS program_people FROM panel
        UNION ALL SELECT :b,coalesce(sum(in_b),0) FROM panel)
        SELECT r.payer,r.program_people,(SELECT count(*) FROM panel WHERE in_a AND in_b) AS overlapping_people,
          (SELECT count(*) FROM panel) AS unique_people_both_programs"""
    if pays:
        sql+=""", count(c.payer_claim_id) AS overlapping_member_claims,
            CASE WHEN count(c.payer_claim_id)=0 THEN 0.0
                 WHEN count(c.paid_cents)=count(c.payer_claim_id) THEN sum(c.paid_cents)/100.0 END AS overlapping_member_paid_dollars,
            count(c.payer_claim_id)-count(c.paid_cents) AS claims_without_paid_amount
            FROM roster r LEFT JOIN ask_member_medical_claim c ON c.attribution_payer_id=r.payer
            AND c.attribution_month=:month AND c.counts_in_metrics=1 AND c.version_status='current'
            AND lower(c.final_status)='paid' AND c.patient_id IN (SELECT patient_id FROM panel WHERE in_a AND in_b)
            GROUP BY r.payer,r.program_people"""
    else:sql+=' FROM roster r'
    scope=f'Members of {payers[0]} and {payers[1]} in {params["month"]}. People are distinct within the monthly attribution roster. '
    if pays:scope+='Only current, counted, final-paid medical claims from each payer for these shared members with service-from in the same month. '
    limits='Count each shared person once in a combined roster. Payment rows are scoped separately to the submitting payer. Patient overlap alone does not prove two payments duplicate the same service.'
    result=projection(db,scope,sql+' ORDER BY 1',params,limits)
    result[0]['attribution_scope']={'month':params['month'],'payers':payers,'relations':['ask_member_period']+(['ask_member_medical_claim'] if pays else [])}
    return result


def attributed_projection(question, db, period):
    text = question.casefold()
    if period[0][:7]!=period[1][:7] or not re.search(r'attribut|member.month',text):
        return []
    membership=aco.requested_event_membership(question,db)
    if not membership:
        if not db.execute("SELECT 1 FROM sqlite_temp_master WHERE name='ask_member_period'").fetchone():
            return []
        return overlapping_payers(question,db,period,aco.observed_payers(question,db))
    if len(membership['named_payers'])!=1:
        return overlapping_payers(question,db,period,membership['named_payers'])
    payer, = membership['named_payers']
    params={'payer':payer,'month':period[0][:7]}
    scope=f'People attributed to {payer} in {params["month"]}. '
    types=[k for k in ('professional','institutional') if k in text]
    if len(types)==1 and 'claim' in text and all(k in text for k in ('current','counted','paid')):
        params['type']=types[0]
        base="""WITH eligible AS (SELECT * FROM ask_member_medical_claim WHERE attribution_payer_id=:payer
            AND attribution_month=:month AND claim_type=:type AND version_status='current'
            AND counts_in_metrics=1 AND final_status='paid')"""
        scope+=f'Current counted final-paid {types[0]} claims from the same payer in that service month. '
        if re.search(r'out.of.network',text) and re.search(r'percent|share|proportion',text):
            sql=base+""" SELECT coalesce(sum(paid_cents),0)/100.0 AS total_paid_dollars,
                coalesce(sum(CASE WHEN network_status='out_of_network' THEN paid_cents ELSE 0 END),0)/100.0 AS out_of_network_dollars,
                round(100.0*sum(CASE WHEN network_status='out_of_network' THEN paid_cents ELSE 0 END)/nullif(sum(paid_cents),0),2)
                AS percent_of_paid_dollars_out_of_network FROM eligible"""
            return projection(db,scope+'Share uses dollars across all eligible network statuses.',sql,params)
        dimensions={'discharge status':'discharge_status','discharge disposition':'discharge_status','network status':'network_status',
                    'product':'product','line of business':'line_of_business','place of service':'place_of_service'}
        grouped=list(dict.fromkeys(column for label,column in dimensions.items() if label in text))
        if len(grouped)==1 and re.search(r'\b(?:each|by|broken down|breakdown)\b',text):
            dim=grouped[0]
            sql=base+f""" SELECT coalesce(nullif(trim({dim}),''),'unknown') AS {dim},
                count(DISTINCT patient_id) AS distinct_people,sum(paid_cents)/100.0 AS paid_dollars
                FROM eligible GROUP BY 1 ORDER BY 1"""
            return projection(db,scope+'Grouped by '+dim.replace('_',' ')+', including missing values.',sql,params)
    concepts=analytes(question)
    classes=[drug for drug in clinical_tasks.SUBJECTS if drug.casefold() in text and len(clinical_tasks.SUBJECTS[drug])==1]
    if len(concepts)==1 and len(classes)==1 and re.search(r'\bboth\b',text) and re.search(r'fill|dispens',text):
        params.update(analyte=concepts[0],drug=clinical_tasks.SUBJECTS[classes[0]][0])
        if re.search(r'compare the count|count (?:of|with).*?(?:to|versus) the count|each group',text):
            # Membership and dispensing have explicit month clocks. If the requested lab
            # event is undated, preserve both supported readings on the identical population.
            # Bind the choice to the lab clause, independently of dates on the fill clause.
            comparison=re.split(r'\b(?:compare|count of members with)\b',text,maxsplit=1)[-1]
            lab_clause=re.split(r'\b(?:to the count|versus|against|compared with|and (?:the )?(?:count|number))\b',comparison,maxsplit=1)[0]
            month_named=bool(bound_evidence.calendar_months(lab_clause) or re.search(r'\b(?:that|same|this) month|both (?:groups|events) (?:in|during)',text))
            add_history=not month_named and not re.search(r'\b(?:before|after|since|within|past|previous|last|prior|as of|through)\b',lab_clause)
            sql="""WITH members AS (SELECT DISTINCT patient_id FROM ask_member_period WHERE attribution_payer_id=:payer AND attribution_month=:month),
                 labs AS (SELECT DISTINCT patient_id FROM ask_member_measurement WHERE attribution_payer_id=:payer AND attribution_month=:month AND concept=:analyte AND """+bound_evidence.FINAL+"""),
                 fills AS (SELECT DISTINCT patient_id FROM ask_member_dispensing WHERE attribution_payer_id=:payer AND attribution_month=:month AND drug_class=:drug)"""
            def counts(lab_source, label):
                return f""" SELECT '{label}' AS specimen_window, count(*) AS attributed_people,
                    count(l.patient_id) AS with_final_specimen,count(f.patient_id) AS with_fill,
                    count(CASE WHEN l.patient_id IS NOT NULL AND f.patient_id IS NOT NULL THEN 1 END) AS with_both
                    FROM members m LEFT JOIN {lab_source} l ON l.patient_id=m.patient_id LEFT JOIN fills f ON f.patient_id=m.patient_id"""
            if add_history:
                sql+=""", history AS (SELECT DISTINCT x.patient_id FROM measurement x JOIN members m ON x.patient_id=m.patient_id
                    WHERE x.concept=:analyte AND """+bound_evidence.FINAL+""")"""
            sql+=counts('labs','attribution month')
            if add_history:
                sql+=' UNION ALL '+counts('history','all available dates')
            title=scope+f'Current finalized {concepts[0]} specimens and received {classes[0]} fills. Fills are in the attribution month, across all pharmacy payers.'
            table,=projection(db,title,sql,params)
            sentences=[]
            for window,total,lab_count,fill_count,both_count in table['rows']:
                sentences.append(f'{window.capitalize()} for {concepts[0]}: {lab_count} had a finalized specimen, '
                                 f'{fill_count} had a {classes[0]} fill that month, and {both_count} had both, among {total} attributed people.')
            table['aggregate_description']=title+' '+' '.join(sentences)
            table['attribution_scope']={'payer':payer,'month':params['month'],'relations':['ask_member_period','ask_member_measurement','ask_member_dispensing']}
            return [table]
        sql="""WITH members AS (SELECT DISTINCT patient_id FROM ask_member_period WHERE attribution_payer_id=:payer
            AND attribution_month=:month), specimens AS (SELECT patient_id,
                max(CASE WHEN """+bound_evidence.FINAL+""" THEN 1 ELSE 0 END) AS final_specimen
                FROM ask_member_measurement WHERE attribution_payer_id=:payer AND attribution_month=:month
                AND concept=:analyte GROUP BY patient_id),
            dispensed AS (SELECT DISTINCT patient_id FROM ask_member_dispensing WHERE attribution_payer_id=:payer
                AND attribution_month=:month AND drug_class=:drug),
            counts AS (SELECT count(*) AS attributed_people, count(CASE WHEN s.final_specimen=1 AND f.patient_id IS NOT NULL
                THEN 1 END) AS with_final_specimen_and_fill, count(CASE WHEN s.patient_id IS NOT NULL AND f.patient_id IS NOT NULL
                THEN 1 END) AS with_any_measurement_entry_and_fill FROM members m LEFT JOIN specimens s
                ON s.patient_id=m.patient_id LEFT JOIN dispensed f ON f.patient_id=m.patient_id)
            SELECT attributed_people,with_final_specimen_and_fill,round(100.0*with_final_specimen_and_fill/nullif(attributed_people,0),2)
                AS final_specimen_percent,with_any_measurement_entry_and_fill,
                round(100.0*with_any_measurement_entry_and_fill/nullif(attributed_people,0),2) AS any_entry_percent FROM counts"""
        result=projection(db,scope+f'{concepts[0]} and a received {classes[0]} fill in that month, regardless of pharmacy payer. '
                          'A final specimen uses current final, corrected or amended results. The wider comparison includes '
                          'all measurement entries, including billed tests without a finalized result. No diagnosis filter.',sql,params)
        den,final,pct,any_row,any_pct=result[0]['rows'][0]
        result[0]['aggregate_description']=(
            f'{den} people were attributed to {payer} in {params["month"]}. '
            f'{final} had a documented final {concepts[0]} specimen and a received {classes[0]} fill'
            + (f' ({pct:g}%). ' if pct is not None else '. The percentage is undefined. ')
            + f'Counting all test entries, including billing-only records, gives {any_row}'
            + (f' ({any_pct:g}%). ' if any_pct is not None else '. ')
            + 'A billed test alone does not confirm specimen collection.')
        # Separate the grammatical population from clinical qualifiers on events.
        # The reviewer compares the quoted subject (including any restrictions)
        # with the executed denominator, independently of the requested numerator.
        population = re.search(r'\bamong\s+([^,?]{1,260}),',question,re.I)
        result[0]['population_and_events'] = {
            'population_stated_by_user': population[1].strip() if population else None,
            'denominator_executed': scope.strip(),
            'numerator_events': [concepts[0]+' measurement',classes[0]+' fill'],
            'patient_diagnosis_required_by_sql': False,
        }
        result[0]['attribution_scope']={'payer':payer,'month':params['month'],'relations':['ask_member_period','ask_member_measurement','ask_member_dispensing']}
        return result
    return []


def measurement_projection(question,db,period,person):
    text=question.casefold()
    concepts=analytes(question)
    if not concepts or not re.search(r'\bfinal(?:ized|ised)?\b',text) or not re.search(r'first|earliest|oldest|latest|last|most recent',text):
        return []
    dates,_=bound_evidence.dates_in(question)
    if len(dates)>1:
        return []
    day=next(iter(dates),None)
    knowledge_time=bool(re.search(r'\bas of\b|available (?:by|through)',text))
    upper_only=bool(day and re.search(r'\bon or before\b|\bup to and including\b',text))
    if day and not (knowledge_time or upper_only):
        return []
    cutoff=day if knowledge_time else None
    if cutoff and cutoff>store.as_of(db):
        return []
    # An as-of date is an upper bound. Only apply a lower bound if the
    # question independently restricts the collection window.
    open_history=False
    if day and (upper_only or knowledge_time):
        date_token=rf'\b(?:19|20)\d{{2}}-\d{{2}}-\d{{2}}\b|\b(?:{bound_evidence.MONTH})\.?\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,?\s+(?:19|20)\d{{2}})?\b'
        remainder=re.sub(date_token,' ',text,flags=re.I)
        explicit_window=re.search(rf'\b(?:{bound_evidence.MONTH}|(?:19|20)\d{{2}}|between|since|within|preceding|rolling|past|during|this month|this year)\b',remainder,re.I)
        open_history=not explicit_window
        if explicit_window and (not period or re.search(r'\b(?:within|rolling|preceding|past|since|during (?:the )?(?:stay|visit))\b',remainder)):
            return []
    if not open_history and not period:
        return []
    params={'patient':person, 'end':day if open_history else period[1]}
    collection='m.event_date<=:end'
    interval=f"on or before {params['end']} (all prior recorded dates)"
    if not open_history:
        params['start']=period[0]
        collection='m.event_date BETWEEN :start AND :end'
        interval=f"{params['start']} through {params['end']}"
    for i,name in enumerate(concepts):
        params[f'analyte{i}']=name
    requested=','.join(f'(:analyte{i})' for i in range(len(concepts)))
    valid='m.result_current=1 AND m.excluded_reason IS NULL'
    if cutoff:
        params['cutoff']=cutoff
        valid="""m.available_date<=:cutoff AND ((m.result_current=1 AND m.excluded_reason IS NULL)
            OR ((m.excluded_reason IS NULL OR lower(m.excluded_reason)='superseded') AND EXISTS
              (SELECT 1 FROM measurement s WHERE s.record_id=m.superseded_by_record_id AND s.patient_id=m.patient_id
               AND s.available_date>:cutoff)))"""
    first=bool(re.search(r'\b(?:first|earliest|oldest)\b',text))
    last=bool(re.search(r'\b(?:last|latest|most recent)\b',text))
    ends=('first_day=1 OR last_day=1' if last else 'first_day=1') if first else 'last_day=1'
    sql=f"""WITH requested(concept) AS (VALUES {requested}), observations AS (
        SELECT m.*,dense_rank() OVER(PARTITION BY concept ORDER BY event_date) AS first_day,
            dense_rank() OVER(PARTITION BY concept ORDER BY event_date DESC) AS last_day
        FROM measurement m WHERE m.patient_id=:patient AND {collection}
            AND m.concept IN (SELECT concept FROM requested) AND lower(m.result_status) IN ('final','amended','corrected')
            AND {valid})
        SELECT r.concept,m.event_date,m.value,m.value_censor,m.unit,m.record_id,m.result_status
        FROM requested r LEFT JOIN observations m ON m.concept=r.concept AND ({ends})
        ORDER BY r.concept,m.event_date,m.record_id"""
    scope=(f'Finalized observations for {person} collected {interval}. '
           + (f'Only versions available by {cutoff}, inclusive. ' if cutoff else 'Current versions. ')
           + 'All records tied on each selected date. An empty date means no qualifying finalized result.')
    result=projection(db,scope,sql,params)
    rows=result[0]['rows']
    sentences=[]
    for concept,day,value,censor,unit,rid,status in rows:
        if day is None:
            sentences.append(f'No qualifying finalized {concept} result in that interval.')
        else:
            sentences.append(f'{concept} on {day}: {censor if censor not in (None,"=","eq") else ""}{value} {unit or "(unit unavailable)"} ({rid}).')
    if ends.startswith('first'):
        for concept in concepts:
            measured=[r for r in rows if r[0]==concept and r[1]]
            if measured and measured[0][1]!=measured[-1][1] and len({r[4] for r in measured})==1 and all(
                    isinstance(r[2],(int,float)) and r[3] in (None,'=','eq') for r in measured):
                first={r[2] for r in measured if r[1]==measured[0][1]}
                last={r[2] for r in measured if r[1]==measured[-1][1]}
                change='increased' if min(last)>max(first) else 'decreased' if max(last)<min(first) else (
                    'was unchanged' if len(first|last)==1 else 'has no single direction across the tied values')
                sentences.append(f'The recorded {concept} {change}.')
    result[0]['aggregate_description']=' '.join(sentences)
    return result


def appointment_projection(question,db):
    text=question.casefold()
    if not ('appointment' in text and 'final status' in text):
        return []
    identifiers=re.findall(r'\bwh-(?:clin|practice)-[\w-]+\b',text)
    days,_=bound_evidence.dates_in(question)
    if len(set(identifiers))!=1 or len(days)!=1:
        return []
    key=identifiers[0]
    # Resolve the supplied identifier in actual source namespaces independently of the day's counts.
    domains=[col for col in ('clinician_id','organization_id') if db.execute(
             f'SELECT 1 FROM appointment WHERE {col}=:id COLLATE NOCASE LIMIT 1',{'id':key}).fetchone()]
    if len(domains)!=1:
        return []
    field=domains[0]
    day=days.pop()
    sql=f"""WITH visits AS (SELECT * FROM appointment WHERE {field}=:owner COLLATE NOCASE AND scheduled_date=:day),
        totals AS (SELECT count(DISTINCT patient_id) AS people FROM visits), statuses AS (
        SELECT final_status,count(*) AS appointments FROM visits GROUP BY final_status)
        SELECT s.final_status,coalesce(s.appointments,0) AS appointments,t.people AS total_distinct_people
        FROM totals t LEFT JOIN statuses s ON 1=1 ORDER BY s.final_status"""
    scope=f'Historical final appointment statuses on {day}. The supplied identifier {key} resolves to {field} in the appointment source.'
    result=projection(db,scope,sql,{'day':day,'owner':key})
    from . import narrative
    result[0]['aggregate_description']=scope+' '+ ' '.join(narrative.by_code(result[0]['columns'],[row]) for row in result[0]['rows'])
    return result


def dated_note(question, db, task):
    from . import note_selection
    anchors = note_selection.anchored_notes(question, db, None)
    if len(anchors)!=1 or not anchors[0]['rows']:
        return None
    entry = anchors[0]
    if 'office note' in question.casefold() and 'document_type' in entry['columns']:
        kind = entry['columns'].index('document_type')
        if any('office' not in str(row[kind]).casefold() for row in entry['rows']):
            return None
    return {**entry,'source':'Dated document candidates for the named patient','bound':True,'review_notes':True,
            'reader_task':task,'outstanding':task}


def audit_sources(question,db,period,person):
    """Bind the structured clauses separately from the date and subject of the document."""
    text=question.casefold()
    days,_=bound_evidence.dates_in(question)
    if not re.search(r'\bnotes?\b',text) or len(days)!=1:
        return []
    day=days.pop()
    concepts=analytes(question)
    packet=bound_evidence.packet
    if 'paid' not in text:
        if not (len(concepts)==1 and re.search(r'\bevery\b|\ball\b', text) and 'final' in text):
            return []
        fact_clause = re.split(r'[.?!]',question,1)[0]
        lab_period=calendar_period(fact_clause)
        if not lab_period:
            return []
        lab=packet(db,'Current finalized specimen results; distinct collection date, value, censor and unit',
                   """SELECT DISTINCT event_date,value,value_censor,unit FROM measurement WHERE patient_id=:patient
                      AND concept=:analyte AND event_date BETWEEN :start AND :end AND """+bound_evidence.FINAL+
                   ' ORDER BY event_date,value,value_censor,unit',
                   dict(patient=person,analyte=concepts[0],start=lab_period[0],end=lab_period[1]))
        note=dated_note(question,db,f'For {concepts[0]}, answer the document part of this request: {question} '
                        'Quote the exact analyte-specific plan. Distinguish routine office follow-up and plans for other conditions.')
        if not note:
            return []
        values=[f"{dt}: {c if c not in (None,'eq','=') else ''}{v} {unit or '(unit unavailable)'}" for dt,v,c,unit in lab['rows']]
        lab['computed_report']=f'{person}, current finalized {concepts[0]} specimens from {lab_period[0]} through {lab_period[1]}: '+(', '.join(values) or 'none recorded')+'.'
        return [lab,note]
    if not (re.search(r'\bfills?\b',text) and period[0][:7]==period[1][:7] and all(k in text for k in ('counted','current','final'))):
        return []
    drugs={v[0] for label,v in clinical_tasks.SUBJECTS.items() if len(v)==1 and label.casefold() in text}
    types=[k for k in ('professional','institutional') if k in text]
    if len(concepts)>1 or len(drugs)!=1 or len(types)>1 or (concepts and not re.search(r'on or before|as of',text)):
        return []
    drug=drugs.pop()
    payers=[r[0] for r in db.execute('SELECT DISTINCT payer_id FROM member_month WHERE patient_id=? AND month=?',(person,period[0][:7]))
            if r[0] and re.search(r'\b'+re.escape(r[0].split('-')[-1])+r'\b',question,re.I)]
    if len(payers)!=1:
        return []
    params=dict(patient=person,start=period[0],end=period[1])
    scope=dict(params,payer=payers[0],month=period[0][:7])
    if types:
        scope['type']=types[0]
    paid=packet(db,'Current counted final-paid medical claims, attributed person and payer, by service month',
                """SELECT count(*) AS claims,coalesce(sum(paid_cents),0)/100.0 AS paid_dollars FROM ask_member_medical_claim
                WHERE patient_id=:patient AND attribution_month=:month AND attribution_payer_id=:payer
                AND service_from BETWEEN :start AND :end AND version_status='current' AND counts_in_metrics=1 AND final_status='paid'"""
                +(' AND claim_type=:type' if types else ''),scope)
    paid['attribution_scope']={'month':scope['month'],'payer':scope['payer'],'patient':person,'relations':['ask_member_medical_claim']}
    fills=packet(db,'Received dispensing dates in the month, across all pharmacy payers',
                 """SELECT DISTINCT fill_date FROM fill WHERE patient_id=:patient AND fill_date BETWEEN :start AND :end
                 AND drug_class=:drug ORDER BY fill_date""",dict(params,drug=drug))
    tables=[paid,fills]
    findings=[f"{person}, {period[0]} through {period[1]}: {payers[0]} paid ${paid['rows'][0][1]:,.2f} on {types[0] if types else 'medical'} services.",
              f"Received {drug} dispensing dates: "+', '.join(row[0] for row in fills['rows'])+'.' if fills['rows'] else
              f'No received {drug} fill was recorded in that month.']
    if concepts:
        lab=packet(db,'Latest dated structured measurement through the visit date',
                   """WITH observed AS (SELECT event_date,value,unit,record_id FROM measurement WHERE patient_id=:patient
                   AND concept=:analyte AND event_date<=:day AND result_current=1 AND excluded_reason IS NULL)
                   SELECT * FROM observed WHERE event_date=(SELECT max(event_date) FROM observed) ORDER BY record_id""",
                   dict(patient=person,analyte=concepts[0],day=day))
        tables.append(lab)
        findings.append(f'Latest structured {concepts[0]} through {day}: '+(', '.join(f'{v} {u} on {d}' for d,v,u,_ in lab['rows']) or 'none recorded')+'.')
    note=dated_note(question,db,'Read the dated note for the narrative part of this request: '+question+
                    ' Quote the exact patient report or clinician instruction. Distinguish self-report from objective evidence of taking medication.')
    if not note:
        return []
    paid['computed_report']=' '.join(findings)
    return tables+[note]


def discharge_claim_reconciliation(question, db, period):
    """Reconcile stays and claims at their own grains, within the stated symmetric date tolerance."""
    q = question.casefold()
    if not (period and 'inpatient' in q and 'attribut' in q and 'discharge month' in q
            and 'claim' in q and 'match' in q and 'current' in q and 'counted' in q
            and re.search(r'final[- ]paid', q) and re.search(r'discharge date', q)
            and not re.search(r'any payer|all payers|any insurer', q)):
        return []
    match = re.search(r'within (a|one|\d{1,2}) (?:calendar )?days? of (?:the |that |each )?(?:observed |recorded )?discharge', q)
    if not match or not db.execute("SELECT 1 FROM sqlite_temp_master WHERE name='ask_member_discharged_stay'").fetchone():
        return []
    payers = aco.observed_payers(question, db)
    if len(payers) != 1:
        return []
    days = 1 if match[1] in ('a','one') else int(match[1])
    params = {'payer':payers[0], 'start':period[0], 'end':period[1], 'days':days}
    sql = """WITH stays AS (
        SELECT DISTINCT visit_group_id, patient_id, end_date FROM ask_member_discharged_stay
        WHERE attribution_payer_id=:payer AND discharge_known=1 AND has_inpatient=1
        AND end_date BETWEEN :start AND :end
    ), claims AS (
        SELECT * FROM payer_claim WHERE payer_id=:payer AND version_status='current'
        AND counts_in_metrics=1 AND lower(final_status)='paid'
    ), matched AS (
        SELECT DISTINCT s.visit_group_id, c.payer_claim_id
        FROM stays s JOIN claims c ON c.patient_id=s.patient_id
        AND c.claim_type='institutional' AND substr(ltrim(c.type_of_bill,'0'),1,2)='11'
        AND abs(julianday(date(c.discharge_date))-julianday(date(s.end_date)))<=:days
    ), totals AS (
        SELECT count(*) AS matched_claims, round(sum(paid_cents)/100.0,2) AS recorded_paid_dollars,
               count(*)-count(paid_cents) AS unknown_paid_amounts
        FROM claims WHERE payer_claim_id IN (SELECT payer_claim_id FROM matched)
    ), source_dates AS (
        SELECT max(service_from) AS latest_claim_service_start, max(service_to) AS latest_claim_service_end,
               max(claim_received_date) AS latest_claim_received, max(last_available_date) AS latest_claim_available
        FROM claims
    )
    SELECT (SELECT count(*) FROM stays) AS stays, (SELECT count(DISTINCT patient_id) FROM stays) AS people,
           (SELECT count(DISTINCT visit_group_id) FROM matched) AS matched_stays,
           (SELECT count(*) FROM stays WHERE NOT EXISTS (SELECT 1 FROM matched m WHERE m.visit_group_id=stays.visit_group_id)) AS unmatched_stays,
           matched_claims, CASE WHEN matched_claims=0 THEN 0.0 ELSE recorded_paid_dollars END AS recorded_paid_dollars,
           unknown_paid_amounts, source_dates.* FROM totals CROSS JOIN source_dates"""
    title = (f'Inpatient stays with a known discharge from {period[0]} through {period[1]}, attributed to {payers[0]} '
             f'in the discharge month. Current counted final-paid inpatient hospital claims from this payer matched to the '
             f'same person within {days} calendar days on either side of discharge. Each stay and claim counted once. '
             'Feed dates cover all current counted final-paid medical claims for that payer, across all service dates.')
    limits = ('An unmatched stay has no claim meeting these linkage and status criteria in the received records. '
              'Timing differences, claim run-out, another payer, or a missing record can prevent a match. '
              'A missing match cannot establish that the admission did not occur or that nobody paid.')
    packets = projection(db, title, sql, params, limits)
    report = packets[0]
    report['attribution_scope'] = {'payer':payers[0], 'start':period[0], 'end':period[1],
                                   'relations':['ask_member_discharged_stay']}
    report['computed_report'] = (title+' '+ ' '.join(f'{col.replace("_"," ")}: {value}.'
                                 for col,value in zip(report['columns'],report['rows'][0])) +' '+limits)
    return packets


def prepare(question, db):
    period=calendar_period(question)
    people=set(patient_ids.NAMED_FORMAT.findall(question.upper()))
    try:
        appointments=appointment_projection(question,db)
        if appointments or not period:
            return appointments
        if people:
            if len(people)!=1:
                return []
            person=people.pop()
            return (audit_sources(question,db,period,person) if period else []) or measurement_projection(question,db,period,person)
        from . import source_measurements
        return (discharge_claim_reconciliation(question,db,period) or index_projection(question,db,period) or attributed_projection(question,db,period) or
                source_measurements.unit_counts(question,db,period,analytes(question)))
    except (ValueError,store.RecipeError):
        # Mapped sources may lack the native field or view. Preserve the normal tool route.
        return []

