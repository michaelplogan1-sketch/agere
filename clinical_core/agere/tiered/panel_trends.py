"""Compare the first and last daily means for an explicitly defined diagnosis cohort."""
import re
from . import bound_evidence, chart_packets

def listed_diagnoses(question, population, db):
    """Keep all listed codes in the named panel distinct from explicitly confirmed diagnoses."""
    panel=population.relations.get('panel_people')
    codes=re.findall(r'\bany ([a-z]\d[a-z0-9](?:\.[a-z0-9]+)?) code\b',question,re.I)
    cutoff=re.search(r'\b(?:(?:diagnosis|problem) list (?:by|through|on or before)|recorded on or before)\s+([^:?;]+?)(?=[?:;]|$)',question,re.I)
    days=bound_evidence.dates_in(cutoff[1])[0] if cutoff else set()
    if not panel or len(days)!=1 or len(codes)!=1:
        return []
    fields={r[1] for r in db.execute('pragma table_info(condition)')}
    if not {'patient_id','icd10','diagnosis_date','event_date','is_diagnosis'}<=fields:
        return []
    params=dict(population.params, code=codes[0].upper()+'%', cutoff=next(iter(days)))
    sql="""WITH panel AS ("""+panel+""")
         SELECT c.patient_id,group_concat(DISTINCT c.icd10) AS listed_codes,
                max(CASE WHEN c.is_diagnosis=1 THEN 1 ELSE 0 END) AS explicitly_flagged_diagnosis
         FROM condition c JOIN panel p ON p.patient_id=c.patient_id
         WHERE upper(c.icd10) LIKE :code AND coalesce(c.diagnosis_date,c.event_date)<=:cutoff
         GROUP BY c.patient_id ORDER BY c.patient_id"""
    result=bound_evidence.packet(db,'All panel patients with the requested listed code by the cutoff. A code '
        'can be listed without an explicit diagnosis flag. Apply subsequent findings within this roster.',sql,params)
    result['verified_source_section']=True
    return [result]


def collect(question, population, db):
    panel=population.relations.get('panel_people')
    if not panel or not re.search(r'\bfirst\b',question,re.I) or not re.search(r'\b(?:latest|last)\b',question,re.I):
        return []
    if not re.search(r'\baverag\w* same[- ]day',question,re.I) or not re.search(r'\bcurrent[- ]final\b',question,re.I):
        return []
    concepts=chart_packets.measurements(question)
    codes=re.findall(r'\bany ([a-z]\d[a-z0-9](?:\.[a-z0-9]+)?) code\b',question,re.I)
    years=set(re.findall(r'\b(?:collected|measured|tested) (?:in|during) ((?:19|20)\d{2})\b',question,re.I))
    cutoff=re.search(r'\b(?:diagnosis|problem) list (?:by|through|on or before)\s+([^,?;]+(?:,\s*\d{4})?)',question,re.I)
    days=bound_evidence.dates_in(cutoff[1])[0] if cutoff else set()
    thresholds=re.findall(r'\bat least (\d+(?:\.\d+)?) (lower|higher)\b',question,re.I)
    if (len(concepts)!=1 or len(codes)!=1 or len(years)!=1 or len(days)!=1 or len(thresholds)!=2
            or {word.lower() for _,word in thresholds}!={'lower','higher'} or len({n for n,_ in thresholds})!=1
            or float(thresholds[0][0])<=0):
        return []
    fields={r[1] for r in db.execute('pragma table_info(condition)')}
    if not {'patient_id','icd10','diagnosis_date','event_date','is_diagnosis'}<=fields:
        return []
    year=next(iter(years))
    params=dict(population.params,code=codes[0].upper()+'%',cutoff=next(iter(days)),concept=concepts[0],
                low=year+'-01-01',high=year+'-12-31',threshold=float(thresholds[0][0]))
    cte="""WITH panel AS ("""+panel+"""), eligible AS (SELECT c.patient_id,max(CASE WHEN c.is_diagnosis=1 THEN 1 ELSE 0 END) AS explicit_diagnosis FROM panel p
       JOIN condition c ON c.patient_id=p.patient_id WHERE upper(c.icd10) LIKE :code
       AND coalesce(c.diagnosis_date,c.event_date)<=:cutoff GROUP BY c.patient_id),
       daily AS (SELECT m.patient_id,m.event_date,m.unit_canonical AS unit,avg(m.value_canonical) AS mean_value
       FROM measurement m JOIN eligible e ON e.patient_id=m.patient_id WHERE m.concept=:concept
       AND m.event_date BETWEEN :low AND :high AND """+bound_evidence.FINAL+"""
       AND typeof(m.value_canonical) IN ('real','integer') GROUP BY m.patient_id,m.event_date,m.unit_canonical),
       scope AS (SELECT e.patient_id,e.explicit_diagnosis,count(DISTINCT d.event_date) AS dates,count(DISTINCT d.unit) AS units,
         count(CASE WHEN d.event_date IS NOT NULL AND d.unit IS NULL THEN 1 END) AS missing_units,
         min(d.event_date) AS first_date,max(d.event_date) AS latest_date FROM eligible e
         LEFT JOIN daily d ON e.patient_id=d.patient_id GROUP BY e.patient_id),
       endpoints AS (SELECT s.*, CASE WHEN s.units=1 AND s.missing_units=0 THEN
         (SELECT mean_value FROM daily WHERE patient_id=s.patient_id AND event_date=s.latest_date) -
         (SELECT mean_value FROM daily WHERE patient_id=s.patient_id AND event_date=s.first_date) END AS delta FROM scope s) """
    result=bound_evidence.packet(db,'Named PCP panel, all condition-list entries with the requested code prefix through '+params['cutoff']+
        ', and '+concepts[0]+' collected during '+year+'. Each person counts once. Same-date numeric, current-final values '
        'are averaged in their canonical unit. The two diagnosis columns distinguish any listed code from an explicitly confirmed source flag. First and last values require comparable units.',cte+"""
        SELECT count(*) AS condition_list_cohort, count(CASE WHEN explicit_diagnosis=1 THEN 1 END) AS explicitly_flagged_as_diagnosis,
        count(CASE WHEN dates=0 THEN 1 END) AS no_numeric_final_date,
        count(CASE WHEN dates=1 THEN 1 END) AS one_date,
        count(CASE WHEN dates>1 AND delta IS NULL THEN 1 END) AS incomparable_units,
        count(CASE WHEN dates>1 AND delta<=-:threshold THEN 1 END) AS at_least_threshold_lower,
        count(CASE WHEN dates>1 AND abs(delta)<:threshold THEN 1 END) AS within_threshold,
        count(CASE WHEN dates>1 AND delta>=:threshold THEN 1 END) AS at_least_threshold_higher,
        (SELECT group_concat(DISTINCT unit) FROM daily) AS units_found FROM endpoints""",params)
    total,documented,absent,single,mixed,lower,stable,higher,units=result['rows'][0]
    if lower+stable+higher+absent+single+mixed!=total:
        raise ValueError('Result intervals do not partition the eligible panel.')
    measure=concepts[0]
    delta=f"{params['threshold']:g}"
    result['computed_report']=(
        f"The named PCP panel has {total} patients with a listed {codes[0].upper()} code by {params['cutoff']}. "
        f"{documented} of these patients have a record explicitly flagged as a diagnosis. "
        f"Among all {total} with a listed code, comparing the first and last {year} current-final numeric {measure} "
        f"after averaging readings on each day, {lower} fell by at least {delta}, {stable} changed by less than {delta} "
        f"in either direction, and {higher} rose by at least {delta}. "
        f"{single} had just one qualifying date, {absent} had none and {mixed} had incomparable units. "
        + (f"The recorded canonical units were {units}." if units else "There were no qualifying recorded units."))
    return [result]
