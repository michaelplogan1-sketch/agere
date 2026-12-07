"""Compile common analytical breakdowns from explicit scope and requested measures."""
from calendar import month_name, monthrange
from dataclasses import dataclass
from datetime import date
import re

from ..clinical.request_language import NUMBER_WORDS as POSITIVE_NUMBER_WORDS
from . import primary_findings, scoped_analytics


@dataclass(frozen=True)
class Workflow:
    name: str
    sql: str
    params: dict
    grain: tuple = ()
    nullable: tuple = ()


PRACTICE = re.compile(r'\bWHN?-PRACTICE-[A-Z0-9-]+\b', re.I)
PAYER = re.compile(r'\bWH-PAYER-[A-Z0-9-]+\b', re.I)
LAB = re.compile(r'\bWHN?-LAB-[A-Z0-9-]+\b', re.I)
CODE = re.compile(r'(?<![\w.-])[A-Z][0-9][A-Z0-9]\.[A-Z0-9]{1,4}(?![\w.-])', re.I)
EXACT_CHART_CODE = re.compile(r'(?<![\w.-])[A-Z][0-9][A-Z0-9](?:\.[A-Z0-9]{1,4})?(?![\w-]|\.[\w.-])',re.I)
YEARS = re.compile(r'\b20\d{2}\b')
MONTHS = {month.casefold():i for i,month in enumerate(month_name) if month}
MONTH = re.compile(r'\b(?:'+'|'.join(MONTHS)+r')\b')
TEENS = ('thirteen','fourteen','fifteen','sixteen','seventeen','eighteen','nineteen')
TENS = ('twenty','thirty','forty','fifty','sixty','seventy','eighty','ninety')
NUMBER_WORDS = {
    'zero':0,**POSITIVE_NUMBER_WORDS,**dict(zip(TEENS,range(13,20))),**dict(zip(TENS,range(20,100,10))),
    **{f'{decade}-{word}':value+int(unit) for decade,value in zip(TENS,range(20,100,10))
       for word,unit in POSITIVE_NUMBER_WORDS.items() if int(unit)<10},
}
DAYS = r'(\d{1,2}|'+ '|'.join(NUMBER_WORDS)+r')'


def values(pattern, text):
    return tuple(dict.fromkeys(v.upper() for v in pattern.findall(text)))


def period(text):
    explicit = r'20\d{2}-\d{2}-\d{2}'
    dates = re.findall(r'(?<![\d-])'+explicit+r'(?![\d-])',text)
    named = re.search(r'\b(?:for|from|between|dated|within|starting)\s+('+explicit+r')\s+(?:through|to|and)\s+('+explicit+r')\b',text)
    if dates:
        if len(dates)!=2 or not named or named[1]>named[2]:
            return None
        try:
            return date.fromisoformat(named[1]).isoformat(),date.fromisoformat(named[2]).isoformat()
        except ValueError:
            return None
    years = YEARS.findall(text)
    month_refs = re.findall(r'\b(20\d{2})-(0[1-9]|1[0-2])(?![\d-])',text)
    quarter = re.findall(r'\b(?:(20\d{2})[- ]q([1-4])|q([1-4]) (20\d{2}))\b',text)
    if len(years)==1 and not MONTH.search(text) and not re.search(r'\bfiscal|rolling|previous|prior\b',text):
        if len(month_refs)==1 and not quarter:
            year,month = map(int,month_refs[0])
            return date(year,month,1).isoformat(),date(year,month,monthrange(year,month)[1]).isoformat()
        if len(quarter)==1 and not month_refs:
            before,first,second,after = quarter[0]
            year = int(before or after); month = 3*int(first or second)
            return date(year,month-2,1).isoformat(),date(year,month,monthrange(year,month)[1]).isoformat()
    half = re.search(r'\b(first|second) half of (20\d{2})\b', text)
    if half and len(set(years)) == 1 and not MONTH.search(text):
        year = half[2]
        return (year+'-01-01',year+'-06-30') if half[1]=='first' else (year+'-07-01',year+'-12-31')
    return scoped_analytics.calendar_period(text)


def placeholders(params, name, items):
    keys = [f'{name}{i}' for i in range(len(items))]
    params.update(zip(keys,items))
    return ','.join(':'+key for key in keys)


def appointment(text):
    practices = values(PRACTICE,text)
    window = period(text)
    if not practices or len(practices)>2 or not window or ('scheduled' not in text and 'kept appointments' not in text) or not primary_findings.covers(
        PRACTICE.sub('',text), 'appointment appointments scheduled count counts practice status final each rescheduled '
        'distinct unique cancelled canceled marked no show flag booked kept average recorded booking lead time days '
        'two decimals inclusive above over below missing without decimal places overlap both scheduled date dates well '
        'earliest latest split not ending ended ids number once most given among group overall total ever separate month flags report',
    ):
        return None
    params = {'start':window[0],'end':window[1]}
    chosen = placeholders(params,'practice',practices)
    base = f'FROM appointment WHERE organization_id IN ({chosen}) AND scheduled_date BETWEEN :start AND :end'
    if (len(practices)==1 and 'scheduled' in text and re.search(r'\b(?:overall|total)\b',text)
            and re.search(r'\bkept\b',text) and re.search(r'\bever (?:marked )?no.show\b',text)
            and re.search(r'\bseparat(?:e|ely)\b',text)
            and not re.search(r'\b(?:distinct|patients?|cancelled|canceled|rescheduled|status|average|lead time|by)\b',text)):
        return Workflow('scheduled_kept_and_no_show',
            f"""SELECT count(*) AS scheduled_appointments,count(CASE WHEN kept=1 THEN 1 END) AS kept_appointments,
                count(CASE WHEN ever_no_show=1 THEN 1 END) AS ever_no_show_appointments {base}""",params)
    if len(practices)==2:
        if re.search(r'\bdistinct patients?\b',text) and 'kept' in text and re.search(r'\b(?:for each|by practice)\b',text):
            sql = f"""WITH scoped AS (SELECT organization_id,count(DISTINCT patient_id) AS kept_people {base}
                                      AND kept=1 GROUP BY organization_id), requested(id) AS (VALUES (:practice0),(:practice1))
                      SELECT id AS organization_id,coalesce(kept_people,0) AS patients_with_kept_appointments
                      FROM requested LEFT JOIN scoped ON id=organization_id ORDER BY id"""
            return Workflow('kept_patients_by_practice',sql,params,('organization_id',))
        if re.search(r'\b(?:for each|by practice)\b',text) and re.search(r'\bno.show\b',text):
            sql = f"""WITH scoped AS (
                          SELECT organization_id,count(*) AS scheduled,count(CASE WHEN ever_no_show=1 THEN 1 END) AS no_show {base}
                          GROUP BY organization_id), requested(id) AS (VALUES (:practice0),(:practice1))
                      SELECT id AS organization_id,coalesce(scheduled,0) AS scheduled_appointments,
                             coalesce(no_show,0) AS ever_no_show_appointments
                      FROM requested LEFT JOIN scoped ON id=organization_id ORDER BY id"""
            return Workflow('appointments_by_practice',sql,params,('organization_id',))
        return None
    if all(term in text for term in ('appointment ids','scheduled','ended kept')):
        sql = f"""SELECT count(*) AS scheduled_appointments,
                  count(CASE WHEN kept=1 THEN 1 END) AS kept_appointments {base}"""
        return Workflow('scheduled_and_kept_appointments',sql,params)
    if all(term in text for term in ('earliest','latest','ever no-show','scheduled dates')):
        sql = f"""SELECT min(scheduled_date) AS earliest_scheduled_date,max(scheduled_date) AS latest_scheduled_date,
                  count(*) AS ever_no_show_appointments {base} AND ever_no_show=1"""
        return Workflow('appointment_no_show_dates',sql,params,nullable=('earliest_scheduled_date','latest_scheduled_date'))
    if all(term in text for term in ('kept and not kept','missing booking lead time','each group')):
        sql = f"""SELECT kept,count(*) AS appointments,count(CASE WHEN lead_time_days IS NULL THEN 1 END)
                             AS appointments_without_recorded_lead_time {base} GROUP BY kept ORDER BY kept"""
        return Workflow('appointment_recorded_lead_time_availability',sql,params,('kept',))
    cancelled = bool(re.search(r'\bever (?:marked )?cancel(?:l)?ed\b',text))
    if cancelled and re.search(r'\b(?:no.show)\b',text) and 'distinct' not in text:
        sql = f"""SELECT count(CASE WHEN ever_cancelled=1 THEN 1 END) AS cancelled_appointments,
                       count(CASE WHEN ever_cancelled=1 AND ever_no_show=1 THEN 1 END) AS cancelled_and_no_show_appointments {base}"""
        return Workflow('appointment_flag_intersection',sql,params)
    if cancelled and re.search(r'\b(?:distinct|unique) patients\b',text) and 'no-show' not in text:
        sql = f"""SELECT count(DISTINCT patient_id) AS scheduled_patients,
                       count(DISTINCT CASE WHEN ever_cancelled=1 THEN patient_id END) AS patients_with_cancelled_appointment {base}"""
        return Workflow('appointment_patients',sql,params)
    if 'final status' in text and 'rescheduled' in text:
        no_show = re.search(r'\bno.show\b',text)
        if no_show and 'separate' not in text:
            return None
        separate_no_show = (',count(CASE WHEN ever_no_show=1 THEN 1 END) AS ever_no_show_appointments'
                            if no_show else '')
        sql = f"""SELECT coalesce(final_status,'missing') AS final_status,count(*) AS appointments,
                       count(CASE WHEN ever_rescheduled=1 THEN 1 END) AS ever_rescheduled_appointments{separate_no_show}
                {base} GROUP BY final_status ORDER BY 1"""
        return Workflow('appointment_latest_status',sql,params,('final_status',))
    if 'lead time' not in text:
        return None
    if 'average' in text and 'kept' in text and re.search(r'\b(?:two|2) decimal',text):
        sql = f"""SELECT round(avg(lead_time_days),2) AS average_booking_lead_time_days,
                       count(lead_time_days) AS kept_appointments_with_recorded_lead_time {base} AND kept=1"""
        return Workflow('appointment_kept_lead_time',sql,params,nullable=('average_booking_lead_time_days',))
    threshold = re.search(r'\bup to '+DAYS+r' days(?: inclusive)?\b',text)
    above = re.search(r'\b(?:above|over) '+DAYS+r' days\b',text)
    if threshold and above and threshold[1]==above[1] and ('no recorded' in text or 'missing' in text):
        params['days'] = int(NUMBER_WORDS.get(threshold[1],threshold[1]))
        sql = f"""SELECT count(CASE WHEN lead_time_days<=:days THEN 1 END) AS at_or_below_requested_days,
                       count(CASE WHEN lead_time_days>:days THEN 1 END) AS above_requested_days,
                       count(*)-count(lead_time_days) AS missing_lead_time {base}"""
        return Workflow('appointment_lead_time_breakdown',sql,params)
    return None


def payer(text):
    payers = values(PAYER,text)
    if len(payers)!=1 or not primary_findings.covers(PAYER.sub('',text),
        'claim claims count counts recorded group groups rows row service services start starts starting received '
        'metrics inclusion include included version status statuses final adjudication claim type dollars allowed paid '
        'separate amounts amount positive zero negative missing total member month rosters roster distinct patient count '
        'both only sum rounded two decimals decimal places network report',
    ):
        return None
    years = set(YEARS.findall(text))
    months = tuple(dict.fromkeys(MONTH.findall(text)))
    params = {'payer':payers[0]}
    if 'roster' in text and 'both' in text and 'only' in text and len(years)==1 and len(months)==2 and 'claim' not in text:
        year, = years
        params.update(first=f'{year}-{MONTHS[months[0]]:02d}',second=f'{year}-{MONTHS[months[1]]:02d}')
        sql = """WITH p AS (SELECT patient_id,max(substr(month,1,7)=:first) AS a,max(substr(month,1,7)=:second) AS b
                         FROM member_month WHERE payer_id=:payer AND substr(month,1,7) IN (:first,:second)
                           AND patient_id IS NOT NULL GROUP BY patient_id)
                 SELECT count(CASE WHEN a=1 AND b=1 THEN 1 END) AS in_both_months,
                        count(CASE WHEN a=1 AND b=0 THEN 1 END) AS first_month_only,
                        count(CASE WHEN a=0 AND b=1 THEN 1 END) AS second_month_only FROM p"""
        return Workflow('payer_roster_overlap',sql,params)
    if len(years)!=1 or len(months)!=1 or 'claim' not in text or not re.search(r'\bservice starts?\b',text):
        return None
    year, = years
    month = MONTHS[months[0]]
    params.update(start=date(int(year),month,1).isoformat(),end=date(int(year),month,monthrange(int(year),month)[1]).isoformat())
    base = 'FROM payer_claim WHERE payer_id=:payer AND service_from BETWEEN :start AND :end'
    if 'version status' in text and 'received' in text and 'metrics' in text:
        sql = f"""SELECT coalesce(version_status,'missing') AS version_status,count(*) AS received_claims,
                       count(CASE WHEN counts_in_metrics=1 THEN 1 END) AS claims_in_metrics {base}
                GROUP BY version_status ORDER BY 1"""
        return Workflow('claims_by_version',sql,params,('version_status',))
    if not re.search(r'\bcount(?:s)? in metrics\b',text):
        return None
    base += ' AND counts_in_metrics=1'
    if all(word in text for word in ('paid','positive','zero','negative','missing','total')):
        sql = f"""SELECT count(CASE WHEN paid_cents>0 THEN 1 END) AS positive,
                       count(CASE WHEN paid_cents=0 THEN 1 END) AS zero,
                       count(CASE WHEN paid_cents<0 THEN 1 END) AS negative,
                       count(*)-count(paid_cents) AS missing,count(*) AS total {base}"""
        return Workflow('claims_paid_amount_sign',sql,params)
    if 'allowed dollars' in text and 'member-month' in text and 'per member-month' in text:
        params['month'] = f'{year}-{month:02d}'
        sql = f"""WITH c AS (SELECT sum(allowed_cents)/100.0 AS allowed {base}),
                    m AS (SELECT count(*) AS n FROM member_month WHERE payer_id=:payer AND substr(month,1,7)=:month)
                SELECT round(allowed,2) AS total_allowed_dollars,n AS member_month_rows,
                       round(allowed/nullif(n,0),2) AS allowed_dollars_per_member_month FROM c,m"""
        return Workflow('claims_allowed_per_member_month',sql,params,
                        nullable=('total_allowed_dollars','allowed_dollars_per_member_month'))
    groupings = [('claim type','claim_type'),('network status','network_status'),('final adjudication status','final_status')]
    columns = [field for phrase,field in groupings if phrase in text]
    amounts = [label for label in ('allowed','paid') if label+' dollars' in text]
    if re.search(r'\b(?:allowed and paid|paid and allowed) dollars\b',text):
        amounts=['allowed','paid']
    if len(columns)==1 and amounts and 'by ' in text and re.search(r'\bclaim counts?\b',text):
        field, = columns
        totals = ', '.join(f'round(sum({amount}_cents)/100.0,2) AS {amount}_dollars' for amount in amounts)
        sql = f"""SELECT coalesce({field},'missing') AS {field},count(*) AS claims,
                       {totals} {base} GROUP BY {field} ORDER BY 1"""
        return Workflow('claims_dollars_breakdown',sql,params,(field,), tuple(amount+'_dollars' for amount in amounts))
    return None


def visit_comparison(text):
    match = re.search(r'\bcompare\b.*?\bstarting in (?:calendar )?(20\d{2}) (?:with|to) '
                      r'(?:those|groups) starting in (?:calendar )?(20\d{2})\b',text)
    codes = values(CODE,text)
    if (not match or len(codes)!=1 or len(set(YEARS.findall(text)))!=2 or MONTH.search(text)
            or not all(term in text for term in ('principal','inpatient visit groups','group count','distinct patient count'))
            or not primary_findings.covers(CODE.sub('',text),
                'compare principal inpatient visit group groups starting start calendar year count distinct patient')):
        return None
    return dict(code=codes[0].replace('.',''),first=match[1],second=match[2])


def visits(text):
    compare = visit_comparison(text)
    if compare:
        sql = """WITH periods(year) AS (VALUES (:first),(:second))
                 SELECT year,count(v.visit_group_id) AS inpatient_visit_groups,count(DISTINCT v.patient_id) AS distinct_patients
                 FROM periods LEFT JOIN visit_group v ON substr(v.start_date,1,4)=year AND v.has_inpatient=1
                   AND replace(upper(v.principal_icd10),'.','')=:code GROUP BY year ORDER BY year"""
        return Workflow('principal_inpatient_year_comparison',sql,compare,('year',))
    codes = values(CODE,text)
    window = period(text)
    returned = ed_return_after_discharge(text,codes,window)
    if returned is not None:
        return returned
    length_range = re.search(r'\blength of stay of '+DAYS+r' through '+DAYS+r' days inclusive\b',text)
    disposition = re.search(r'\bdisposition (?:of )?(home_health|home|skilled_nursing|rehab|hospice|expired|transfer)\b',text)
    if (len(codes)==1 and window and disposition and 'principal' in text and 'inpatient visit group' in text
            and 'recorded discharge disposition' in text and re.search(r'\btotal (?:inpatient )?group count\b',text)
            and primary_findings.covers(CODE.sub('',text.replace(disposition[0],'disposition',1)),
                  'principal inpatient visit group groups starting start calendar year group count total recorded discharge disposition use named exactly')):
        return Workflow('principal_inpatient_recorded_disposition',
            """SELECT count(*) AS total_principal_inpatient_groups,
                      count(CASE WHEN disposition=:disposition THEN 1 END) AS groups_in_recorded_disposition
               FROM visit_group WHERE has_inpatient=1 AND replace(upper(principal_icd10),'.','')=:code
               AND start_date BETWEEN :start AND :end""",
            {'code':codes[0].replace('.',''),'start':window[0],'end':window[1],'disposition':disposition[1]})
    wording = text.replace(length_range[0],'length of stay',1) if length_range else text
    if len(codes)!=1 or not window or 'principal' not in text or 'visit group' not in text or not primary_findings.covers(
        CODE.sub('',wording),'principal inpatient visit group groups starting start calendar year days day total count counts '
        'known discharge dates date missing disposition recorded include including present average length stay stays '
        'longer less more than no six five two decimals decimal places contributed value flag without half second '
        'zero through inclusive home health separate eight four three',
    ):
        return None
    params = {'code':codes[0].replace('.',''),'start':window[0],'end':window[1]}
    base = "FROM visit_group WHERE replace(upper(principal_icd10),'.','')=:code AND start_date BETWEEN :start AND :end"
    if 'with the inpatient flag' in text and 'without' in text and 'total' in text:
        sql = f"""SELECT count(*) AS total_groups,count(CASE WHEN has_inpatient=1 THEN 1 END) AS groups_with_inpatient,
                       count(*)-count(CASE WHEN has_inpatient=1 THEN 1 END) AS groups_without_inpatient {base}"""
        return Workflow('principal_visit_inpatient_flags',sql,params)
    if 'inpatient visit group' not in text:
        return None
    base += ' AND has_inpatient=1'
    if length_range and 'known discharge date' in text and 'recorded' in text:
        low,high = (int(NUMBER_WORDS.get(v,v)) for v in length_range.groups())
        if not 0<=low<=high:
            return None
        params.update(low=low,high=high)
        sql = f"""SELECT count(*) AS eligible_index_groups,count(CASE WHEN los_days BETWEEN :low AND :high THEN 1 END)
                             AS groups_in_stay_length_range {base} AND discharge_known=1 AND end_date IS NOT NULL"""
        return Workflow('known_inpatient_stay_length_interval',sql,params)
    if 'total groups' in text and 'separate counts' in text and re.search(r'\bdisposition (?:of )?home and home_health\b',text):
        sql = f"""SELECT count(*) AS groups,count(CASE WHEN disposition='home' THEN 1 END) AS home,
                         count(CASE WHEN disposition='home_health' THEN 1 END) AS home_health {base}"""
        return Workflow('recorded_home_and_home_health',sql,params)
    if 'known discharge date' in text and 'missing' in text and 'total' in text:
        sql = f"""SELECT count(CASE WHEN coalesce(discharge_known,0)<>1 OR end_date IS NULL THEN 1 END) AS missing_discharge_date,
                       count(CASE WHEN discharge_known=1 AND end_date IS NOT NULL THEN 1 END) AS known_discharge_date,
                       count(*) AS groups {base}"""
        return Workflow('inpatient_discharge_date_status',sql,params)
    if 'by recorded discharge disposition' in text and 'missing' in text:
        sql = f"""SELECT coalesce(disposition,'missing') AS discharge_disposition,count(*) AS groups {base}
                GROUP BY disposition ORDER BY 1"""
        return Workflow('inpatient_discharge_dispositions',sql,params,('discharge_disposition',))
    if 'average' in text and 'length' in text and re.search(r'\b(?:two|2) decimal',text) and 'contributed' in text:
        sql = f"""SELECT round(avg(los_days),2) AS average_recorded_stay_days,count(los_days) AS contributing_groups {base}"""
        return Workflow('inpatient_mean_stay',sql,params,nullable=('average_recorded_stay_days',))
    longer = re.search(r'\blonger than '+DAYS+r' days\b',text)
    shorter = re.search(r'\b'+DAYS+r' days or less\b',text)
    if longer and shorter and NUMBER_WORDS.get(longer[1],longer[1])==NUMBER_WORDS.get(shorter[1],shorter[1]) and re.search(
            r'\b(?:without a|no|missing) recorded length\b',text):
        params['days'] = int(NUMBER_WORDS.get(longer[1],longer[1]))
        sql = f"""SELECT count(CASE WHEN los_days>:days THEN 1 END) AS stays_above_requested_days,
                       count(CASE WHEN los_days<=:days THEN 1 END) AS stays_at_or_below_requested_days,
                       count(*)-count(los_days) AS stays_without_recorded_length {base}"""
        return Workflow('inpatient_stay_length_breakdown',sql,params)
    return None


def ed_return_after_discharge(text, codes, window):
    span = re.search(r'\b'+DAYS+r' (?:through|to) '+DAYS+r' days after discharge\b', text)
    if (len(codes)!=1 or not window or not span
            or not all(term in text for term in ('principal','inpatient visit groups','known discharge date',
                        'same patient','ed visit group','did and did not','index group count'))
            or not primary_findings.covers(CODE.sub('',text.replace(span[0],'',1)),
                'among principal inpatient visit groups group starting known discharge date ed same did not eligible index count calendar year')):
        return None
    low, high = (int(NUMBER_WORDS.get(value,value)) for value in span.groups())
    if not 1<=low<=high<=90:
        return None
    sql = """WITH eligible AS (
        SELECT EXISTS(SELECT 1 FROM visit_group e WHERE e.patient_id=i.patient_id
                      AND e.visit_group_id<>i.visit_group_id AND e.has_ed=1
                      AND e.start_date BETWEEN date(i.end_date,:first) AND date(i.end_date,:last)) AS returned
        FROM visit_group i WHERE i.has_inpatient=1 AND i.discharge_known=1 AND i.end_date IS NOT NULL
          AND i.start_date BETWEEN :start AND :end AND replace(upper(i.principal_icd10),'.','')=:code
    ) SELECT count(*) AS eligible_index_groups,count(CASE WHEN returned=1 THEN 1 END) AS groups_with_ed_return,
             count(CASE WHEN returned=0 THEN 1 END) AS groups_without_ed_return FROM eligible"""
    return Workflow('ed_return_after_discharge',sql,dict(start=window[0],end=window[1],
                    code=codes[0].replace('.',''),first=f'+{low} days',last=f'+{high} days'))


def paired_results(text):
    codes = values(CODE,text)
    window = period(text)
    if (len(codes)!=1 or not window or not all(term in text for term in (
            'exact','chart diagnosis cohort','current usable','potassium','creatinine','same date','denominator'))
            or not primary_findings.covers(CODE.sub('',text),
                'exact chart diagnosis cohort distinct count people current usable potassium creatinine result results same date denominator eligible')):
        return None
    params = {'code':codes[0].replace('.',''),'start':window[0],'end':window[1]}
    sql = """WITH cohort AS (SELECT DISTINCT patient_id FROM condition WHERE replace(upper(icd10),'.','')=:code),
                pairs AS (SELECT m.patient_id,m.event_date FROM measurement m JOIN cohort USING(patient_id)
                          WHERE event_date BETWEEN :start AND :end AND result_current=1 AND excluded_reason IS NULL
                            AND value IS NOT NULL AND concept IN ('potassium','creatinine')
                          GROUP BY m.patient_id,m.event_date HAVING count(DISTINCT concept)=2)
            SELECT (SELECT count(*) FROM cohort) AS cohort_denominator,
                   count(DISTINCT patient_id) AS patients_with_same_day_potassium_and_creatinine FROM pairs"""
    return Workflow('cohort_measurement_pair',sql,params)


def observed_member_months(text):
    if not re.search(r'\bmember[- ]months?\b',text):
        return None
    window = period(text)
    if not window or not primary_findings.covers(PRACTICE.sub('',text), 'calendar month months member count counts counted '
            'number observed recorded rows row member distinct unique patient patients practice practices line business '
            'missing payer id ids own group separate groups compare attributed include zero each every keep exists list'):
        return None
    params = {'first':window[0][:7], 'last':window[1][:7]}
    binding = ' FROM member_month WHERE substr(month,1,7) BETWEEN :first AND :last'
    if 'line of business' in text and 'missing' in text and 'distinct' in text and re.search(r'\brows?\b',text):
        group = "coalesce(line_of_business,'missing')"
        sql = f'SELECT {group} AS line_of_business,count(*) AS member_months,count(DISTINCT patient_id) AS people' + binding
        return Workflow('member_month_rollup',sql+' GROUP BY 1 ORDER BY 1',params,('line_of_business',))
    practices = values(PRACTICE,text)
    if practices and len(practices)<=8 and 'attribut' in text and 'rows' in text and 'distinct' in text:
        selected = placeholders(params,'practice',practices)
        grouped = f'SELECT attribution_practice_id,count(*) AS member_months,count(DISTINCT patient_id) AS people'
        sql = grouped+binding+f' AND attribution_practice_id IN ({selected}) GROUP BY 1 ORDER BY 1'
        return Workflow('member_month_practice_rollup',sql,params,('attribution_practice_id',))
    if 'missing payer' in text and 'by month' in text:
        sql = "SELECT substr(month,1,7) AS month,count(CASE WHEN payer_id IS NULL THEN 1 END) AS missing_payer"+binding
        return Workflow('member_month_missing_payer_by_month',sql+' GROUP BY 1 ORDER BY 1',params,('month',))
    return None


def member_month_overlap(text):
    months = tuple(dict.fromkeys(re.findall(r'\b20\d{2}-(?:0[1-9]|1[0-2])(?![\d-])',text)))
    if len(months)!=2 or not primary_findings.covers(text, 'member month rows recorded patient patients distinct '
        'people count counts number month every each overlap intersection both totals first second well'):
        return None
    if not re.search(r'\b(?:distinct|unique) (?:people|patients)\b',text) or not ('both' in text and 'each month' in text):
        return None
    params = {'first':months[0],'second':months[1]}
    sql = """WITH memberships AS (
                  SELECT patient_id,max(substr(month,1,7)=:first) AS first,max(substr(month,1,7)=:second) AS second
                  FROM member_month WHERE substr(month,1,7) IN (:first,:second) AND patient_id IS NOT NULL
                  GROUP BY patient_id
                )
                SELECT coalesce(sum(first),0) AS first_month_people,coalesce(sum(second),0) AS second_month_people,
                       coalesce(sum(first AND second),0) AS people_in_both_months FROM memberships"""
    return Workflow('member_month_overlap',sql,params)


def chart_claims(text):
    if not re.search(r'\bclaims?\b',text) or not re.search(r'\bservice dates?\b',text):
        return None
    window = period(text)
    if not window or not primary_findings.covers(CODE.sub('',text), 'claims claim ids lifecycle flags service dates date '
            'received recorded claims table cash payer pay paid reversal amount dollars sum charges billed '
            'net ever denied then final status counts count break down missing own group number total nonmissing contributed '
            'principal diagnosis calendar month q among use shown'):
        return None
    params = {'start':window[0],'end':window[1]}
    source = ' FROM claim WHERE service_date BETWEEN :start AND :end'
    codes = values(CODE,text)
    if codes:
        if len(codes)!=1 or not all(bit in text for bit in ('principal diagnosis','cash date','reversal date','count')):
            return None
        params['code']=codes[0].replace('.','')
        sql = ('SELECT count(*) AS claims,count(first_payer_cash_date) AS with_cash_date,'
               'count(first_reversal_date) AS with_reversal'+source+" AND replace(upper(principal_diagnosis),'.','')=:code")
        return Workflow('claim_lifecycle_dates',sql,params)
    if all(bit in text for bit in ('ever denied','denied then paid','total')):
        sql = ('SELECT count(*) AS claims,count(CASE WHEN ever_denied=1 THEN 1 END) AS ever_denied,'
               'count(CASE WHEN denied_then_paid=1 THEN 1 END) AS denied_then_paid'+source)
        return Workflow('claim_denial_lifecycle',sql,params)
    if all(bit in text for bit in ('sum','dollars','net payer cash','billed charges','nonmissing billed amount')):
        sql = ('SELECT sum(net_payer_cash_cents)/100.0 AS net_cash_usd,sum(billed_cents)/100.0 AS billed_usd,'
               'count(billed_cents) AS billed_claims'+source)
        return Workflow('claim_cash_and_charges',sql,params,nullable=('net_cash_usd','billed_usd'))
    if 'final status' in text and 'missing' in text and 'counts' in text:
        sql = "SELECT coalesce(final_status,'missing') AS status,count(*) AS claims"+source+' GROUP BY 1 ORDER BY 1'
        return Workflow('claim_status_rollup',sql,params,('status',))
    return None


DIAGNOSIS_PREFIX = re.compile(r'\b(?:beginning|begins|starting with)\s+([a-z]\d[a-z0-9])\b',re.I)


def chronic_diagnosis_transfer(text):
    match = DIAGNOSIS_PREFIX.search(text)
    window = period(text)
    if not match or not window or not re.search(r'\bchart(?:[- ]recorded)? diagnosis\b',text):
        return None
    residual = DIAGNOSIS_PREFIX.sub('',text)
    if not primary_findings.covers(residual,'chart diagnosis code prefix standing cohort size total count distinct unique full '
                                 'patients received recorded people apixaban rivaroxaban lama dispensing completed '
                                 'encounter calendar year among use copd one least whose'):
        return None
    if 'cohort' not in text or not any(word in text for word in ('size','total')):
        return None
    params = {'code':match[1].upper()+'%','start':window[0],'end':window[1]}
    base = "WITH p AS (SELECT DISTINCT patient_id FROM condition WHERE upper(icd10) LIKE :code AND patient_id IS NOT NULL)"
    if 'lama' in text and 'dispensing' in text:
        where = "drug_class='lama'"
        relation = 'fill'; clock='fill_date'; label='patients_with_lama_dispensing'
    elif all(bit in text for bit in ('apixaban','rivaroxaban','dispensing')):
        where = "(lower(drug_name) LIKE '%apixaban%' OR lower(drug_name) LIKE '%rivaroxaban%')"
        relation='fill'; clock='fill_date'; label='patients_with_either_dispensing'
    elif 'completed encounter' in text:
        where = "lower(status)='completed'"
        relation='encounter'; clock='event_date'; label='patients_with_completed_encounter'
    else:
        return None
    sql = base + f""", included AS (SELECT DISTINCT patient_id FROM {relation}
                           WHERE {clock} BETWEEN :start AND :end AND {where})
                SELECT count(*) AS chart_cohort_size,count(included.patient_id) AS {label}
                FROM p LEFT JOIN included USING(patient_id)"""
    return Workflow('prefix_chart_diagnosis_plus_received_event',sql,params)


def medication_year_overlap(text):
    years = tuple(dict.fromkeys(YEARS.findall(text)))
    if len(years)!=2 or not all(bit in text for bit in ('metformin','dispensing','intersection','distinct patients')):
        return None
    if not primary_findings.covers(text,'distinct patients received pharmacy dispensing metformin count intersection '
                                    'only least one more at duplicate patient recorded year'):
        return None
    params = {'first':years[0],'second':years[1]}
    sql = """WITH courses AS (SELECT patient_id,max(substr(fill_date,1,4)=:first) AS first,
                               max(substr(fill_date,1,4)=:second) AS second FROM fill
                               WHERE lower(drug_name) LIKE '%metformin%' AND patient_id IS NOT NULL
                               AND substr(fill_date,1,4) IN (:first,:second) GROUP BY patient_id)
               SELECT count(*) AS patients_with_dispensing_in_both_years FROM courses WHERE first=1 AND second=1"""
    return Workflow('medication_year_overlap',sql,params)


def observed_quality(text):
    window = period(text)
    if not window:
        return None
    params = dict(start=window[0],end=window[1])
    usable = 'result_current=1 AND excluded_reason IS NULL AND value IS NOT NULL AND event_date BETWEEN :start AND :end'
    if re.search(r'\b(?:hba1c|a1c)\b',text) and 'current usable' in text and 'distinct patients' in text:
        bound = re.search(r'\b(?:ever had (?:a )?value )?(above|at or above|below|at or below) (\d{1,3}(?:\.\d+)?)\s*(?:percent\b|%)',text)
        if (not bound or 'event date' not in text or 'had a measurement' not in text
                or not primary_findings.covers(text.replace(bound[0],'',1),
                   'observed current usable hba c results event date dates distinct measurement measurements had ever '
                   'value values measured calendar year')):
            return None
        threshold = float(bound[2])
        if not 0<threshold<=100:
            return None
        params['threshold'] = threshold
        operator = {'above':'>','at or above':'>=','below':'<','at or below':'<='}[bound[1]]
        sql = f"""SELECT count(DISTINCT patient_id) AS patients_with_usable_hba1c,
                  count(DISTINCT CASE WHEN value {operator} :threshold THEN patient_id END) AS patients_meeting_threshold
                  FROM measurement WHERE concept IN ('a1c','hba1c') AND lower(unit) IN ('%','percent') AND {usable}"""
        return Workflow('observed_hba1c_threshold',sql,params)
    if ('received immunization record' in text and 'distinct patients' in text
            and 'without interpreting administration status' in text and 'number of immunization records' in text
            and primary_findings.covers(text,'distinct received immunization record records dated count counts '
                                         'without interpreting administration status least calendar year too')):
        sql = """SELECT count(DISTINCT patient_id) AS people_with_received_records,count(*) AS received_records
                 FROM immunization WHERE event_date BETWEEN :start AND :end"""
        return Workflow('received_immunization_records',sql,params)
    practices = values(PRACTICE,text)
    if (len(practices)==1 and all(term in text for term in ('completed encounters','distinct encounters',
                                                          'distinct patients','status completed'))
            and primary_findings.covers(PRACTICE.sub('',text),
                'among completed encounters encounter dated event date count counts distinct use received status calendar year')):
        sql = """SELECT count(DISTINCT encounter_id) AS completed_encounters,count(DISTINCT patient_id) AS people
                 FROM encounter WHERE event_date BETWEEN :start AND :end AND organization_id=:practice
                   AND lower(status)='completed'"""
        return Workflow('completed_encounters_by_practice',sql,{**params,'practice':practices[0]})
    labs = values(LAB,text)
    if (labs and len(labs)<=4 and 'by organization' in text and 'current usable' in text
            and re.search(r'\bcreatinine (?:measurements?|observations?|results?)\b',text)
            and primary_findings.covers(LAB.sub('',text),
            'count counts current usable creatinine measurements measurement results observations by organization '
            'labs lab separate two three four keep calendar q observed event dates date year')):
        selected = placeholders(params,'lab',labs)
        sql = f"""SELECT organization_id,count(*) AS usable_measurements FROM measurement
                  WHERE concept='creatinine' AND organization_id IN ({selected}) AND {usable}
                  GROUP BY organization_id ORDER BY organization_id"""
        return Workflow('observed_creatinine_by_laboratory',sql,params,('organization_id',))
    return None


ENCOUNTER_TYPES = {
    'primary care':'primary_care', 'specialty follow up':'specialty_followup', 'urgent care':'urgent_care',
    'wellness':'wellness', 'telehealth':'telehealth', 'office':'office', 'telephone':'telephone',
}


def encounter_rollup(text, params):
    names = '|'.join(map(re.escape, ENCOUNTER_TYPES))
    normalized = text.replace('follow-up', 'follow up')
    matches = set(re.findall(r'\b('+names+r') encounters?\b', normalized))
    if (len(matches) != 1 or len(re.findall(r'\bhow many\b',normalized))!=2
            or not primary_findings.covers(normalized,
            'recorded encounter encounters event events date dates distinct unique count counts people patient patients '
            'primary care specialty follow urgent wellness telehealth office telephone had occurred number total')):
        return None
    mode, = matches
    sql = """SELECT count(*) AS encounters,count(DISTINCT patient_id) AS patients FROM encounter
             WHERE type=:encounter_type AND event_date BETWEEN :start AND :end"""
    # The dimension vocabulary distinguishes telephone, urgent care and primary care.
    # Do not count stays or grouped visits in an encounter-grain result.
    return Workflow('encounter_and_patient_totals',sql,{**params,'encounter_type':ENCOUNTER_TYPES[mode]})


def measurement_threshold_rollup(text):
    window = period(text)
    parts = re.split(r'\bhow many\b',text)
    if (not window or len(parts)!=3 or 'current' not in parts[1]
            or re.search(r'\b(?:last|latest|earliest|first|most recent|no|not|missing|without|each month|by month)\b',text)):
        return None
    concepts = {
        'hba1c': ('hba1c','a1c'),
        'egfr': ('egfr','estimated glomerular filtration rate'),
        'uacr': ('uacr','urine albumin to creatinine ratio'),
        'ldl': ('ldl','ldl cholesterol'),
    }
    normalized = text.replace('albumin-to-creatinine', 'albumin to creatinine')
    found = [concept for concept, names in concepts.items() if any(re.search(r'\b'+re.escape(name)+r'\b',normalized) for name in names)]
    analytes = sorted({name for names in concepts.values() for name in names},key=len,reverse=True)
    grammar = re.sub(r'\b(?:'+'|'.join(map(re.escape,analytes))+r')\b', 'measurement', normalized)

    comparison_rx = r'\b(above|over|below|under|at least|at most) (\d+(?:\.\d+)?)\s*(%)?'
    thresholds = list(re.finditer(comparison_rx,normalized))
    if (len(found)!=1 or len(thresholds)!=1 or not re.search(comparison_rx,parts[2])
            or not primary_findings.covers(grammar,
            'current result results recorded lab laboratory measured measurement measurements hba1c a1c egfr estimated '
            'glomerular filtration rate uacr urine albumin creatinine ratio ldl cholesterol reading readings value values '
            'window period date dates unique distinct below under above over least most count number')):
        return None
    concept, = found
    threshold, = thresholds
    if threshold[3] and concept!='hba1c':
        return None
    comparison = {'above':'>','over':'>','below':'<','under':'<','at least':'>=','at most':'<='}[threshold[1]]
    sql = f"""SELECT count(DISTINCT patient_id) AS patients_with_current_result,
                      count(DISTINCT CASE WHEN value {comparison} :threshold THEN patient_id END) AS patients_meeting_threshold
               FROM measurement WHERE concept=:concept AND result_current=1 AND event_date BETWEEN :start AND :end"""
    params = {'start':window[0],'end':window[1],'concept':concept,'threshold':float(threshold[2])}
    if concept=='hba1c':
        sql += " AND unit='%'"
    return Workflow('current_measurement_threshold_population',sql,params)


def claim_lifecycle_version_rollup(text):
    window, payers = period(text), values(PAYER,text)
    if (not window or len(payers)!=1 or not re.search(r'\bby (?:the recorded )?(?:number|count) of (?:received )?versions\b',text)
            or not primary_findings.covers(PAYER.sub('',text), 'claim claims service services date dates count counts '
                'recorded received number version versions separate groups group present keep')):
        return None
    return Workflow('claim_count_by_received_versions',
        """SELECT versions AS received_versions,count(*) AS claims
           FROM claim WHERE payer=:payer AND service_date BETWEEN :start AND :end GROUP BY versions ORDER BY versions""",
        {'start':window[0],'end':window[1],'payer':payers[0]},('received_versions',),('received_versions',))


def explicit_dual_counts(text):
    """Count events and people from one named relation and one complete interval."""
    window = period(text)
    if not window or not re.search(r'\b(?:distinct|unique)\s+(?:ed\s+)?(?:patients?|people)\b',text):
        return None
    params = {'start':window[0], 'end':window[1]}
    billing = re.sub(r'\brather than (?:the )?billing lines\b','',text)
    if re.search(r'\b(?:ed|emergency department) visits?\b',billing) and primary_findings.covers(
            billing,'count recorded ed emergency department visit visits distinct unique event events utilization'):
        sql = """SELECT count(*) AS ed_visits, count(DISTINCT patient_id) AS patients
                 FROM utilization_event WHERE kind='ed_visit' AND event_date BETWEEN :start AND :end"""
        return Workflow('ed_visit_and_patient_totals',sql,params)
    encounter = encounter_rollup(text, params)
    if encounter is not None:
        return encounter
    label = re.search(r'\b(?:how many|count)\s+(?:recorded |observed )?([a-z0-9 -]{2,50}?)\s+fills?\b',text)
    if not label:
        return None
    name = label.group(1).strip()
    remaining = re.sub(r'(?<!\w)'+re.escape(name)+r'(?!\w)','',text)
    if not primary_findings.covers(remaining,'we count total fills fill distinct unique observed observe recorded '
                                             'dispensing dispense records dates calendar year'):
        return None
    params['drug_class'] = re.sub(r'[ -]+','_',name)
    sql = """SELECT count(DISTINCT fill_id) AS fills, count(DISTINCT patient_id) AS patients
             FROM fill WHERE class_key=:drug_class AND fill_date BETWEEN :start AND :end
             HAVING EXISTS (SELECT 1 FROM drug_class_vocabulary WHERE drug_class=:drug_class)"""
    return Workflow('dispensing_and_patient_totals',sql,params)


def net_claim_totals(text):
    """Use one net lifecycle row per claim when the request specifies adjudicated net paid."""
    payers = values(PAYER,text)
    window = period(text)
    if (not window or len(payers)!=1 or not re.search(r'\bnet payer paid\b',text)
            or not re.search(r'\b(?:claim count|count of claims|number of claims|how many claims)\b',text)
            or not re.search(r'\b(?:allowed amount|allowed dollars|total allowed)\b',text)
            or not primary_findings.covers(PAYER.sub('',text),
                'payer claim claims count totals total service services date dates allowed dollars '
                'amount amounts paid adjudicated net recorded use calendar year sum')):
        return None
    sql = """SELECT count(DISTINCT claim_id) AS claims,
                    round(sum(allowed_cents)/100.0,2) AS allowed_dollars,
                    round(sum(net_payer_paid_cents)/100.0,2) AS net_payer_paid_dollars
             FROM claim WHERE payer=:payer AND service_date BETWEEN :start AND :end"""
    return Workflow('adjudicated_claim_totals',sql,{'payer':payers[0],'start':window[0],'end':window[1]},
                    nullable=('allowed_dollars','net_payer_paid_dollars'))


def governed_rollups(text):
    """Compile compatible counts from the source that owns the requested measure."""
    window = period(text)
    if not window:
        return None
    params = {'start': window[0], 'end': window[1]}
    labels = text.replace('30-day', '30 day')
    if (re.search(r'\binpatient stays?\b', labels) and re.search(r'\bknown discharges?\b', labels)
            and re.search(r'\brecorded 30 day readmissions?\b', labels)
            and primary_findings.covers(labels, 'inpatient stay stays discharged discharge discharges known count '
                'recorded day readmission readmissions index date dates number use')):
        return Workflow('recorded_inpatient_stay_readmissions',
            """SELECT count(*) AS known_inpatient_discharges,count(CASE WHEN readmitted_30d=1 THEN 1 END) AS recorded_30d_readmissions
               FROM stay WHERE type='inpatient' AND discharge_known=1 AND discharge_date BETWEEN :start AND :end""",
            params)
    payers = values(PAYER, text)
    if (len(payers)==1 and re.search(r'\bever (?:had a denial|denied)\b', text)
            and re.search(r'\b(?:later|subsequently) paid\b', text)
            and primary_findings.covers(PAYER.sub('', text), 'payer claim claims service services date dates ever had denial '
                'denied later paid subsequently count number')):
        params['payer'] = payers[0]
        return Workflow('governed_payer_claim_denial_lifecycle',
            """SELECT count(CASE WHEN ever_denied=1 THEN 1 END) AS ever_denied,
                      count(CASE WHEN ever_denied=1 AND denied_then_paid=1 THEN 1 END) AS denied_then_paid
               FROM claim WHERE payer=:payer AND service_date BETWEEN :start AND :end""",params)
    lag = re.search(r'\bmore than '+DAYS+r' days\b', text)
    if (lag and re.search(r'\b(?:lab|laboratory) stream\b|\b(?:lab|laboratory) stream[ -]records\b', text)
            and re.search(r'\bevent dates?\b', text) and re.search(r'\b(?:the |on the )?same day\b|\bon the event day\b', text)
            and primary_findings.covers(text, 'laboratory lab stream record records event dates date received '
                'available count counts same day days more later than after '+ ' '.join(NUMBER_WORDS))):
        params['days'] = int(NUMBER_WORDS.get(lag[1],lag[1]))
        return Workflow('record_receipt_lag',
            """SELECT count(CASE WHEN date(available_date)=date(event_date) THEN 1 END) AS available_on_event_day,
                      count(CASE WHEN julianday(available_date)-julianday(event_date)>:days THEN 1 END) AS available_after_requested_days
               FROM record WHERE stream='labs' AND event_date BETWEEN :start AND :end""",params)
    return None


def cohort_observed_outcomes(subject, cohort, params):
    """Keep membership, event evidence and each requested intersection separate."""
    grammar = ('chart exact icd code diagnosis diagnoses coded include including full complete documented problem list '
               'records entries count number total subset patient patients people distinct unique cohort')
    emissions = []
    filters = {}
    if re.search(r'\bboth\b',subject) and 'current' in subject and re.search(r'\bresults?\b',subject):
        concepts = {'egfr':'egfr','potassium':'potassium','creatinine':'creatinine',
                    'hba1c':'hba1c','urine albumin to creatinine ratio':'uacr','ldl':'ldl'}
        matched = [name for label,name in concepts.items() if re.search(r'\b'+re.escape(label)+r'\b',subject)]
        stripped = re.sub(r'\b(?:'+'|'.join(map(re.escape,concepts))+r')\b','',subject)
        if (len(matched)!=2 or subject.count('how many')>1 or 'total' in subject
                or not primary_findings.covers(stripped,grammar+' both current result results date dates')):
            return None
        first,second = matched
        filters.update(first=first,second=second)
        sql = f"""WITH cohort AS ({cohort}), paired AS (
                   SELECT patient_id FROM measurement JOIN cohort USING(patient_id)
                   WHERE concept IN (:first,:second) AND result_current=1 AND event_date BETWEEN :start AND :end
                   GROUP BY patient_id HAVING count(DISTINCT concept)=2)
                   SELECT count(*) AS patients_with_both_current_results FROM paired"""
        return Workflow('chart_cohort_with_two_current_tests',sql,{**params,**filters})
    if re.search(r'\bprincipal diagnosis on a claim\b',subject) and 'subset' in subject and 'any claim' in subject:
        if not primary_findings.covers(subject,grammar+' any claim claims service date dates principal within whose'):
            return None
        sql = f"""WITH cohort AS ({cohort}), scoped AS (
                   SELECT c.patient_id, max(CASE WHEN replace(upper(a.principal_diagnosis),'.','')=:code THEN 1 ELSE 0 END) AS principal
                   FROM cohort c JOIN claim a ON a.patient_id=c.patient_id AND a.service_date BETWEEN :start AND :end
                   GROUP BY c.patient_id)
                   SELECT count(*) AS patients_with_claim, count(CASE WHEN principal=1 THEN 1 END) AS patients_with_principal_claim
                   FROM scoped"""
        return Workflow('chart_cohort_claim_presence_and_principal_status',sql,params)
    if ('count the total patients' in subject and 'dispensing record' in subject
            and (ingredient := re.search(r'\b(apixaban|rivaroxaban|warfarin) dispensing record\b',subject))
            and primary_findings.covers(subject.replace(ingredient[1],''),grammar+' among dispensing record records')):
        sql = f"""WITH cohort AS ({cohort})
                   SELECT count(*) AS cohort, count(*) FILTER(WHERE EXISTS(
                       SELECT 1 FROM fill f WHERE f.patient_id=c.patient_id
                       AND f.fill_date BETWEEN :start AND :end AND lower(f.drug_name) LIKE '%'||:ingredient||'%'
                   )) AS patients_with_recorded_dispensing FROM cohort c"""
        return Workflow('chart_cohort_dispensed_ingredient',sql,{**params,'ingredient':ingredient[1]})
    if (re.search(r'\binpatient stays? (?:admitted|starting)\b',subject)
            and primary_findings.covers(subject,grammar+' members inpatient stays stay admitted starting recorded')):
        sql = f"""WITH cohort AS ({cohort})
                   SELECT count(DISTINCT s.patient_id) AS patients_with_inpatient_stays FROM stay s
                   JOIN cohort USING(patient_id) WHERE s.type='inpatient' AND s.admit_date BETWEEN :start AND :end"""
        return Workflow('chart_cohort_inpatient_stay_starts',sql,params)
    dispenses = re.search(r'\b(statin|metformin|loop diuretic|arni|mra|sglt2 inhibitor) (?:fill|dispensing record)\b',subject)
    if dispenses:
        remaining = subject.replace(dispenses[1],'')
        if (subject.count('how many')>1 or 'total' in subject
                or not primary_findings.covers(remaining,grammar+' recorded dispensing record fill had among')):
            return None
        filters['drug_class'] = re.sub(r'[ -]+','_',dispenses[1])
        emissions.append(("fill e","e.class_key=:drug_class AND e.fill_date BETWEEN :start AND :end",
                          "patients_with_recorded_fill"))
    elif ('independently' in subject and re.search(r'\bprimary care encounters?\b',subject)
            and re.search(r'\bed utilization events?\b',subject)):
        if not primary_findings.covers(subject,grammar+' primary care encounter encounters ed utilization event events groups independently'):
            return None
        emissions.extend([
            ('encounter e',"e.type='primary_care' AND e.event_date BETWEEN :start AND :end",'patients_with_primary_care'),
            ('utilization_event e',"e.kind='ed_visit' AND e.event_date BETWEEN :start AND :end",'patients_with_ed_visit'),
        ])
    if not emissions:
        return None
    columns = [f'count(CASE WHEN EXISTS(SELECT 1 FROM {table} WHERE e.patient_id=c.patient_id AND {where}) THEN 1 END) AS {label}'
               for table,where,label in emissions]
    return Workflow('chart_cohort_observed_events',
                    f"WITH cohort AS ({cohort}) SELECT {', '.join(columns)} FROM cohort c",
                    {**params,**filters})


def exact_cohort_rollup(text):
    """Treat the received chart cohort as an input relation with an independent outcome filter."""
    text = re.sub(r'(?<![\w.-])([a-z]\d[a-z0-9]\.[a-z0-9]{1,4})\.(?=\s|$)',r'\1',text)
    code_pattern = EXACT_CHART_CODE if 'exact chart diagnosis' in text else CODE
    codes = values(code_pattern,text)
    if (len(codes)!=1 or not re.search(r'\b(?:chart|problem[- ]list)\b',text)
            or not re.search(r'\b(?:count|how many|number of)\b',text)
            or re.search(r'\b(?:exclude|excluding|without|instead|only|no |never|per person)\b',text)):
        return None
    subject = code_pattern.sub('',text)
    params = {'code':codes[0].replace('.','')}
    cohort = """SELECT DISTINCT patient_id FROM condition
                WHERE patient_id IS NOT NULL AND replace(upper(icd10),'.','')=:code"""
    source_terms = ('exact icd chart coded code printed diagnosis diagnoses chart diagnoses problem list entries include '
                    'including both encounter documented recorded patient patients people members cohort denominator distinct unique number count use here')
    if not YEARS.search(text) and primary_findings.covers(subject,source_terms):
        return Workflow('exact_chart_cohort_count','SELECT count(*) AS patients FROM ('+cohort+')',params)
    window = period(text)
    if window:
        params.update(start=window[0],end=window[1])
        outcomes = cohort_observed_outcomes(subject,cohort,params)
        if outcomes is not None:
            return outcomes
    event = re.search(r'\b(?:emergency department|ed) visits?\b|\binpatient utilization events?\b',text)
    if (not window or not event or not re.search(r'\b(?:least one|with|had|of those)\b',text)
            or not primary_findings.covers(subject,source_terms+' copd asthma inpatient utilization event events '
                'emergency department ed visit visits least')):
        return None
    both = bool(re.search(r'\b(?:how many of (?:those|them)|(?:total|count|number of) (?:the )?cohort|in (?:the|that) cohort)\b',text))
    prefix = 'count(*) AS cohort,' if both else ''
    sql = f"""WITH cohort AS ({cohort})
              SELECT {prefix}count(CASE WHEN EXISTS(
                 SELECT 1 FROM utilization_event u WHERE u.patient_id=c.patient_id AND u.kind=:kind
                     AND u.event_date BETWEEN :start AND :end) THEN 1 END) AS patients_with_event
              FROM cohort c"""
    params.update(start=window[0],end=window[1],kind='inpatient' if 'inpatient' in event[0] else 'ed_visit')
    return Workflow('exact_chart_cohort_with_utilization',sql,params)


def claims_lifecycle_dates(text):
    payers, window = values(PAYER,text), period(text)
    if (not window or len(payers)!=1 or not re.search(r'\bservice dates?\b',text)
            or not primary_findings.covers(PAYER.sub('',text),'payer claim claims service services date dates counts count '
                'recorded first cash reversal submission adjudication give number several distinct')):
        return None
    fields = {'first payer cash date':'first_payer_cash_date','first reversal date':'first_reversal_date',
              'first submission date':'first_submitted_date','first adjudication date':'first_adjudication_date'}
    asked = [(match.start(),key) for phrase,key in fields.items()
             if (match:=re.search(r'\b'+phrase+r'\b',text))]
    if not asked:
        return None
    select = ['count('+key+') AS with_'+key for _,key in sorted(asked)]
    if re.search(r'\b(?:count claims for|total claims|number of claims for)\b',text):
        select.insert(0,'count(*) AS claims')
    sql = ('SELECT '+','.join(select)+' FROM claim WHERE payer=:payer AND service_date BETWEEN :start AND :end')
    return Workflow('payer_claim_lifecycle_date_coverage',sql,{'payer':payers[0],'start':window[0],'end':window[1]})


def governed_stay_summary(text):
    window = period(text)
    if not window or not re.search(r'\bknown inpatient (?:stays?|discharges?)\b',text):
        return None
    by_organization = re.search(r'\bby discharge organization\b',text)
    params = {'start':window[0],'end':window[1]}
    eligible = "FROM stay WHERE type='inpatient' AND discharge_known=1 AND discharge_date BETWEEN :start AND :end"
    if (by_organization and re.search(r'\bexclude (?:rows|records) with no discharge organization\b',text)
            and primary_findings.covers(text,'report count counts inpatient known discharges discharge organization '
                'recorded stay date exclude rows records no using')):
        sql = ('SELECT organization_id,count(*) AS discharges '+eligible+
               " AND coalesce(organization_id,'')<>'' GROUP BY organization_id ORDER BY organization_id")
        return Workflow('stay_discharges_by_recorded_organization',sql,params,('organization_id',))
    length = re.search(r'\bcalendar length of stay from '+DAYS+r' through '+DAYS+r' days?\b',text)
    if (length and re.search(r'\bhow many\b.+\bhow many known inpatient discharges\b',text)
            and primary_findings.covers(text,'known inpatient stays stay discharged discharges calendar length day days '
                'window date among '+ ' '.join(NUMBER_WORDS))):
        params.update(low=int(NUMBER_WORDS.get(length[1],length[1])),high=int(NUMBER_WORDS.get(length[2],length[2])))
        if params['low']>params['high']:
            return None
        sql = ('SELECT count(CASE WHEN los_days BETWEEN :low AND :high THEN 1 END) AS stays_in_band,'
               'count(*) AS known_discharges '+eligible)
        return Workflow('stay_calendar_length_band',sql,params)
    horizons = re.findall(r'\bwithin '+DAYS+r' days\b',text)
    if (len(horizons)==2 and len(set(horizons))==2 and 'recorded days to readmission' in text
            and primary_findings.covers(text,'known inpatient stays stay discharged discharges readmission readmissions '
                'window date dates dated within days among recorded hospital use '+ ' '.join(NUMBER_WORDS))):
        params.update((key,int(NUMBER_WORDS.get(value,value))) for key,value in zip(('first','second'),horizons))
        sql = ('SELECT count(CASE WHEN days_to_readmission BETWEEN 1 AND :first THEN 1 END) AS within_first_window,'
               'count(CASE WHEN days_to_readmission BETWEEN 1 AND :second THEN 1 END) AS within_second_window '+eligible)
        return Workflow('inpatient_recorded_readmission_windows',sql,params)
    return None


def observed_result_versions(text):
    window = period(text)
    if (not window or not re.search(r'\b(?:current|superseded)\b',text)
            or not all(word in text for word in ('current','superseded')) or text.count('how many')!=2
            or re.search(r'\b(?:last|latest|earliest|first|no|without)\b',text)):
        return None
    names = {'potassium':'potassium','creatinine':'creatinine','hemoglobin':'hemoglobin','egfr':'egfr'}
    matched = [name for word,name in names.items() if re.search(r'\b'+word+r'\b',text)]
    if len(matched)!=1 or not primary_findings.covers(text,
            'current superseded result results potassium creatinine hemoglobin egfr measurement measurements count date dated rows flag recorded use'):
        return None
    sql = """SELECT count(CASE WHEN result_current=1 THEN 1 END) AS current_results,
                      count(CASE WHEN result_current=0 THEN 1 END) AS superseded_results
             FROM measurement WHERE concept=:concept AND event_date BETWEEN :start AND :end"""
    return Workflow('measurement_result_version_counts',sql,
                    {'start':window[0],'end':window[1],'concept':matched[0]})


def recorded_event_comparisons(text):
    window = period(text)
    if not window or re.search(r'\b(?:exclude|excluding|unconfirmed|estimated|per provider|no later than)\b',text):
        return None
    params = {'start':window[0],'end':window[1]}
    if (all(term in text for term in ('ed visits','observation stays','event day','separately'))
            and primary_findings.covers(text,'count observed recorded ed visits observation stays event day using')):
        sql = """SELECT kind,count(*) AS events FROM utilization_event
                 WHERE kind IN ('ed_visit','observation') AND event_date BETWEEN :start AND :end
                 GROUP BY kind ORDER BY kind"""
        return Workflow('ed_and_observation_events',sql,params,('kind',))
    if ('distinct patients' in text and 'each type' in text and 'utilization event' in text
            and all(term in text for term in ('emergency department','observation','inpatient'))
            and primary_findings.covers(text,'count distinct type types recorded utilization event events split '
                                        'emergency department observation inpatient')):
        sql = """WITH kinds(kind) AS (VALUES ('ed_visit'),('inpatient'),('observation'))
                 SELECT k.kind,count(DISTINCT e.patient_id) AS patients FROM kinds k
                 LEFT JOIN utilization_event e ON e.kind=k.kind AND e.event_date BETWEEN :start AND :end
                 GROUP BY k.kind ORDER BY k.kind"""
        return Workflow('utilization_patients_by_event_kind',sql,params,('kind',))
    if (all(term in text for term in ('original','replacement link','stream','event date'))
            and primary_findings.covers(text,'count original record records replacement link links stream streams recorded event date use')):
        sql = """SELECT stream,count(DISTINCT record_id) AS linked FROM record_correction
                 WHERE event_date BETWEEN :start AND :end GROUP BY stream ORDER BY stream"""
        return Workflow('source_record_replacement_links',sql,params,('stream',))
    horizon = re.search(r'\b'+DAYS+r' (?:through|to) '+DAYS+r' days? later\b',text)
    if (horizon and 'another ed visit' in text and 'index visit' in text and 'once' in text
            and primary_findings.covers(text.replace(horizon[0],''),'count recorded ed visits visit another same index once')):
        first,last = (int(NUMBER_WORDS.get(v,v)) for v in horizon.groups())
        if 1 <= first <= last <= 90:
            sql = """SELECT count(*) AS index_visits_with_return FROM utilization_event i
                     WHERE i.kind='ed_visit' AND i.event_date BETWEEN :start AND :end
                       AND EXISTS (SELECT 1 FROM utilization_event r WHERE r.kind='ed_visit' AND r.patient_id=i.patient_id
                                   AND r.event_date BETWEEN date(i.event_date,:first) AND date(i.event_date,:last))"""
            return Workflow('ed_returns_after_index_event',sql,{**params,'first':f'+{first} days','last':f'+{last} days'})
    if ('kept' in text and re.search(r'\bfinal no.show\b',text)
            and primary_findings.covers(text,'count unique distinct kept scheduled scheduling date dates use visit visits final no show status appointment ids appointments within group once most')):
        people = re.search(r'\b(?:distinct|unique) (?:patients|people)\b',text)
        if people or ('appointment ids' in text and 'scheduled date' in text):
            key = 'patient_id' if people else 'appointment_id'
            labels = ('kept_patients','no_show_patients') if people else ('kept_appointments','no_show_appointments')
            sql = f"""SELECT count(DISTINCT {key}) FILTER(WHERE kept=1) AS {labels[0]},
                      count(DISTINCT {key}) FILTER(WHERE lower(final_status) IN ('no_show','no-show','no show')) AS {labels[1]}
                      FROM appointment WHERE substr(scheduled_date,1,10) BETWEEN :start AND :end"""
            return Workflow('kept_and_final_no_show',sql,params)
    initiation = re.search(r'\b(statin|biguanide|sglt2 inhibitor|loop diuretic) fills\b',text)
    if (initiation and '180-day new user' in text and 'distinct patients' in text
            and primary_findings.covers(text.replace(initiation[1],''),
                                        'fill fills flagged day user distinct count represent')):
        sql = """SELECT count(DISTINCT fill_id) AS fills,count(DISTINCT patient_id) AS patients
                 FROM fill WHERE class_key=:class AND new_user_180=1 AND fill_date BETWEEN :start AND :end"""
        return Workflow('initial_dispenses_by_class',sql,{**params,'class':initiation[1].replace(' ','_')})
    return None


def governed_entity_counts(text):
    window = period(text)
    if not window:
        return None
    params = {'start':window[0],'end':window[1]}
    rank = re.search(r'\brank (?:the )?'+DAYS+r' organizations?\b',text)
    if (rank and 'primary care encounters' in text and 'exclude blank organization ids' in text
            and 'count descending then organization id' in text and 'encounter event date' in text
            and 'distinct encounter ids' in text
            and primary_findings.covers(text.replace(rank[0],''),'most recorded primary care encounters encounter event date '
                                        'use order count descending organization id ids exclude blank distinct normalized type concept')):
        limit = int(NUMBER_WORDS.get(rank[1],rank[1]))
        if 1 <= limit <= 25:
            sql = """SELECT organization_id,count(DISTINCT encounter_id) AS encounters FROM encounter
                     WHERE type_concept='primary_care_visit' AND event_date BETWEEN :start AND :end
                       AND nullif(trim(organization_id),'') IS NOT NULL AND encounter_id IS NOT NULL GROUP BY organization_id
                     ORDER BY encounters DESC,organization_id LIMIT :limit"""
            return Workflow('rank_primary_care_encounter_organizations',sql,{**params,'limit':limit},('organization_id',))
    disposition = re.search(r'\bdisposition of (home_health|home)\b',text)
    if (disposition and 'inpatient stays discharged' in text and 'encounter end day' in text and 'distinct encounter ids' in text
            and primary_findings.covers(text.replace(disposition[1],''),'inpatient stays discharged encounter records list discharge '
                                        'disposition use recorded end day count distinct ids')):
        sql = """SELECT count(DISTINCT encounter_id) AS encounters FROM encounter
                 WHERE lower(disposition)=:disposition AND (lower(type) LIKE '%inpatient%' OR lower(type) LIKE '%acute%admi%')
                   AND substr(end_date,1,10) BETWEEN :start AND :end"""
        return Workflow('encounter_discharge_disposition_count',sql,{**params,'disposition':disposition[1]})
    if (all(term in text for term in ('prescription records marked filled','prescribed but not filled','ordered date'))
            and primary_findings.covers(text,'report prescription records record marked filled prescribed not based ordered date count once group')):
        sql = """SELECT count(DISTINCT record_id) FILTER(WHERE filled=1) AS marked_filled,
                        count(DISTINCT record_id) FILTER(WHERE prescribed_not_filled=1) AS marked_prescribed_not_filled
                 FROM prescription WHERE ordered_date BETWEEN :start AND :end"""
        return Workflow('recorded_prescription_fill_status',sql,params)
    return None


def recorded_screen_or_measurement(text):
    window = period(text)
    if not window:
        return None
    params = {'start':window[0],'end':window[1]}
    if ('both' in text and 'positive food screen' in text and 'positive transportation screen' in text
            and primary_findings.covers(text,'count both positive food transportation screen encounter window')):
        sql = """SELECT count(*) AS patients FROM (
                 SELECT patient_id FROM social_need WHERE positive=1 AND need IN ('food','transport')
                   AND patient_id IS NOT NULL AND event_date BETWEEN :start AND :end
                 GROUP BY patient_id HAVING count(DISTINCT need)=2)"""
        return Workflow('paired_food_transport_screens',sql,params)
    screen = re.search(r'\b(food|transportation) screen\b',text)
    if (screen and re.search(r'\b(?:any|documented)\b',text) and 'positive' in text and text.count(screen[0])==2
            and primary_findings.covers(text,'count documented food transportation screen positive distinct unique')):
        sql = """SELECT count(DISTINCT patient_id) AS screened,
                        count(DISTINCT patient_id) FILTER(WHERE positive=1) AS positive
                 FROM social_need WHERE need=:need AND event_date BETWEEN :start AND :end"""
        return Workflow('documented_and_positive_screens',sql,{**params,'need':'food' if screen[1]=='food' else 'transport'})
    if (all(term in text for term in ('both','current systolic','current diastolic','blood pressure','window'))
            and primary_findings.covers(text,'count unique distinct both current systolic diastolic blood pressure result results require types window')):
        sql = """SELECT count(*) AS patients FROM (
                 SELECT patient_id FROM measurement WHERE concept IN ('systolic_bp','diastolic_bp')
                   AND result_current=1 AND patient_id IS NOT NULL AND event_date BETWEEN :start AND :end
                 GROUP BY patient_id HAVING count(DISTINCT concept)=2)"""
        return Workflow('paired_current_blood_pressure',sql,params)
    delay = re.search(r'\bmore than '+DAYS+r' days? after the event day\b',text)
    analyte = re.search(r'\b(creatinine|potassium|hemoglobin|egfr) result rows\b',text)
    if (delay and analyte and 'current and superseded' in text
            and primary_findings.covers(text.replace(delay[0],'').replace(analyte[1],''),
                                        'became available result rows count current superseded using flag include zero row empty category '
                                        'calendar days compare dates note zero groups categories')):
        sql = """WITH flags(result_current) AS (VALUES (0),(1))
                 SELECT f.result_current,count(m.result_current) AS late_results FROM flags f
                 LEFT JOIN measurement m ON m.result_current=f.result_current AND m.concept=:concept
                   AND m.event_date BETWEEN :start AND :end AND julianday(date(m.available_date))-julianday(date(m.event_date))>:days
                 GROUP BY f.result_current ORDER BY f.result_current"""
        return Workflow('measurement_latency_by_current_status',sql,
                        {**params,'concept':analyte[1],'days':int(NUMBER_WORDS.get(delay[1],delay[1]))},('result_current',))
    return None


def compile_question(question):
    text = question.casefold()
    from .linked_lifecycles import compile_lifecycle
    from .care_review_workflows import compile_review
    from .received_population import compile_population
    from .received_transactions import compile_received
    from .structured_source import current_cohort_measurement_plan, received_claim_diagnosis_plan, scope
    rollup = (compile_lifecycle(text) or compile_review(text) or explicit_dual_counts(text) or net_claim_totals(text) or governed_rollups(text)
              or measurement_threshold_rollup(text) or claim_lifecycle_version_rollup(text)
              or exact_cohort_rollup(text) or claims_lifecycle_dates(text) or governed_stay_summary(text)
              or observed_result_versions(text) or recorded_event_comparisons(text) or governed_entity_counts(text)
              or recorded_screen_or_measurement(text) or compile_received(text) or compile_population(text))
    if rollup is not None:
        return rollup
    relations,codes=scope(question)
    if relations==('measurement',) and codes:
        measured=current_cohort_measurement_plan(question,codes,threshold_only=True)
        if measured is not None:
            return measured
    if relations==('payer_claim',):
        received=received_claim_diagnosis_plan(question)
        if received is not None:
            return received
    quality = observed_quality(text)
    if quality is not None:
        return quality
    if 'member-month' in text or 'member month' in text:
        membership = observed_member_months(text) or member_month_overlap(text)
        if membership is not None:
            return membership
    if 'service date' in text:
        claims = chart_claims(text)
        if claims is not None:
            return claims
    if PRACTICE.search(text):
        return appointment(text)
    if PAYER.search(text):
        return payer(text)
    if 'visit group' in text:
        return visits(text)
    return paired_results(text) or chronic_diagnosis_transfer(text) or medication_year_overlap(text)
