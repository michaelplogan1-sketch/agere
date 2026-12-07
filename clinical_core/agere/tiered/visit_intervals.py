"""Build the observed clinical interval between a scheduled visit and the previous kept visit."""
import re

from . import bound_evidence


def collect(question, scope, db):
    if 'previous_kept_visits' not in scope.relations:
        return []
    q=question.casefold()
    if not (re.search(r'\bfirst\b',q) and re.search(r'\b(?:non[- ]cancelled|not (?:end up |finally )?cancelled)\b',q)
            and re.search(r'\bbetween\b',q) and re.search(r'\b(?:previous|earlier|prior) kept\b',q)):
        return []
    if re.search(r'\b(?:only patients|only (?:ED|inpatient)|except|at least|inclusive|same.day|abnormal|under \d+|over \d+)\b',q,re.I):
        return []
    include_orders=bool(re.search(r'\b(?:any|all) prescriptions?\b',q))
    include_acute=bool(re.search(r'\b(?:emergency department|observation (?:stays?|visits?)|hospital stays?)\b',q))
    if not (include_orders or include_acute):
        return []
    root=scope.relations['scheduled_appointments']
    history=scope.relations['previous_kept_visits']
    prefix=f"""WITH scheduled_appointments AS ({root}), history AS ({history}), ranked AS
       (SELECT *,row_number() OVER(PARTITION BY patient_id ORDER BY scheduled_date,appointment_id) AS seq
        FROM history WHERE lower(trim(final_status)) NOT IN ('cancelled','canceled')),
       idx AS (SELECT * FROM ranked WHERE seq=1) """
    # Same-day alternative index appointment IDs give the same window at the reported date grain.
    params=scope.params
    def observed(title,sql):
        packet=bound_evidence.packet(db,title,prefix+sql,params)
        return packet
    visits=observed('First non-cancelled appointment per person, including people without an earlier kept visit',
        'SELECT patient_id, appointment_id, scheduled_date, previous_kept_date FROM idx ORDER BY patient_id')
    raw=visits['rows']
    if len({r[0] for r in raw})!=len(raw):
        raise ValueError('Patient visit intervals have duplicate identities')
    early=[r for r in raw if r[3] is None]
    output=[visits]
    summary=(f"{len(raw)} patients had a first non-cancelled appointment in the requested schedule. "
             f"{len(early)} had no earlier kept visit with the same clinician or organization and therefore no baseline interval. "
             "The patient table gives the previous kept date and scheduled visit date for each person.")
    if include_acute:
        # One visit group can contain both an ED encounter and an inpatient stay.
        # A claim, EHR record and admission within one group do not create extra stays.
        rows=observed('Acute visits starting strictly between each person’s two appointments',
            """SELECT i.patient_id,g.visit_group_id,g.start_date,g.has_ed,g.has_observation,g.has_inpatient,
                      CASE WHEN g.has_inpatient=1 AND g.discharge_known=1 THEN g.end_date END AS known_inpatient_discharge,
                      CASE WHEN g.has_inpatient=1 THEN g.discharge_known END AS inpatient_discharge_known
               FROM idx i JOIN visit_group g ON g.patient_id=i.patient_id
               AND g.start_date>i.previous_kept_date AND g.start_date<i.scheduled_date
               WHERE g.has_ed=1 OR g.has_observation=1 OR g.has_inpatient=1
               ORDER BY i.patient_id,g.start_date,g.visit_group_id""")
        if len({(r[0],r[1]) for r in rows['rows']})!=len(rows['rows']):
            raise ValueError('Acute visit identities are not unique')
        output.append(rows)
        summary+=f" {len(rows['rows'])} distinct acute visit groups were recorded in those intervals. A group can include both an ED visit and an admission. Its recorded inpatient discharge is shown when known."
    if include_orders:
        orders=observed('Prescriptions ordered in each interval, grouped by person, drug and order date',
            """SELECT i.patient_id,p.ordered_date,p.drug_name,count(DISTINCT p.record_id) AS source_order_records,
                       group_concat(DISTINCT p.record_id) AS source_ids
               FROM idx i JOIN prescription p ON p.patient_id=i.patient_id
               AND p.ordered_date>i.previous_kept_date AND p.ordered_date<i.scheduled_date
               GROUP BY i.patient_id,p.ordered_date,p.drug_name ORDER BY i.patient_id,p.ordered_date,p.drug_name""")
        output.append(orders)
        summary+=f" {len(orders['rows'])} distinct person, medication and order-date combinations were recorded. Repeated rows on the same drug and date may be order or administration transactions. The table preserves their identifiers."
    summary+=" An empty interval means no matching event was observed in these sources."
    visits['computed_report']=summary
    return output
