"""Source-grain-aware population workflows for explicit, bounded requests."""
import re

from . import primary_findings
from .structured_workflows import Workflow, period


def covers(text, words):
    return primary_findings.covers(text,words)


def laboratory(text, times):
    concepts={'potassium':'potassium','hba1c':'hba1c','ldl':'ldl','egfr':'egfr'}
    chosen=[code for word,code in concepts.items() if re.search(r'\b'+word+r'\b',text)]
    if len(chosen)!=1:
        return None
    concept,=chosen
    params={**times,'concept':concept}
    where=" FROM measurement WHERE concept=:concept AND event_date BETWEEN :start AND :end"
    if all(term in text for term in ('current','superseded','result_current flag','row counts')) and covers(text,
            'measurements dated measurement rows current superseded use result flag event date report row counts including both zero hba c egfr ldl potassium'):
        return Workflow('received_measurement_version_counts',
            'SELECT count(CASE WHEN result_current=1 THEN 1 END) AS current_rows,'
            'count(CASE WHEN result_current=0 THEN 1 END) AS superseded_rows'+where,params)
    if 'loinc_source' in text and 'current' in text and 'unknown group for null or blank' in text and covers(text,
            'current hba c ldl egfr potassium records record dated count recorded loinc source including unknown group null blank use measurement event date'):
        sql="""WITH counts AS (
                  SELECT coalesce(nullif(trim(loinc_source),''),'unknown') AS loinc_source,count(*) AS records"""
        sql+=where+""" AND result_current=1 GROUP BY 1)
               SELECT loinc_source,records FROM counts
               UNION ALL SELECT 'unknown',0 WHERE NOT EXISTS (SELECT 1 FROM counts WHERE loinc_source='unknown')
               ORDER BY 1"""
        return Workflow('current_measurement_mapping_source',
            sql,params,('loinc_source',))
    if 'missing a recorded interface message id' in text and 'correction-link issue' in text and 'empty strings as absent' in text and covers(text,
            'potassium egfr hba1c ldl measurement rows event dates count missing recorded interface message id correction link issue treat empty strings absent both counts'):
        sql="""SELECT count(CASE WHEN nullif(trim(interface_message_id),'') IS NULL THEN 1 END) AS missing_message_id,
                      count(nullif(trim(correction_link_issue),'')) AS recorded_correction_link_issue"""
        return Workflow('measurement_interface_and_correction_counts',sql+where,params)
    threshold=re.search(r'\bat or above (\d+(?:\.\d+)?)\b',text)
    if threshold and all(term in text for term in ('current','usable canonical numeric value','no excluded reason','count result rows')) and covers(text,
            'current hba1c ldl egfr potassium result rows report usable canonical numeric value above use lab event day count results not usable row excluded reason no'):
        value=float(threshold[1]) if '.' in threshold[1] else int(threshold[1])
        sql="""SELECT count(value_canonical) AS usable_results,
                      count(CASE WHEN value_canonical>=:threshold THEN 1 END) AS at_least_threshold"""
        return Workflow('usable_current_measurement_row_threshold',sql+where+' AND result_current=1 AND excluded_reason IS NULL',
                        {**params,'threshold':value})
    bands=re.search(r'\bbelow (\d+) and (?:those )?from (\d+) through (\d+\.\d+)\b',text)
    if bands and int(bands[1])==int(bands[2]) and float(bands[3])>int(bands[2]) and covers(text,
            'egfr ldl hba1c potassium results event dates count usable current numeric below independently use canonical result no excluded reason show both bands'):
        sql="""SELECT count(DISTINCT CASE WHEN value_canonical<:floor THEN patient_id END) AS below_boundary,
                      count(DISTINCT CASE WHEN value_canonical BETWEEN :floor AND :ceiling THEN patient_id END) AS in_band"""
        return Workflow('usable_current_measurement_patient_bands',sql+where+' AND result_current=1 AND excluded_reason IS NULL',
                        {**params,'floor':int(bands[1]),'ceiling':float(bands[3])})
    return None


def community(text,times):
    if all(term in text for term in ('positive housing screen','positive safety screen','unique people','screen event date')) and covers(text,
            'screen event date positive housing safety period same count unique also within had'):
        sql="""WITH housing(patient_id) AS (SELECT DISTINCT patient_id FROM social_need WHERE need='housing'
                 AND positive=1 AND event_date BETWEEN :start AND :end)
               SELECT count(*) AS housing_positive, count(CASE WHEN EXISTS (
                 SELECT 1 FROM social_need s WHERE s.patient_id=h.patient_id AND s.need='safety' AND s.positive=1
                  AND s.event_date BETWEEN :start AND :end) THEN 1 END) AS also_safety_positive FROM housing h"""
        return Workflow('housing_positive_with_safety_screen',sql,times)
    need=re.search(r'\bpositive (transportation|food|housing|safety|utilities) screen\b',text)
    if need and 'recorded instrument' in text and 'missing instrument' in text and 'event date' in text and covers(text,
            'count distinct positive transportation food housing safety utilities screen recorded instrument use event date keep group missing'):
        sql="""WITH counts AS (
                 SELECT coalesce(nullif(trim(instrument),''),'unknown') AS instrument,count(DISTINCT patient_id) AS patients
                 FROM social_need WHERE need=:need AND positive=1 AND event_date BETWEEN :start AND :end GROUP BY 1)
               SELECT instrument,patients FROM counts
               UNION ALL SELECT 'unknown',0 WHERE NOT EXISTS (SELECT 1 FROM counts WHERE instrument='unknown')
               ORDER BY 1"""
        return Workflow('positive_screen_by_recorded_instrument',sql,{**times,'need':'transport' if need[1]=='transportation' else need[1]},('instrument',))
    return None


def visits(text,times):
    if 'visit groups' in text and re.search(r'\bstart(?:ing| dates?)\b',text) and 'ed visit' in text:
        where=" FROM visit_group WHERE has_ed=1 AND start_date BETWEEN :start AND :end"
        if all(term in text for term in ('ed group count','inpatient admission','observation','independently')) and covers(text,
                'visit groups starting include ed group count plus inpatient admission observation latter two independently'):
            return Workflow('ed_group_total_inpatient_and_observation',
                'SELECT count(*) AS ed_groups,count(CASE WHEN has_inpatient=1 THEN 1 END) AS with_inpatient,'
                'count(CASE WHEN has_observation=1 THEN 1 END) AS with_observation'+where,times)
        if all(term in text for term in ('no recorded disposition','blank values as missing')) and covers(text,
                'visit groups group ed start dates count no recorded disposition treat blank values missing'):
            return Workflow('ed_group_disposition_completeness',
                "SELECT count(CASE WHEN nullif(trim(disposition),'') IS NULL THEN 1 END) AS missing_disposition,"
                "count(nullif(trim(disposition),'')) AS documented_disposition"+where,times)
    if all(term in text for term in ('ed utilization event','claim and ehr','sole source was ehr','event date','distinct patients')) and covers(text,
            'distinct ed utilization event events both claim ehr listed contributing sources source whose sole use event date count once within group'):
        sql="""SELECT count(DISTINCT CASE WHEN ','||sources||',' LIKE '%,claim,%' AND ','||sources||',' LIKE '%,ehr,%'
                      THEN patient_id END) AS both_sources,count(DISTINCT CASE WHEN sources='ehr' THEN patient_id END) AS ehr_only
               FROM utilization_event WHERE kind='ed_visit' AND event_date BETWEEN :start AND :end"""
        return Workflow('ed_people_by_claim_and_ehr_provenance',sql,times)
    if all(term in text for term in ('recorded primary care encounters','receive-row count','distinct encounter id count','normalized encounter type concept','event date')) and covers(text,
            'recorded primary care encounters report receive received row count distinct encounter id use normalized type concept event date both counts'):
        return Workflow('primary_care_received_rows_and_distinct_encounters',
            """SELECT count(*) AS received_rows,count(DISTINCT encounter_id) AS distinct_encounters
               FROM encounter WHERE type_concept='primary_care_visit' AND event_date BETWEEN :start AND :end""",times)
    return None


def clinical(text,times):
    if all(term in text for term in ('medication list entries','last-listed date','active entry flagged stale','independently')) and covers(text,
            'medication list entries last listed report distinct active entry flagged stale count two groups independently use using date'):
        sql="""SELECT count(DISTINCT CASE WHEN list_status='active' THEN patient_id END) AS active_patients,
                      count(DISTINCT CASE WHEN list_status='active' AND stale=1 THEN patient_id END) AS stale_active_patients
               FROM medication_list_entry WHERE last_listed BETWEEN :start AND :end"""
        return Workflow('active_and_stale_medication_list_members',sql,times)
    if all(term in text for term in ('completed initial medicare annual wellness visit','final fit result','both recorded events','event dates')) and covers(text,
            'unique both completed initial medicare annual wellness visit final fit result require recorded events inside window use event dates'):
        sql="""SELECT count(DISTINCT w.patient_id) AS patients FROM wellness_visit w
               WHERE w.awv_kind='initial' AND w.status='completed' AND w.event_date BETWEEN :start AND :end
                  AND EXISTS(SELECT 1 FROM cancer_screening c WHERE c.patient_id=w.patient_id AND c.test='FIT'
                          AND c.result_status='final' AND c.event_date BETWEEN :start AND :end)"""
        return Workflow('initial_wellness_and_final_fit_same_window',sql,times)
    gap=re.search(r'\b(\d+) days\b',text)
    if gap and all(term in text for term in ('metformin fills','documented gap after prior supply','longer than','fill date')) and covers(text,
            'metformin fills dated distinct documented gap supply ended longer days count fill ids use date'):
        sql="""SELECT count(DISTINCT CASE WHEN gap_after_prev_supply IS NOT NULL THEN fill_id END) AS fills_with_gap_data,
                      count(DISTINCT CASE WHEN gap_after_prev_supply>:days THEN fill_id END) AS fills_over_threshold
               FROM fill WHERE class_key='metformin' AND fill_date BETWEEN :start AND :end"""
        return Workflow('metformin_dispensing_supply_gap',sql,{**times,'days':int(gap[1])})
    return None


def appointments(text,times):
    where=' FROM appointment WHERE scheduled_date BETWEEN :start AND :end'
    purpose=re.search(r'\bpurpose is exactly ([a-z][a-z_]+)\b',text)
    if purpose and 'ever marked as no-shows' in text and 'kept appointments' in text and covers(
           text.replace(purpose[1],''),'scheduled appointments appointment recorded purpose exactly whose count kept ones marked no shows ids use using date'):
        return Workflow('appointment_attendance_by_explicit_purpose',
            'SELECT count(DISTINCT appointment_id) AS appointments,count(DISTINCT CASE WHEN kept=1 THEN appointment_id END) AS kept,'
            'count(DISTINCT CASE WHEN ever_no_show=1 THEN appointment_id END) AS ever_no_show'+where+' AND purpose=:purpose',
            {**times,'purpose':purpose[1]})
    if 'ever rescheduled' in text and 'eventually kept' in text and covers(text,
            'using appointment scheduled dates count ids ever rescheduled separately eventually kept'):
        return Workflow('rescheduled_appointments_and_kept',
            'SELECT count(DISTINCT CASE WHEN ever_rescheduled=1 THEN appointment_id END) AS ever_rescheduled,'
            'count(DISTINCT CASE WHEN ever_rescheduled=1 AND kept=1 THEN appointment_id END) AS rescheduled_and_kept'+where,times)
    return None


def cohorts(text,times):
    code=re.search(r'\bexact ([a-z]\d\d\.\w{1,4})\b',text)
    if not code:
        return None
    stripped=text.replace(code[1],'')
    params={**(times or {}),'code':code[1].upper().replace('.','')}
    if 'diagnosis_any' in text and 'full snapshot' in text and covers(stripped,
            'exact count distinct supported condition records payer claim diagnosis evidence use over full snapshot two sources independently'):
        sql="""SELECT count(DISTINCT CASE WHEN source='condition' THEN patient_id END) AS condition_patients,
                      count(DISTINCT CASE WHEN source='payer_claim' THEN patient_id END) AS payer_claim_patients
               FROM diagnosis_any WHERE replace(upper(icd10),'.','')=:code"""
        return Workflow('diagnosis_evidence_chart_and_payer_claim',sql,{'code':params['code']})
    if not times or 'chart diagnosis cohort' not in text or not re.search(r'\bproblem[- ]list\b',text):
        return None
    cohort="""WITH cohort AS (SELECT DISTINCT patient_id FROM condition WHERE replace(upper(icd10),'.','')=:code
                              AND patient_id IS NOT NULL)"""
    if 'observation utilization event' in text and 'overall' in text and covers(stripped,
            'complete exact chart diagnosis cohort including problem list entries count unique overall recorded observation utilization event date'):
        outcome="""SELECT 1 FROM utilization_event u WHERE u.patient_id=c.patient_id AND u.kind='observation'
                       AND u.event_date BETWEEN :start AND :end"""
        return Workflow('chart_cohort_observation_utilization',
            cohort+f'SELECT count(*) AS cohort,count(CASE WHEN EXISTS({outcome}) THEN 1 END) AS observed FROM cohort c',params)
    minimum=re.search(r'\bat least (two|three|\d+) distinct fill dates\b',text)
    if minimum and 'sglt2 inhibitor fills' in text and 'full cohort size' in text and covers(stripped,
            'complete exact chart diagnosis cohort including problem list sglt inhibitor fills two three distinct fill dates within full size least too'):
        count={'two':2,'three':3}.get(minimum[1],minimum[1])
        sql="""SELECT count(*) AS cohort,count(CASE WHEN (SELECT count(DISTINCT f.fill_date) FROM fill f
               WHERE f.patient_id=c.patient_id AND f.class_key='sglt2_inhibitor' AND f.fill_date BETWEEN :start AND :end)>=:days
               THEN 1 END) AS with_required_fill_days FROM cohort c"""
        return Workflow('chart_cohort_sglt2_distinct_filling_dates',cohort+sql,{**params,'days':int(count)})
    if all(term in text for term in ('both an arni fill','loop diuretic fill','within the period','full cohort size')) and covers(stripped,
            'full exact chart diagnosis cohort including problem list entries both arni fill loop diuretic within period report size'):
        sql=""", both AS (SELECT patient_id FROM fill WHERE fill_date BETWEEN :start AND :end
                 AND class_key IN ('arni','loop_diuretic') GROUP BY patient_id HAVING count(DISTINCT class_key)=2)
               SELECT count(*) AS cohort,count(b.patient_id) AS with_both FROM cohort c LEFT JOIN both b USING(patient_id)"""
        return Workflow('chart_cohort_arni_and_loop_dispensed',cohort+sql,params)
    return None


def compile_population(text):
    window=period(text)
    times={'start':window[0],'end':window[1]} if window else None
    bound=cohorts(text,times)
    if bound or not times:
        return bound
    return (laboratory(text,times) or community(text,times) or visits(text,times)
            or clinical(text,times) or appointments(text,times))
