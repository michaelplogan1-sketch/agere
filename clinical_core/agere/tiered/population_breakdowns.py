"""Group registry, hospital and payer events at their recorded grain.

Both the total and the categories consume one scoped relation. The grouping label,
the source clock and the missing category survive the handoff to the answer.
"""
import re

from . import bound_evidence, scoped_analytics, source_catalog

BASIS = 'diagnosis_basis'
WAIT = 'admission_wait_by_hospital'
STATUS = 'payer_claim_status'

def subject(question):
    q=question.casefold()
    matches=[]
    if re.search(r'\bdiagnos\w+ basis\b|\bbasis (?:of|for) (?:the )?diagnos',q):
        matches.append(BASIS)
    if re.search(r'decision to admit|admission decision',q) and re.search(r'inpatient admission|inpatient admit',q):
        matches.append(WAIT)
    if re.search(r'first[- ]status|initial[- ]status',q) and re.search(r'final[- ]status',q) and 'claim' in q:
        matches.append(STATUS)
    return matches[0] if len(matches)==1 else None


def guide(kind):
    return {
        BASIS: 'Count coded condition entries at source-row grain. Multiple entries can reference one record_id. Disclose when event_date substitutes for a missing diagnosis_date. For explicitly documented diagnosis dates alone, exclude undated rows. Count distinct people again across all categories.',
        WAIT: 'For ED visits that lead to inpatient stays use visit_group at visit_group_id grain with has_ed and has_inpatient. Bind start_date to the requested visit period. admit_decision and inpatient_admit are the two wait clocks. Keep missing and reversed times visible.',
        STATUS: 'payer_claim.first_status and final_status are the recorded claim-level endpoints. payer_adjudication is the transaction history. Bind the requested version, payer, service_from and membership month before counting claim IDs. An unknown paid_cents is distinct from zero.',
    }.get(kind,'')


def aggregate(db, base, params, groups, metrics):
    from .primary_findings import read
    dims=', '.join(groups)
    values=', '.join(expression+' AS '+name for name,expression in metrics.items())
    nulls=', '.join('NULL' for _ in groups)
    counts='count(*) AS n_events, count(DISTINCT event_id) AS n_ids'
    sql=f"""WITH scoped AS ({base}), rollup AS (
        SELECT 0 AS detail, {nulls}, {counts}, {values} FROM scoped
        UNION ALL
        SELECT 1 AS detail, {dims}, {counts}, {values} FROM scoped GROUP BY {dims})
        SELECT * FROM rollup ORDER BY 1, """+', '.join(str(i+2) for i in range(len(groups)))
    columns=['detail',*groups,'n_events','n_ids',*metrics]
    rows=[dict(zip(columns,row)) for row in read(db,sql,params)]
    total,*categories=rows
    if total['n_events']!=total['n_ids'] or sum(r['n_events'] for r in categories)!=total['n_events']:
        raise ValueError('The source did not provide a unique event identity for this breakdown.')
    return total,categories


def grouped_table(title, columns, rows):
    from .primary_findings import table
    return table(title,columns,[[r[k] for k in columns] for r in rows])


def diagnosis(question, db):
    from .primary_findings import covers, deliver
    codes=set(re.findall(r'(?<![\w.])[A-Z]\d{2}(?:\.[A-Z0-9]+)?(?![\w.])',question,re.I))
    days,_=bound_evidence.dates_in(question)
    if len(codes)!=1 or len(days)!=1:return
    code=codes.pop().upper()
    if not (re.search(r'\b(?:dated )?(?:on or before|through|as of)\b',question,re.I)
            and re.search(r'\b(?:any|starting with|beginning with|prefix)\s+'+re.escape(code)+r'\b',question,re.I)):
        return
    # Keep a requested exact code, alternate clock, extra demographic or second task on the analyst.
    if not covers(re.sub(re.escape(code),' ',question,flags=re.I),"""we define our registry among code codes diagnosis diagnoses
        list dated recorded established basis entries different distinct missing own line overall counts added add
        total can heart failure tell us type each patient people number condition conditions count counting"""):
        return
    if re.search(r'\btype of heart failure\b',question,re.I) and code!='I50':return
    if re.search(r'\bheart failure\b',question,re.I) and not code.startswith('I50'):return
    cutoff=next(iter(days))
    if date_restrictions(question) or re.search(r'\b(?:after|between|only|excluding|except|more than|at least|first diagnosis|latest diagnosis)\b',question,re.I):
        return
    base="""SELECT rowid AS event_id,record_id,patient_id,nullif(trim(diagnosis_basis),'') AS diagnosis_basis,
            CASE WHEN diagnosis_date IS NULL THEN 1 ELSE 0 END AS used_event_date FROM condition
            WHERE upper(icd10) LIKE :prefix AND coalesce(diagnosis_date,event_date)<=:cutoff"""
    total,rows=aggregate(db,base,dict(prefix=code+'%',cutoff=cutoff),['diagnosis_basis'],
                         dict(people='count(DISTINCT patient_id)',source_records='count(DISTINCT record_id)',
                              fallback_dates='count(CASE WHEN used_event_date=1 THEN 1 END)'))
    for r in rows:
        if r['diagnosis_basis'] is None:r['diagnosis_basis']='(missing)'
    count_sum=sum(r['people'] for r in rows)
    method=f'{code} prefix through {cutoff}. The dated list uses the clinical diagnosis date when present and the event date for {total["fallback_dates"]} entries.'
    limits=(f'The entries reference {total["source_records"]:,} distinct source records. The group counts sum to {count_sum}. '
            'A person can appear under several bases, so the overall count is independently deduplicated.')
    if code=='I50':limits+=' The I50 family alone does not establish reduced or preserved ejection fraction.'
    return deliver(question,None,BASIS,dict(entries=total['n_events'],people=total['people']),
        '{entries:,} diagnosis entries belong to {people:,} distinct people.',method+' '+limits,
        [grouped_table('Recorded diagnosis basis',['diagnosis_basis','n_events','people','fallback_dates'],rows)],method)


def date_restrictions(question):
    """Decline a comparison, extra grouping or numeric threshold this operator cannot bind."""
    return re.search(r'\b(?:older|younger|at least|more than|fewer than|over \d|under \d|top \d|versus|excluding|except|'
                     r'per (?:day|month|year|patient)|by (?:day|month|year|patient)|only (?:those|the|if))\b',question,re.I)


def calendar_scope(question):
    # Calendar windows only. An independent day, cutoff, second year or numeric constraint
    # changes this denominator. The ordinary analyst retains the whole request in that case.
    if date_restrictions(question) or re.search(r'\b(?:before|after|since|until|prior|preceding|as of|except|only (?:people|patients|hospitals|positive|zero))\b',question,re.I):
        return None
    if any(not re.fullmatch(r'(?:19|20)\d{2}',n) for n in re.findall(r'\b\d+\b',question)):
        return None
    return scoped_analytics.calendar_period(question)


def admission_wait(question,db):
    from .primary_findings import covers,deliver
    q=question.casefold()
    period=calendar_scope(question)
    if not period or not (re.search(r'emergency department|\bed\b',q) and 'inpatient' in q and 'hospital' in q
                          and re.search(r'led to|resulted in|leading to|admitted',q)):
        return
    if not covers(question,"""hospital hospitals quality review among emergency department ed visits visit led leading
        resulted admitted inpatient stay stays long wait waits decision admit admission average shortest longest
        mean minimum maximum hours both times precise recorded precision safe compare hospitals units missing total
        time decisions recorded patients admissions per hospital can is"""):return
    base="""SELECT visit_group_id AS event_id,organization_id,time_precision,
          admit_decision,inpatient_admit,(julianday(inpatient_admit)-julianday(admit_decision))*24 AS hours
          FROM visit_group WHERE has_ed=1 AND has_inpatient=1 AND start_date BETWEEN :start AND :end"""
    metrics=dict(both_times='count(CASE WHEN admit_decision IS NOT NULL AND inpatient_admit IS NOT NULL THEN 1 END)',
                 avg_hours='round(avg(hours),1)',min_hours='round(min(hours),1)',max_hours='round(max(hours),1)',
                 reversed_times='count(CASE WHEN hours<0 THEN 1 END)',missing_decision='count(CASE WHEN admit_decision IS NULL THEN 1 END)',
                 missing_admission='count(CASE WHEN inpatient_admit IS NULL THEN 1 END)')
    total,rows=aggregate(db,base,dict(start=period[0],end=period[1]),['organization_id','time_precision'],metrics)
    for r in rows:
        if r['time_precision'] is None:r['time_precision']='not recorded'
    finding=dict(visits=total['n_events'],paired=total['both_times'])
    method=f"ED-to-inpatient visit groups starting {period[0]} through {period[1]}. Elapsed hours use the recorded admission decision and inpatient admission."
    detail=(f"{total['missing_decision']} visits lacked a decision time and {total['missing_admission']} lacked an inpatient admission time. "
            f"{total['reversed_times']} intervals ran backwards. The table keeps signed intervals as recorded. Missing times have no duration. "
            "Day-level timestamps cannot establish an hourly wait. Differences in completeness, precision and reversed intervals limit comparisons across hospitals.")
    return deliver(question,None,WAIT,finding,'{visits:,} ED visits led to an inpatient stay. {paired:,} had both times recorded.',
        method+' '+detail,[grouped_table('Wait from admission decision to inpatient admission by hospital and time precision',
        ['organization_id','time_precision','n_events',*metrics],rows)],method)


def claim_status(question,db):
    from .primary_findings import covers,deliver
    q=question.casefold()
    period=calendar_scope(question)
    if not period or not all(re.search(term,q) for term in (
            r'latest version|current version',r'duplicate submissions? (?:left out|excluded)',
            r'attribut\w*',r'service month',r'medical claims?')):
        return
    payer=source_catalog.named_claim_payer(question,db)
    if not payer:return
    short=payer.rsplit('-',1)[-1]
    if not covers(question,"""often our claims claim different status statuses started latest version duplicate submissions
        left out excluded attributed service month medical combination combinations separate recorded zero paid amount amounts
        positive unknown known dollars change changes final initial payer attributed count distinct overall total current ended"""+' '+short+' '+payer.replace('-',' ')):return
    base="""SELECT pc.payer_claim_id AS event_id,pc.patient_id,nullif(trim(pc.first_status),'') AS first_status,
               nullif(trim(pc.final_status),'') AS final_status,pc.paid_cents
        FROM payer_claim pc WHERE pc.payer_id=:payer AND pc.service_from BETWEEN :start AND :end
        AND pc.superseded_by_payer_claim_id IS NULL AND coalesce(pc.duplicate_submission,0)=0
        AND EXISTS (SELECT 1 FROM member_month mm WHERE mm.patient_id=pc.patient_id AND mm.payer_id=:payer
                    AND substr(mm.month,1,7)=substr(pc.service_from,1,7))"""
    metrics=dict(people='count(DISTINCT patient_id)',zero_paid='count(CASE WHEN paid_cents=0 THEN 1 END)',
        positive_paid='count(CASE WHEN paid_cents>0 THEN 1 END)',negative_paid='count(CASE WHEN paid_cents<0 THEN 1 END)',
        unknown_paid='count(CASE WHEN paid_cents IS NULL THEN 1 END)',known_cents='sum(paid_cents)')
    total,rows=aggregate(db,base,dict(payer=payer,start=period[0],end=period[1]),['first_status','final_status'],metrics)
    changed=unknown=0
    for r in rows:
        first,last=r['first_status'],r['final_status']
        comparable=bool(first and last)
        r['transition']=('changed' if first!=last else 'same') if comparable else 'unknown'
        if comparable and first!=last:changed+=r['n_events']
        if not comparable:unknown+=r['n_events']
        r['first_status']=first or '(blank)'
        r['final_status']=last or '(blank)'
        r['known_paid_dollars']=r['known_cents']/100 if r['known_cents'] is not None else None
    method=f"Latest nonduplicate {payer} medical claims by service start ({period[0]} through {period[1]}), with same-payer attribution in that month."
    amount=f"${total['known_cents']/100:,.2f}" if total['known_cents'] is not None else 'unknown'
    return deliver(question,None,STATUS,dict(claims=total['n_events'],people=total['people'],changed=changed),
        '{changed:,} of {claims:,} claims had different recorded first and final statuses, across a cohort of {people:,} people.',
        method+f" {unknown} claims could not be compared because a status was blank. Known payments totaled {amount}. {total['unknown_paid']} claims had unknown payments.",
        [grouped_table('Status combinations on the claim record',['first_status','final_status','transition','n_events','people',
                  'zero_paid','positive_paid','negative_paid','unknown_paid','known_paid_dollars'],rows)],method)


RUN={BASIS:diagnosis,WAIT:admission_wait,STATUS:claim_status}

