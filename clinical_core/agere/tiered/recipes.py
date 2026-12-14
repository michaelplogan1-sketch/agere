"""Tier 1: deterministic recipes over the semantic layer, their typed parameters, and validation.

A recipe is plain SQL with named parameters. Models never compute a number: they may only choose a
recipe, fill its parameters, or (Tier 4) write a new recipe that this module then executes and validates.
"""
import os
import re
from collections import Counter

from . import store

KINDS = {'ed_visit': ('ed visits', 'emergency department visits', 'emergency visits', 'er visits'),
         'inpatient': ('inpatient admissions', 'inpatient stays', 'hospital admissions', 'hospitalizations', 'inpatient discharges'),
         'observation': ('observation stays', 'observation visits')}
ADHERENCE_CLASSES = {c: (c.replace('_', ' '), c.replace('_', ' ') + 's') for c in ('metformin', 'sulfonylurea', 'dpp4_inhibitor', 'sglt2_inhibitor', 'glp1_agonist',
                     'thiazolidinedione', 'insulin', 'ace_inhibitor', 'arb', 'arni', 'calcium_channel_blocker', 'thiazide_diuretic', 'beta_blocker', 'mra',
                     'statin', 'ssri', 'snri', 'bupropion', 'mirtazapine', 'tricyclic_antidepressant')}   # therapy_courses.AREAS
PATIENT_GROUPS = {'sex_reported': ('sex', 'gender'), 'coverage_type': ('coverage type', 'insurance type', 'coverage')}
YEAR = r'(?P<year>20\d{2})'
MONTH = r'(?P<month>20\d{2}-\d{2})'


# Share the governed visit denominator with the boarding coverage analysis.
_ED_ADMISSIONS = """WITH admitted AS (
  SELECT visit_group_id, COALESCE(organization_id,'Unknown facility') AS facility_id,
         substr(COALESCE(ed_arrival,start_date),1,7) AS month,
         admit_decision, ed_departure, time_precision, boarding_minutes
  FROM hospital_visit
  WHERE has_ed=1 AND has_inpatient=1 AND substr(COALESCE(ed_arrival,start_date),1,4)=:year
)"""
_ED_BOARDING_COVERAGE = _ED_ADMISSIONS + """,
  clocks AS (
    SELECT a.*, (a.ed_departure IS NOT g.ed_departure) AS substituted,
           CASE WHEN a.admit_decision IS NULL OR a.ed_departure IS NULL THEN 'missing'
                WHEN COALESCE(a.time_precision,'') <> 'minute' THEN 'low_precision'
                WHEN a.boarding_minutes IS NULL THEN 'invalid'
                ELSE 'usable' END AS clock_state
    FROM admitted a JOIN visit_group g USING (visit_group_id)
  ), valid AS (
    SELECT facility_id, month, boarding_minutes, 'all' AS sample FROM clocks WHERE clock_state='usable'
    UNION ALL
    SELECT facility_id, month, boarding_minutes, 'recorded' FROM clocks WHERE clock_state='usable' AND NOT substituted
  ), ranks AS (
    SELECT *, ROW_NUMBER() OVER (PARTITION BY facility_id,month,sample ORDER BY boarding_minutes) AS rn,
              COUNT(*) OVER (PARTITION BY facility_id,month,sample) AS n
    FROM valid
  ), medians AS (
    SELECT facility_id,month,sample, ROUND(AVG(boarding_minutes),1) AS median_minutes
    FROM ranks WHERE rn IN ((n+1)/2,(n+2)/2) GROUP BY facility_id,month,sample
  )
  SELECT a.facility_id,a.month,COUNT(*) AS admitted_ed_visits,
         SUM(a.clock_state='usable') AS usable_boarding_times,
         SUM(a.clock_state='missing') AS missing_required_clocks,
         SUM(a.clock_state='low_precision') AS low_precision_clocks,
         SUM(a.clock_state='invalid') AS invalid_boarding_intervals,
         SUM(a.substituted) AS substituted_departures,
         m.median_minutes AS median_boarding_minutes,
         orig.median_minutes AS median_recorded_departure_only_minutes
  FROM clocks a LEFT JOIN medians m ON m.facility_id=a.facility_id AND m.month=a.month AND m.sample='all'
  LEFT JOIN medians orig ON orig.facility_id=a.facility_id AND orig.month=a.month AND orig.sample='recorded'
  GROUP BY a.facility_id,a.month ORDER BY a.facility_id,a.month"""


def _alt(mapping):
    return '(?P<%s>' + '|'.join(sorted((re.escape(s) for names in mapping.values() for s in names), key=len, reverse=True)) + ')'


def _key(mapping, text):
    text = ' '.join(str(text).lower().split())
    return next((k for k, names in mapping.items() if text == k or text in names), None)


# Inpatient stays with one row per hospital episode, in two steps.
# 1. One source writes a stay as two rows: the admission with no discharge date, and a same-day row on the day of discharge.
#    The same-day row is dropped and its date becomes the open row's discharge date (in every case with a discharge summary
#    that day, the summary says care began on the open row's admission date).
# 2. Rows of one patient that overlap, repeat, or begin on the day an earlier row ends (a second source's copy, or a transfer)
#    are one episode: first admission date to last discharge date. A readmission is counted between episodes, never inside one.
_STAYS = ("raw AS (SELECT s.patient_id, s.admit_date, COALESCE(s.discharge_date, (SELECT MIN(t.admit_date) FROM stay t WHERE t.patient_id = s.patient_id AND t.type = 'inpatient' "
          "AND t.discharge_date = t.admit_date AND t.admit_date > s.admit_date AND julianday(t.admit_date) - julianday(s.admit_date) <= 30)) AS discharge_date, s.organization_id "
          "FROM stay s WHERE s.type = 'inpatient' AND NOT (s.discharge_date = s.admit_date AND EXISTS (SELECT 1 FROM stay o WHERE o.patient_id = s.patient_id AND o.type = 'inpatient' "
          "AND o.discharge_date IS NULL AND o.admit_date < s.admit_date AND julianday(s.admit_date) - julianday(o.admit_date) <= 30))), "
          "fl AS (SELECT patient_id, admit_date, discharge_date, organization_id, CASE WHEN admit_date <= MAX(discharge_date) OVER (PARTITION BY patient_id "
          "ORDER BY admit_date, (discharge_date IS NULL), discharge_date ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) THEN 0 ELSE 1 END AS starts FROM raw), "
          "gr AS (SELECT patient_id, admit_date, discharge_date, organization_id, SUM(starts) OVER (PARTITION BY patient_id "
          "ORDER BY admit_date, (discharge_date IS NULL), discharge_date ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS episode FROM fl), "
          "st AS (SELECT patient_id, MIN(admit_date) AS admit_date, MAX(discharge_date) AS discharge_date, 'inpatient' AS type, MIN(organization_id) AS organization_id "
          "FROM gr GROUP BY patient_id, episode), ")
# The readmission is the inpatient stay admitted on the given date (the row with a discharge date when a source repeats the
# stay); the stay before it is the latest one discharged in the 30 days before that date. Either may be missing.
_READMIT_CTE = ("WITH " + _STAYS + "re AS (SELECT admit_date, discharge_date, organization_id FROM st WHERE patient_id = :patient_id AND type = 'inpatient' AND admit_date = :readmit_date "
                "ORDER BY (discharge_date IS NULL), discharge_date DESC LIMIT 1), "
                "idx AS (SELECT admit_date, discharge_date, organization_id FROM st WHERE patient_id = :patient_id AND type = 'inpatient' AND discharge_date IS NOT NULL "
                "AND admit_date < :readmit_date AND discharge_date < :readmit_date AND julianday(:readmit_date) - julianday(discharge_date) <= 30 "
                "ORDER BY discharge_date DESC, admit_date LIMIT 1), "
                "w AS (SELECT (SELECT admit_date FROM re) AS readmit_admit, (SELECT discharge_date FROM re) AS readmit_discharge, (SELECT organization_id FROM re) AS readmit_org, "
                "(SELECT admit_date FROM idx) AS index_admit, (SELECT discharge_date FROM idx) AS index_discharge, (SELECT organization_id FROM idx) AS index_org) ")
DATE = r'(?P<readmit_date>20\d{2}-\d{2}-\d{2})'
# Each inpatient stay once (one row per patient and admission date, with its latest discharge date), discharged in the year, and
# whether an inpatient admission followed 1 to 30 days after that discharge.
def _COHORT_OUTCOMES(flag, label, words):
    """Hospitalizations of one principal-diagnosis cohort discharged in a year: visits, patients, deaths in hospital, mortality,
    mean length of stay, and 30-day readmissions by the merged-stay rule (the stay_episode the visit falls in)."""
    return {
        'title': f'Hospitalizations for {label} discharged in one year: inpatient visits, patients, deaths in hospital and the mortality rate, mean length of stay in days of the merged stay, and how many were followed by a readmission within 30 days (each stay counted once) and the rate',
        'params': {'year': {'type': 'year'}},
        'sql': f"WITH v AS (SELECT * FROM hospital_visit WHERE has_inpatient = 1 AND {flag} = 1 AND substr(end_date, 1, 4) = :year), "
               "r AS (SELECT v.visit_group_id, MAX(e.readmitted_within_30_days) AS readmitted, MAX(julianday(e.discharge_date) - julianday(e.admit_date)) AS stay_days FROM v LEFT JOIN stay_episode e ON e.patient_id = v.patient_id "
               "AND e.admit_date <= v.start_date AND COALESCE(e.discharge_date, '9999') >= v.start_date GROUP BY v.visit_group_id) "
               "SELECT COUNT(*) AS hospitalizations, COUNT(DISTINCT v.patient_id) AS patients, SUM(v.died_in_hospital) AS died_in_hospital, "
               "ROUND(1.0 * SUM(v.died_in_hospital) / COUNT(*), 4) AS mortality_rate, ROUND(AVG(r.stay_days), 2) AS mean_length_of_stay_days, "
               "SUM(COALESCE(r.readmitted, 0)) AS readmitted_within_30_days, ROUND(1.0 * SUM(COALESCE(r.readmitted, 0)) / COUNT(*), 4) AS readmission_rate, :year AS year "
               "FROM v JOIN r USING (visit_group_id)",
        'grain': ['year'],
        'patterns': [rf'how many (?:patients were |people were )?(?:hospitali[sz]ed|admitted) (?:for|with) (?:{words}) (?:in|during) ' + YEAR,
                     rf'what (?:were|was) (?:the )?(?:outcomes?|mortality|readmission rate) (?:for|of) (?:{words}) (?:hospitali[sz]ations|admissions|patients) (?:in|for) ' + YEAR]}


# Adult inpatient encounters ending in a year, from the ED arrival (or admission) to discharge: the hospital harm eCQMs' episodes.
_RC_CLAIMS = ("FROM claim WHERE claim_source = 'medical_claims' AND first_adjudication_date IS NOT NULL AND substr(first_adjudication_date, 1, 4) = :year")
_HARM_ENC = ("WITH enc AS (SELECT v.visit_group_id AS eid, v.patient_id, p.sex_reported AS sex, COALESCE(v.ed_arrival, v.inpatient_admit) AS t0, v.discharge_time AS t1 FROM visit_group v JOIN patient p USING (patient_id) WHERE v.has_inpatient = 1 AND v.discharge_time IS NOT NULL AND substr(v.discharge_time, 1, 4) = :year AND (julianday(v.inpatient_admit) - julianday(p.birth_date)) / 365.25 >= 18)")


# The ACO (MSSP) population's member months in a year, and its payer's spend on claims that count in metrics.
_ACO_MM = "WITH mm AS (SELECT patient_id, month, attribution_practice_id FROM member_month WHERE payer_id IN (SELECT payer_id FROM aco_contract) AND substr(month, 1, 4) = :year)"
_ACO_PAID = "paid AS (SELECT SUM(paid_cents) AS cents FROM payer_claim WHERE payer_id IN (SELECT payer_id FROM aco_contract) AND counts_in_metrics = 1 AND substr(service_from, 1, 4) = :year) "
_STAY_ONCE = ("WITH " + _STAYS + "s AS (SELECT patient_id, admit_date, MAX(discharge_date) AS discharge_date FROM st WHERE type = 'inpatient' AND discharge_date IS NOT NULL GROUP BY patient_id, admit_date), "
              "d AS (SELECT s.patient_id, s.admit_date, s.discharge_date, EXISTS (SELECT 1 FROM st b WHERE b.patient_id = s.patient_id AND b.type = 'inpatient' AND b.admit_date > s.admit_date "
              "AND julianday(b.admit_date) - julianday(s.discharge_date) BETWEEN 1 AND 30) AS readmitted FROM s WHERE substr(s.discharge_date, 1, 4) = :year) ")
_READMIT_PAIRS = ("WITH " + _STAYS + "pairs AS (SELECT b.patient_id, b.admit_date AS readmit_admit, MAX(a.discharge_date) AS index_discharge FROM st a JOIN st b ON a.patient_id = b.patient_id "
                  "WHERE a.type = 'inpatient' AND b.type = 'inpatient' AND a.discharge_date IS NOT NULL AND a.admit_date < b.admit_date "
                  "AND julianday(b.admit_date) - julianday(a.discharge_date) BETWEEN 1 AND 30 AND substr(b.admit_date, 1, 4) = :year GROUP BY b.patient_id, b.admit_date) ")
# Every readmission in a year with its two stays, the 7-day visit flag and every document from the prior admission to 30 days after the readmission.
_READMIT_DOCS = (_READMIT_PAIRS + ", c AS (SELECT p.patient_id, p.readmit_admit, p.index_discharge, "
               "(SELECT MAX(s.admit_date) FROM st s WHERE s.patient_id = p.patient_id AND s.type = 'inpatient' AND s.discharge_date = p.index_discharge) AS index_admit, "
               "(SELECT MAX(s.discharge_date) FROM st s WHERE s.patient_id = p.patient_id AND s.type = 'inpatient' AND s.admit_date = p.readmit_admit) AS readmit_discharge, "
               "EXISTS (SELECT 1 FROM visit v WHERE v.patient_id = p.patient_id AND v.event_date > p.index_discharge AND v.event_date <= date(p.index_discharge, '+7 day') "
               "AND v.event_date < p.readmit_admit AND v.type NOT IN ('inpatient', 'emergency', 'observation', 'telephone', 'orders_only')) AS visit7 FROM pairs p) "
               "SELECT c.patient_id, c.readmit_admit, COALESCE(c.index_admit, '') AS index_admit, c.index_discharge, COALESCE(c.readmit_discharge, '') AS readmit_discharge, c.visit7, "
               "d.record_id, d.event_date, d.document_type FROM c LEFT JOIN document d ON d.patient_id = c.patient_id AND d.event_date >= COALESCE(c.index_admit, c.index_discharge) "
               "AND d.event_date <= date(COALESCE(c.readmit_discharge, c.readmit_admit), '+30 day') ORDER BY c.patient_id, c.readmit_admit, d.event_date, d.record_id")
# Members enrolled in the year, their attributed practice (latest month) and age at year end; then one row per member and
# measure they are eligible for, with gap = 1 when the measure is not met and a plain statement of what is missing.
_CARE_GAPS = ("en AS (SELECT m.patient_id, (SELECT x.attribution_practice_id FROM member_month x WHERE x.patient_id = m.patient_id AND substr(x.month, 1, 4) = :year "
              "ORDER BY x.month DESC LIMIT 1) AS practice, MAX(m.line_of_business = 'medicare' OR m.line_of_business = 'dual') AS medicare FROM member_month m WHERE substr(m.month, 1, 4) = :year GROUP BY m.patient_id), "
              "pe AS (SELECT en.*, p.sex_reported AS sex, CAST((julianday(:year || '-12-31') - julianday(p.birth_date)) / 365.25 AS INTEGER) AS age FROM en JOIN patient p ON p.patient_id = en.patient_id), "
              "dm AS (SELECT pe.patient_id, pe.practice, (SELECT x.value_canonical FROM measurement x WHERE x.patient_id = pe.patient_id AND x.concept = 'hba1c' AND substr(x.event_date, 1, 4) = :year "
              "ORDER BY x.event_date DESC LIMIT 1) AS a1c FROM pe WHERE pe.age BETWEEN 18 AND 75 AND EXISTS (SELECT 1 FROM condition c WHERE c.patient_id = pe.patient_id "
              "AND c.concept IN ('diabetes', 'type_2_diabetes', 'type_1_diabetes') AND COALESCE(c.event_date, '') <= :year || '-12-31')), "
              "g AS (SELECT 'diabetes_a1c' AS measure, patient_id, practice, CASE WHEN a1c IS NULL OR a1c > 9 THEN 1 ELSE 0 END AS gap, "
              "CASE WHEN a1c IS NULL THEN 'no HbA1c result in the year' WHEN a1c > 9 THEN 'latest HbA1c ' || a1c || ', above 9' ELSE '' END AS detail FROM dm "
              "UNION ALL SELECT 'statin_cardiovascular', pe.patient_id, pe.practice, CASE WHEN EXISTS (SELECT 1 FROM fill f WHERE f.patient_id = pe.patient_id AND f.drug_class = 'statin' "
              "AND substr(f.fill_date, 1, 4) = :year) THEN 0 ELSE 1 END, 'no statin fill in the year' FROM pe WHERE pe.age BETWEEN 21 AND 75 AND EXISTS (SELECT 1 FROM condition c "
              "WHERE c.patient_id = pe.patient_id AND c.concept IN ('coronary_artery_disease', 'myocardial_infarction') AND COALESCE(c.event_date, '') <= :year || '-12-31') "
              "UNION ALL SELECT 'breast_cancer_screening', pe.patient_id, pe.practice, CASE WHEN EXISTS (SELECT 1 FROM cancer_screening s WHERE s.patient_id = pe.patient_id "
              "AND s.test = 'bilateral_screening_mammography' AND s.event_date >= (CAST(:year AS INTEGER) - 2) || '-10-01' AND s.event_date <= :year || '-12-31') THEN 0 ELSE 1 END, "
              "'no screening mammogram since 1 October two years earlier' FROM pe WHERE pe.sex = 'F' AND pe.age BETWEEN 52 AND 74 "
              "UNION ALL SELECT 'annual_wellness_visit', pe.patient_id, pe.practice, CASE WHEN EXISTS (SELECT 1 FROM wellness_visit w WHERE w.patient_id = pe.patient_id AND w.awv = 1 "
              "AND substr(w.event_date, 1, 4) = :year) THEN 0 ELSE 1 END, 'no annual wellness visit in the year' FROM pe WHERE pe.medicare = 1)")
RECIPES = {
    'utilization_count': {
        'title': 'Number of utilization events of one kind in one calendar year',
        'params': {'kind': {'type': 'enum', 'values': list(KINDS)}, 'year': {'type': 'year'}},
        'sql': "SELECT COUNT(*) AS events FROM utilization_event WHERE kind = :kind AND substr(event_date, 1, 4) = :year",
        'patterns': [r'how many ' + _alt(KINDS) % 'kind' + r' (?:were there|occurred|happened) in ' + YEAR]},
    'utilization_by_month': {
        'title': 'Monthly count of utilization events of one kind in one calendar year',
        'params': {'kind': {'type': 'enum', 'values': list(KINDS)}, 'year': {'type': 'year'}},
        'sql': "SELECT substr(event_date, 1, 7) AS month, COUNT(*) AS events FROM utilization_event "
               "WHERE kind = :kind AND substr(event_date, 1, 4) = :year GROUP BY 1 ORDER BY 1",
        'grain': ['month'], 'total': {'column': 'events', 'recipe': 'utilization_count'},
        'patterns': [r'(?:show|list) (?:the )?monthly ' + _alt(KINDS) % 'kind' + r' (?:in|for|during) ' + YEAR]},
    'stays_by_organization': {
        'title': 'Inpatient stays admitted in one year by organization, with received and absent discharge dates',
        'params': {'year': {'type': 'year'}},
        'sql': "SELECT organization_id, COUNT(*) AS stays, SUM(discharge_known) AS discharge_received, "
               "COUNT(*) - SUM(discharge_known) AS discharge_absent FROM stay WHERE type = 'inpatient' "
               "AND substr(admit_date, 1, 4) = :year GROUP BY 1 ORDER BY 1",
        'grain': ['organization_id'],
        'patterns': [r'(?:show|list) inpatient stays admitted in ' + YEAR + r' by organization']},
    # Replaced 2026-11-16 on Mike's decision: the earlier version summed the stay table's readmitted_30d flag, which counts a
    # stay recorded twice as a readmission after zero days (2029: 106 of 505, 21.0%, against 72 of 443, 16.3%).
    'readmission_rate': {
        'title': '30-day readmission rate for inpatient stays discharged in one year: stays discharged (each hospital stay counted once), how many were followed by an inpatient admission 1 to 30 days after discharge, and the rate',
        'params': {'year': {'type': 'year'}},
        'sql': _STAY_ONCE + "SELECT COUNT(*) AS stays, SUM(readmitted) AS readmitted_within_30_days, ROUND(1.0 * SUM(readmitted) / COUNT(*), 4) AS rate FROM d",
        'patterns': [r'what was the 30[- ]day readmission rate (?:in|for) ' + YEAR]},
    'appointments_by_status': {
        'title': 'Appointments scheduled in one year by final status',
        'params': {'year': {'type': 'year'}},
        'sql': "SELECT final_status, COUNT(*) AS appointments FROM appointment WHERE substr(scheduled_date, 1, 4) = :year GROUP BY 1 ORDER BY 1",
        'grain': ['final_status'],
        'patterns': [r'(?:show|list) appointments (?:scheduled )?in ' + YEAR + r' by (?:final )?status']},
    'patients_with_condition': {
        'title': 'Number of patients with recorded evidence of one condition concept',
        'params': {'concept': {'type': 'vocabulary', 'query': "SELECT DISTINCT concept FROM concept_patient WHERE kind = 'condition'"}},
        'sql': "SELECT COUNT(DISTINCT patient_id) AS patients FROM concept_patient WHERE kind = 'condition' AND concept = :concept",
        'patterns': [r'how many patients have (?:recorded )?(?P<concept>[a-z0-9 _-]+?)(?: evidence)?\??$']},
    'top_conditions': {
        'title': 'The most common condition concepts by number of patients',
        'params': {'n': {'type': 'int', 'min': 1, 'max': 50}},
        'sql': "SELECT concept, COUNT(DISTINCT patient_id) AS patients FROM concept_patient WHERE kind = 'condition' "
               "GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT :n",
        'grain': ['concept'],
        'patterns': [r'what are the (?P<n>\d+) most common conditions']},
    'fills_by_class': {
        'title': 'Medication fills and distinct patients by drug class in one year',
        'params': {'year': {'type': 'year'}},
        'sql': "SELECT drug_class, COUNT(*) AS fills, COUNT(DISTINCT patient_id) AS patients FROM fill "
               "WHERE substr(fill_date, 1, 4) = :year AND drug_class IS NOT NULL GROUP BY 1 ORDER BY 1",
        'grain': ['drug_class'],
        'patterns': [r'(?:show|list) medication fills in ' + YEAR + r' by drug class']},
    'fills_for_class': {
        'title': 'Fills and distinct patients for one drug class in one year',
        'params': {'drug_class': {'type': 'vocabulary', 'query': "SELECT DISTINCT drug_class FROM fill WHERE drug_class IS NOT NULL"},
                   'year': {'type': 'year'}},
        'sql': "SELECT COUNT(*) AS fills, COUNT(DISTINCT patient_id) AS patients FROM fill WHERE drug_class = :drug_class "
               "AND substr(fill_date, 1, 4) = :year",
        'patterns': [r'how many (?P<drug_class>[a-z0-9 _-]+?) fills were there in ' + YEAR]},
    'claims_by_payer': {
        'title': 'Claims, billed, allowed and net payer-paid cents by payer for services in one year',
        'params': {'year': {'type': 'year'}},
        'sql': "SELECT payer, COUNT(*) AS claims, SUM(billed_cents) AS billed_cents, SUM(allowed_cents) AS allowed_cents, "
               "SUM(net_payer_paid_cents) AS net_payer_paid_cents FROM claim WHERE substr(service_date, 1, 4) = :year GROUP BY 1 ORDER BY 1",
        'grain': ['payer'],
        'patterns': [r'(?:show|list) claims (?:and paid amounts )?by payer for services in ' + YEAR]},
    'denial_rate_by_payer': {
        'title': 'Share of claims ever denied by payer for services in one year',
        'params': {'year': {'type': 'year'}},
        'sql': "SELECT payer, COUNT(*) AS claims, SUM(ever_denied) AS ever_denied, ROUND(1.0 * SUM(ever_denied) / COUNT(*), 4) AS denial_rate "
               "FROM claim WHERE substr(service_date, 1, 4) = :year GROUP BY 1 ORDER BY 1",
        'grain': ['payer'],
        'patterns': [r'what was the claim denial rate by payer in ' + YEAR]},
    'members_by_payer': {
        'title': 'Enrolled members by payer in one month',
        'params': {'month': {'type': 'month'}},
        'sql': "SELECT payer_id, COUNT(DISTINCT patient_id) AS members FROM member_month WHERE month = :month GROUP BY 1 ORDER BY 1",
        'grain': ['payer_id'],
        'patterns': [r'how many members did each payer have in ' + MONTH]},
    'deaths_in_year': {
        'title': 'Number of recorded deaths in one year',
        'params': {'year': {'type': 'year'}},
        'sql': "SELECT COUNT(*) AS deaths FROM death WHERE substr(death_date, 1, 4) = :year",
        'patterns': [r'how many (?:recorded )?deaths (?:were there|occurred) in ' + YEAR]},
    'patients_by_group': {
        'title': 'Number of patients by reported sex or by coverage type',
        'params': {'group': {'type': 'identifier', 'values': list(PATIENT_GROUPS)}},
        'sql': "SELECT {group} AS grp, COUNT(*) AS patients FROM patient GROUP BY 1 ORDER BY 1",
        'grain': ['grp'],
        'patterns': [r'how many patients are there by ' + _alt(PATIENT_GROUPS) % 'group']},
    'scanned_documents_stating': {
        'title': 'Number of scanned documents of one document type, dated in one month, whose text states a given thing (each document is read)',
        'params': {'document_type': {'type': 'vocabulary', 'query': "SELECT DISTINCT document_type FROM scanned_document WHERE readable = 1"},
                   'month': {'type': 'month'}, 'statement': {'type': 'text'}},
        'sql': "SELECT record_id, event_date FROM document WHERE source = 'scanned_document' AND document_type = :document_type "
               "AND substr(event_date, 1, 7) = :month ORDER BY record_id",
        'read': {'statement': 'The document states or reports {statement}.', 'mode': 'count'},
        'columns': ['documents_read', 'documents_stating', 'documents_not_stating', 'documents_undecided'],
        'patterns': [r'how many scanned (?P<document_type>[a-z /-]+?)s? dated in ' + MONTH +
                     r' (?:state|mention|report|describe|say|show|document) (?:that )?(?P<statement>.{3,200})']},
    'scanned_documents_stating_in_year': {
        'title': 'Number of scanned documents of one document type, dated in one calendar year, whose text states a given thing (each document is read)',
        'params': {'document_type': {'type': 'vocabulary', 'query': "SELECT DISTINCT document_type FROM scanned_document WHERE readable = 1"},
                   'year': {'type': 'year'}, 'statement': {'type': 'text'}},
        'sql': "SELECT record_id, event_date FROM document WHERE source = 'scanned_document' AND document_type = :document_type "
               "AND substr(event_date, 1, 4) = :year ORDER BY record_id",
        'read': {'statement': 'The document states or reports {statement}.', 'mode': 'count'},
        'columns': ['documents_read', 'documents_stating', 'documents_not_stating', 'documents_undecided'],
        'patterns': [r'how many scanned (?P<document_type>[a-z /-]+?)s? dated in ' + YEAR +
                     r' (?:state|mention|report|describe|say|show|document) (?:that )?(?P<statement>.{3,200})']},
    'hie_discharge_summary_value': {
        'title': 'For one patient, one stated value read out of each exchange (HIE) discharge summary, one row per summary',
        'params': {'patient_id': {'type': 'patient'}, 'value': {'type': 'text'}},
        'sql': "SELECT record_id, event_date FROM document WHERE source = 'hie_document' AND document_type = 'Discharge summary' "
               "AND patient_id = :patient_id ORDER BY event_date, record_id",
        'read': {'statement': 'The discharge summary gives {value}.', 'value': '{value}', 'mode': 'extract'},
        'columns': ['record_id', 'event_date', 'value'],
        'patterns': [r"what (?P<value>.{3,80}?) does each of patient (?P<patient_id>[a-z0-9-]+)'s hie discharge summaries (?:give|state|report|list)"]},
    # --- one patient's guideline heart-failure therapy: what the discrete fields show, and what the notes say ---
    'hf_pillar_fill_status': {
        'title': 'For one patient, pharmacy fill status of each guideline heart-failure medication pillar (discrete fill records)',
        'params': {'patient_id': {'type': 'patient'}},
        'sql': "WITH pillar(pillar, drug_class) AS (VALUES ('RAAS inhibitor (ACE inhibitor, ARB or ARNI)', 'ace_inhibitor'), "
               "('RAAS inhibitor (ACE inhibitor, ARB or ARNI)', 'arb'), ('RAAS inhibitor (ACE inhibitor, ARB or ARNI)', 'arni'), "
               "('Evidence-based beta blocker', 'hf_evidence_based_beta_blocker'), ('MRA', 'mra'), ('SGLT2 inhibitor', 'sglt2_inhibitor')), "
               "clock(as_of) AS (SELECT substr(value, 1, 10) FROM meta WHERE key = 'as_of') "
               "SELECT p.pillar, COUNT(f.fill_id) AS fills_on_record, COALESCE(MAX(f.fill_date), 'no fill on record') AS last_fill_date, "
               "COALESCE(CAST(julianday((SELECT as_of FROM clock)) - julianday(MAX(f.fill_date)) AS INTEGER), -1) AS days_since_last_fill, "
               "CASE WHEN MAX(f.fill_date) IS NULL THEN 'no fill on record' "
               "WHEN julianday((SELECT as_of FROM clock)) - julianday(MAX(f.fill_date)) <= 120 THEN 'filled in the last 120 days' "
               "ELSE 'no fill in the last 120 days' END AS status "
               "FROM pillar p LEFT JOIN fill f ON f.drug_class = p.drug_class AND f.patient_id = :patient_id GROUP BY p.pillar ORDER BY p.pillar",
        'grain': ['pillar'],
        'patterns': [r"what is patient (?P<patient_id>[a-z0-9-]+)'s fill status for each guideline heart failure medication pillar"]},
    'hf_safety_labs': {
        'title': 'For one patient, the latest potassium, eGFR, creatinine, systolic blood pressure and heart rate (discrete measurements)',
        'params': {'patient_id': {'type': 'patient'}},
        'sql': "SELECT concept, value_canonical AS value, unit_canonical AS unit, event_date FROM measurement_latest "
               "WHERE patient_id = :patient_id AND concept IN ('potassium', 'egfr', 'creatinine', 'systolic_bp', 'heart_rate') ORDER BY concept",
        'grain': ['concept'],
        'patterns': [r"what are patient (?P<patient_id>[a-z0-9-]+)'s latest potassium, egfr, creatinine, blood pressure and heart rate"]},
    'hf_stored_barrier_records': {
        'title': 'For one patient, barrier records already extracted from notes for guideline heart-failure medications (stored by the earlier extraction pipeline)',
        'params': {'patient_id': {'type': 'patient'}},
        'sql': "SELECT COALESCE(gdmt_pillar, drug_class) AS pillar_or_class, barrier_type, evidence_text, event_date, record_id, method AS extracted_by FROM therapy_barrier "
               "WHERE patient_id = :patient_id AND (gdmt_pillar IS NOT NULL OR drug_class IN ('ace_inhibitor', 'arb', 'arni', 'hf_evidence_based_beta_blocker', 'beta_blocker', 'mra', 'sglt2_inhibitor')) "
               "UNION ALL SELECT 'no stored record', 'none', 'The earlier extraction stored no barrier record for these medications', '', '', '' "
               "WHERE NOT EXISTS (SELECT 1 FROM therapy_barrier WHERE patient_id = :patient_id AND (gdmt_pillar IS NOT NULL OR drug_class IN "
               "('ace_inhibitor', 'arb', 'arni', 'hf_evidence_based_beta_blocker', 'beta_blocker', 'mra', 'sglt2_inhibitor'))) ORDER BY 4, 5",
        'patterns': [r"what barrier records are stored for patient (?P<patient_id>[a-z0-9-]+)'s guideline heart failure medications"]},
    'hf_medication_reasons_in_notes': {
        'title': 'For one patient, the reason each document states for a heart-failure medication not being taken, held, stopped or not started (each document is read)',
        'params': {'patient_id': {'type': 'patient'}},
        'sql': "SELECT record_id, event_date, source FROM document WHERE patient_id = :patient_id ORDER BY event_date, record_id",
        # Typed judgments on passages (reasons.py): code finds each passage about a pillar medication, System One picks the kind of reason.
        'read': {'statement': 'The passage states a reason a guideline heart failure medication is not being taken, was held, stopped, not started or not increased.',
                 'mode': 'medication_reasons'},
        'columns': ['pillar', 'medication', 'reason_kind', 'passage', 'first_date', 'last_date', 'documents'],
        'patterns': [r"what reason does each of patient (?P<patient_id>[a-z0-9-]+)'s documents give for a heart failure medication not being taken"]},
    # --- one patient's most recent 30-day readmission: the two stays, what happened between them, and what the record states ---
    'readmission_stays': {
        'title': "For one patient, the inpatient stay admitted on a given date and the stay discharged in the 30 days before it (discrete stay records)",
        'params': {'patient_id': {'type': 'patient'}, 'readmit_date': {'type': 'date'}},
        'sql': _READMIT_CTE + "SELECT 'stay before the readmission' AS stay, index_admit AS admit_date, index_discharge AS discharge_date, index_org AS organization_id, "
               "-1 AS days_after_prior_discharge FROM w WHERE index_admit IS NOT NULL UNION ALL "
               "SELECT 'readmission', readmit_admit, COALESCE(readmit_discharge, 'not recorded'), readmit_org, "
               "COALESCE(CAST(julianday(readmit_admit) - julianday(index_discharge) AS INTEGER), -1) FROM w WHERE readmit_admit IS NOT NULL ORDER BY 2",
        'grain': ['stay'],
        'patterns': [r"what are patient (?P<patient_id>[a-z0-9-]+)'s readmission on " + DATE + r" and the stay before it"]},
    'readmission_chart_statements': {
        'title': "For one patient, what the documents state about the admission on a given date and the stay before it: why admitted, discharge instructions, imaging impressions, and any advance directive or code status (each document is read)",
        'params': {'patient_id': {'type': 'patient'}, 'readmit_date': {'type': 'date'}},
        'sql': _READMIT_CTE + "SELECT d.record_id, d.event_date, d.source, d.document_type, COALESCE(w.index_admit, '') AS index_admit, COALESCE(w.index_discharge, '') AS index_discharge, "
               "w.readmit_admit, COALESCE(w.readmit_discharge, '') AS readmit_discharge FROM document d, w WHERE d.patient_id = :patient_id AND w.readmit_admit IS NOT NULL "
               "ORDER BY d.event_date, d.record_id",
        # Code finds each statement and assigns it to a stay (readmission.py); System One judges only the unlabelled admission sentences.
        'read': {'statement': 'The passage says why the patient was admitted to hospital.', 'mode': 'admission_reasons'},
        'columns': ['stay', 'stated_as', 'passage', 'record_id', 'event_date'],
        'patterns': [r"what do patient (?P<patient_id>[a-z0-9-]+)'s documents state about the admission on " + DATE + r" and the stay before it"]},
    'readmission_follow_up': {
        'title': "For one patient, what is on record between the prior discharge and the admission on a given date: an outpatient visit within 7 days, telephone contacts, emergency visits, appointments by status, pharmacy fills",
        'params': {'patient_id': {'type': 'patient'}, 'readmit_date': {'type': 'date'}},
        'sql': _READMIT_CTE +
               "SELECT 'outpatient visit within 7 days of discharge' AS item, CASE WHEN COUNT(*) > 0 THEN 'yes' ELSE 'no' END AS on_record, COALESCE(MIN(v.event_date), '') AS first_date "
               "FROM visit v, w WHERE v.patient_id = :patient_id AND v.event_date > w.index_discharge AND v.event_date <= date(w.index_discharge, '+7 day') AND v.event_date < w.readmit_admit "
               "AND v.type NOT IN ('inpatient', 'emergency', 'observation', 'telephone', 'orders_only') "
               "UNION ALL SELECT 'outpatient visits between the stays', CAST(COUNT(*) AS TEXT), COALESCE(MIN(v.event_date), '') FROM visit v, w WHERE v.patient_id = :patient_id "
               "AND v.event_date > w.index_discharge AND v.event_date < w.readmit_admit AND v.type NOT IN ('inpatient', 'emergency', 'observation', 'telephone', 'orders_only') "
               "UNION ALL SELECT 'telephone contacts between the stays', CAST(COUNT(*) AS TEXT), COALESCE(MIN(v.event_date), '') FROM visit v, w WHERE v.patient_id = :patient_id "
               "AND v.event_date > w.index_discharge AND v.event_date < w.readmit_admit AND v.type = 'telephone' "
               "UNION ALL SELECT 'emergency visits between the stays', CAST(COUNT(*) AS TEXT), COALESCE(MIN(v.event_date), '') FROM visit v, w WHERE v.patient_id = :patient_id "
               "AND v.event_date > w.index_discharge AND v.event_date < w.readmit_admit AND v.type = 'emergency' "
               "UNION ALL SELECT 'appointments between the stays: ' || a.final_status, CAST(COUNT(*) AS TEXT), MIN(a.scheduled_date) FROM appointment a, w WHERE a.patient_id = :patient_id "
               "AND a.scheduled_date > w.index_discharge AND a.scheduled_date < w.readmit_admit GROUP BY a.final_status "
               "UNION ALL SELECT 'pharmacy fills between the stays', CAST(COUNT(*) AS TEXT), COALESCE(MIN(f.fill_date), '') FROM fill f, w WHERE f.patient_id = :patient_id "
               "AND f.fill_date > w.index_discharge AND f.fill_date < w.readmit_admit ORDER BY 1",
        'grain': ['item'],
        'patterns': [r"what follow-up is on record for patient (?P<patient_id>[a-z0-9-]+) between the prior discharge and the admission on " + DATE]},
    'readmission_risk_factors': {
        'title': "For one patient, recorded risk factors as of the admission on a given date: age, coverage, chronic conditions, inpatient admissions in the prior 12 months, emergency visits in the prior 6 months, length of the prior stay, medication classes filled, positive social-need screens, interpreter need",
        'params': {'patient_id': {'type': 'patient'}, 'readmit_date': {'type': 'date'}},
        'sql': _READMIT_CTE +
               "SELECT 'age' AS factor, CAST(age_latest AS TEXT) AS on_record FROM patient WHERE patient_id = :patient_id "
               "UNION ALL SELECT 'coverage', COALESCE(coverage_type, 'not recorded') FROM patient WHERE patient_id = :patient_id "
               "UNION ALL SELECT 'interpreter needed', CASE WHEN interpreter_needed IN (1, '1', 'true', 'yes') THEN 'yes' ELSE 'no' END FROM patient WHERE patient_id = :patient_id "
               "UNION ALL SELECT 'chronic conditions on record', CAST(COUNT(DISTINCT concept) AS TEXT) FROM condition WHERE patient_id = :patient_id AND chronic = 1 AND concept IS NOT NULL "
               "UNION ALL SELECT 'chronic condition: ' || concept, MIN(COALESCE(event_date, '')) FROM condition WHERE patient_id = :patient_id AND chronic = 1 AND concept IS NOT NULL GROUP BY concept "
               "UNION ALL SELECT 'inpatient admissions in the prior 12 months', CAST(COUNT(DISTINCT s.admit_date) AS TEXT) FROM st s WHERE s.patient_id = :patient_id AND s.type = 'inpatient' "
               "AND s.admit_date < :readmit_date AND s.admit_date >= date(:readmit_date, '-365 day') "
               "UNION ALL SELECT 'emergency visits in the prior 6 months', CAST(COUNT(DISTINCT v.event_date) AS TEXT) FROM visit v WHERE v.patient_id = :patient_id AND v.type = 'emergency' "
               "AND v.event_date < :readmit_date AND v.event_date >= date(:readmit_date, '-183 day') "
               "UNION ALL SELECT 'length of the prior stay in days', COALESCE(CAST(CAST(julianday(index_discharge) - julianday(index_admit) AS INTEGER) AS TEXT), 'no prior stay') FROM w "
               "UNION ALL SELECT 'medication classes filled in the prior 120 days', CAST(COUNT(DISTINCT f.drug_class) AS TEXT) FROM fill f WHERE f.patient_id = :patient_id AND f.drug_class IS NOT NULL "
               "AND f.fill_date < :readmit_date AND f.fill_date >= date(:readmit_date, '-120 day') "
               "UNION ALL SELECT 'positive social-need screen: ' || n.need, MAX(n.event_date) FROM social_need n WHERE n.patient_id = :patient_id AND n.positive = 1 AND n.event_date <= :readmit_date GROUP BY n.need "
               "ORDER BY 1",
        'grain': ['factor'],
        'patterns': [r"what risk factors are on record for patient (?P<patient_id>[a-z0-9-]+) as of the admission on " + DATE]},
    # --- Bridge Call (a day-2 call after discharge). The queue and the call sheet are recipes; the agent's rules are code in
    # clinical_core/agere/tiered/bridge_call.py. Nothing here contacts anyone. Both show only what was on record by the call
    # date: a condition, appointment or fill recorded later is not on the sheet.
    'bridge_call_queue': {
        'title': "Patients due a day-2 call on a given date: each hospital stay that ended two days earlier, the patient alive and not back in hospital, with what is on record since discharge (outpatient visits, telephone contacts, pharmacy fills, the next appointment)",
        'params': {'call_date': {'type': 'date'}},
        'sql': "WITH " + _STAYS + "due AS (SELECT s.patient_id, s.admit_date, s.discharge_date FROM st s WHERE s.discharge_date = date(:call_date, '-2 day') "
               "AND NOT EXISTS (SELECT 1 FROM death d WHERE d.patient_id = s.patient_id AND d.death_date <= :call_date) "
               "AND NOT EXISTS (SELECT 1 FROM st b WHERE b.patient_id = s.patient_id AND b.admit_date > s.admit_date AND b.admit_date <= :call_date)) "
               "SELECT due.patient_id, due.admit_date, due.discharge_date, CAST(julianday(due.discharge_date) - julianday(due.admit_date) AS INTEGER) AS days_in_hospital, "
               "COALESCE(p.preferred_language, 'not recorded') AS preferred_language, CASE WHEN p.interpreter_needed IN (1, '1', 'true', 'yes') THEN 'yes' ELSE 'no' END AS interpreter_needed, "
               "(SELECT COUNT(*) FROM st x WHERE x.patient_id = due.patient_id AND x.admit_date < due.admit_date AND x.admit_date >= date(due.admit_date, '-365 day')) AS admissions_in_prior_12_months, "
               "(SELECT COUNT(*) FROM visit v WHERE v.patient_id = due.patient_id AND v.event_date > due.discharge_date AND v.event_date <= :call_date AND v.type NOT IN ('inpatient', 'emergency', 'observation', 'orders_only')) AS contacts_since_discharge, "
               "(SELECT COUNT(*) FROM fill f WHERE f.patient_id = due.patient_id AND f.fill_date >= due.discharge_date AND f.fill_date <= :call_date) AS fills_since_discharge, "
               "COALESCE((SELECT MIN(a.scheduled_date) FROM appointment a WHERE a.patient_id = due.patient_id AND a.scheduled_date > due.discharge_date AND COALESCE(a.booked_date, a.scheduled_date) <= :call_date), 'none on record') AS next_appointment "
               "FROM due LEFT JOIN patient p ON p.patient_id = due.patient_id ORDER BY admissions_in_prior_12_months DESC, due.patient_id",
        'grain': ['patient_id'],
        'empty': 'No patient is due a day-2 call on that date',
        'patterns': [r'who is due a bridge call on (?P<call_date>20\d{2}-\d{2}-\d{2})', r'which patients are due a (?:day[- ]2|bridge|post[- ]discharge) call on (?P<call_date>20\d{2}-\d{2}-\d{2})']},
    'bridge_call_sheet': {
        'title': "For one patient discharged on a given date, what a caller needs on day 2: the stay, language and interpreter need, coverage, age, prior admissions, chronic conditions, positive social-need screens, pharmacy fills and contacts since discharge, and the next appointment",
        'params': {'patient_id': {'type': 'patient'}, 'discharge_date': {'type': 'date'}},
        'sql': "WITH " + _STAYS + "s AS (SELECT admit_date, discharge_date FROM st WHERE patient_id = :patient_id AND discharge_date = :discharge_date ORDER BY admit_date DESC LIMIT 1) "
               "SELECT 'stay' AS item, COALESCE((SELECT admit_date || ' to ' || discharge_date FROM s), 'no stay ending on that date') AS on_record "
               "UNION ALL SELECT 'age', CAST(age_latest AS TEXT) FROM patient WHERE patient_id = :patient_id "
               "UNION ALL SELECT 'coverage', COALESCE(coverage_type, 'not recorded') FROM patient WHERE patient_id = :patient_id "
               "UNION ALL SELECT 'preferred language', COALESCE(preferred_language, 'not recorded') FROM patient WHERE patient_id = :patient_id "
               "UNION ALL SELECT 'interpreter needed', CASE WHEN interpreter_needed IN (1, '1', 'true', 'yes') THEN 'yes' ELSE 'no' END FROM patient WHERE patient_id = :patient_id "
               "UNION ALL SELECT 'inpatient admissions in the prior 12 months', CAST(COUNT(*) AS TEXT) FROM st x, s WHERE x.patient_id = :patient_id AND x.admit_date < s.admit_date AND x.admit_date >= date(s.admit_date, '-365 day') "
               "UNION ALL SELECT 'chronic condition: ' || concept, MIN(COALESCE(event_date, '')) FROM condition WHERE patient_id = :patient_id AND chronic = 1 AND concept IS NOT NULL AND COALESCE(event_date, '') <= date(:discharge_date, '+2 day') GROUP BY concept "
               "UNION ALL SELECT 'positive social-need screen: ' || n.need, MAX(n.event_date) FROM social_need n WHERE n.patient_id = :patient_id AND n.positive = 1 AND n.event_date <= date(:discharge_date, '+2 day') GROUP BY n.need "
               "UNION ALL SELECT 'pharmacy fills since discharge (to day 2)', CAST(COUNT(*) AS TEXT) FROM fill f WHERE f.patient_id = :patient_id AND f.fill_date >= :discharge_date AND f.fill_date <= date(:discharge_date, '+2 day') "
               "UNION ALL SELECT 'medication classes filled in the 120 days before admission', CAST(COUNT(DISTINCT f.drug_class) AS TEXT) FROM fill f, s WHERE f.patient_id = :patient_id AND f.drug_class IS NOT NULL "
               "AND f.fill_date < s.admit_date AND f.fill_date >= date(s.admit_date, '-120 day') "
               "UNION ALL SELECT 'visits or telephone contacts since discharge (to day 2)', CAST(COUNT(*) AS TEXT) FROM visit v WHERE v.patient_id = :patient_id AND v.event_date > :discharge_date "
               "AND v.event_date <= date(:discharge_date, '+2 day') AND v.type NOT IN ('inpatient', 'emergency', 'observation', 'orders_only') "
               "UNION ALL SELECT 'next appointment', COALESCE((SELECT MIN(a.scheduled_date) FROM appointment a WHERE a.patient_id = :patient_id AND a.scheduled_date > :discharge_date "
               "AND COALESCE(a.booked_date, a.scheduled_date) <= date(:discharge_date, '+2 day')), 'none on record') ORDER BY 1",
        'grain': ['item'],
        'patterns': [r"what is on the (?:bridge )?call sheet for patient (?P<patient_id>[a-z0-9-]+) discharged on (?P<discharge_date>20\d{2}-\d{2}-\d{2})"]},
    # --- ED Second Look and Facility Line. The trigger lists and the screens are recipes; the rules are code in
    # clinical_core/agere/tiered/second_look.py. Both show only what was on record by the date asked about.
    'ed_return_arrivals': {
        'title': "Emergency department arrivals on a given date by patients discharged from hospital in the previous 30 days: days since discharge, where the stay discharged them to, and what is on record since (contacts, pharmacy fills, the next appointment)",
        'params': {'arrival_date': {'type': 'date'}},
        'sql': "WITH " + _STAYS + "ed AS (SELECT DISTINCT patient_id FROM utilization_event WHERE kind = 'ed_visit' AND event_date = :arrival_date), "
               "last AS (SELECT s.patient_id, MAX(s.discharge_date) AS discharge_date FROM st s JOIN ed ON ed.patient_id = s.patient_id "
               "WHERE s.discharge_date < :arrival_date AND s.discharge_date >= date(:arrival_date, '-30 day') GROUP BY s.patient_id) "
               "SELECT last.patient_id, last.discharge_date, CAST(julianday(:arrival_date) - julianday(last.discharge_date) AS INTEGER) AS days_since_discharge, "
               "COALESCE((SELECT a.discharge_disposition FROM adt_visit a WHERE a.patient_id = last.patient_id AND a.discharge_date = last.discharge_date AND a.discharge_disposition IS NOT NULL LIMIT 1), 'not recorded') AS discharged_to, "
               "(SELECT COUNT(*) FROM visit v WHERE v.patient_id = last.patient_id AND v.event_date > last.discharge_date AND v.event_date < :arrival_date AND v.type NOT IN ('inpatient', 'emergency', 'observation', 'orders_only')) AS contacts_since_discharge, "
               "(SELECT COUNT(*) FROM fill f WHERE f.patient_id = last.patient_id AND f.fill_date >= last.discharge_date AND f.fill_date <= :arrival_date) AS fills_since_discharge, "
               "COALESCE((SELECT MIN(a.scheduled_date) FROM appointment a WHERE a.patient_id = last.patient_id AND a.scheduled_date >= :arrival_date AND COALESCE(a.booked_date, a.scheduled_date) <= :arrival_date), 'none on record') AS next_appointment "
               "FROM last WHERE NOT EXISTS (SELECT 1 FROM death d WHERE d.patient_id = last.patient_id AND d.death_date < :arrival_date) "
               "AND NOT EXISTS (SELECT 1 FROM st h WHERE h.patient_id = last.patient_id AND h.admit_date < :arrival_date AND (h.discharge_date IS NULL OR h.discharge_date >= :arrival_date)) "
               "ORDER BY days_since_discharge, last.patient_id",
        'grain': ['patient_id'],
        'empty': 'No patient discharged in the previous 30 days arrived in the emergency department on that date',
        'patterns': [r'which recently discharged patients (?:arrived|are) in the emergency department on ' + DATE.replace('readmit_date', 'arrival_date'),
                     r'who (?:came|is) back (?:to|in) the emergency department on ' + DATE.replace('readmit_date', 'arrival_date')]},
    'facility_census': {
        'title': "Patients in a skilled nursing or rehabilitation facility after a hospital discharge, on a given date: discharged to a facility in the previous 30 days, alive, and not readmitted since",
        'params': {'census_date': {'type': 'date'}},
        'sql': "WITH " + _STAYS + "f AS (SELECT s.patient_id, s.admit_date, s.discharge_date, a.discharge_disposition FROM st s JOIN adt_visit a ON a.patient_id = s.patient_id AND a.discharge_date = s.discharge_date "
               "WHERE a.discharge_disposition IN ('snf', 'irf') AND s.discharge_date <= :census_date AND s.discharge_date >= date(:census_date, '-30 day') "
               "AND NOT EXISTS (SELECT 1 FROM st b WHERE b.patient_id = s.patient_id AND b.admit_date > s.admit_date AND b.admit_date <= :census_date) "
               "AND NOT EXISTS (SELECT 1 FROM death d WHERE d.patient_id = s.patient_id AND d.death_date <= :census_date)) "
               "SELECT DISTINCT f.patient_id, f.discharge_date, CASE f.discharge_disposition WHEN 'snf' THEN 'skilled nursing facility' ELSE 'rehabilitation facility' END AS facility, "
               "CAST(julianday(:census_date) - julianday(f.discharge_date) AS INTEGER) AS days_in_facility, "
               "(SELECT COUNT(*) FROM st x WHERE x.patient_id = f.patient_id AND x.admit_date < f.admit_date AND x.admit_date >= date(f.admit_date, '-365 day')) AS admissions_in_prior_12_months "
               "FROM f ORDER BY days_in_facility, f.patient_id",
        'grain': ['patient_id'],
        'empty': 'No patient is in a facility after a hospital discharge on that date',
        'patterns': [r'which patients are in a (?:nursing |rehabilitation |post[- ]acute )?facility after discharge on ' + DATE.replace('readmit_date', 'census_date'),
                     r'who is on the facility line (?:list|census) on ' + DATE.replace('readmit_date', 'census_date')]},
    # --- Value-based care. Cost per member per month, the attributed panel, high-cost members and measure-style care gaps.
    # The measures follow the shape of common quality measures but are simplified to what this warehouse holds and are not
    # certified measure results; each title states the rule. Spend is payer paid amounts on claims that count in metrics.
    'quarterly_payer_paid_pmpm': {
        'title': 'Current final-paid medical claims, by service date, per attributed member-month for a payer and quarter',
        'params': {'payer': {'type': 'vocabulary', 'query': 'SELECT DISTINCT payer_id FROM member_month WHERE payer_id IS NOT NULL'},
                   'quarter': {'type': 'int', 'min': 1, 'max': 4}, 'year': {'type': 'year'}},
        'sql': '''WITH bounds AS (
                    SELECT printf('%04d-%02d', :year, 3*:quarter-2) AS first_month,
                           printf('%04d-%02d', :year, 3*:quarter) AS last_month
                  ), mm AS (
                    SELECT DISTINCT patient_id, month FROM member_month, bounds
                    WHERE payer_id=:payer AND month BETWEEN first_month AND last_month AND attribution_practice_id IS NOT NULL
                  ), paid AS (
                    SELECT sum(paid_cents) AS cents FROM payer_claim, bounds
                    WHERE payer_id=:payer AND substr(service_from,1,7) BETWEEN first_month AND last_month
                      AND counts_in_metrics = 1 AND version_status='current' AND final_status='paid'
                  )
                  SELECT round(cents / 100.0 / nullif((SELECT count(*) FROM mm), 0), 2) AS paid_dollars_per_attributed_member_month FROM paid''',
        'grain': [],
        'patterns': [
            r'for (?P<payer>[\w -]+),? (?:what (?:was|is)|show) (?:the )?(?:current )?final[- ]paid medical (?:spend(?:ing)?|cost) per attributed member[- ]month (?:in|for|during) q(?P<quarter>[1-4]) (?P<year>20\d{2})(?:[?.] use service dates and (?P=payer) member[- ]months in the quarter)?(?:[?.] report (?:dollars )?to the nearest cent)?',
            r'(?:what (?:was|is)|show) (?:the )?(?:current )?final[- ]paid medical (?:pmpm|spend(?:ing)? per attributed member[- ]month) for (?P<payer>[\w -]+) (?:in|for|during) q(?P<quarter>[1-4]) (?P<year>20\d{2})',
        ]},
    'change_in_monthly_payer_paid_pmpm': {
        'title': 'Change in current final-paid medical dollars per enrolled member-month for a single payer, by service month',
        'params': {'payer': {'type': 'vocabulary', 'query': 'SELECT DISTINCT payer_id FROM member_month WHERE payer_id IS NOT NULL'},
                   'first': {'type': 'calendar_month'}, 'last': {'type': 'calendar_month'}, 'year': {'type': 'year'}},
        'sql': '''WITH periods AS (
            SELECT 1 AS ord, printf('%04d-%02d', :year, :first) AS month
            UNION ALL SELECT 2, printf('%04d-%02d', :year, :last)
          ), rates AS (
            SELECT ord, month,
              (SELECT count(DISTINCT m.patient_id) FROM member_month m
               WHERE m.payer_id=:payer AND m.month=p.month) AS member_months,
              (SELECT coalesce(sum(c.paid_cents),0) FROM payer_claim c
               WHERE c.payer_id=:payer AND substr(c.service_from,1,7)=p.month
                 AND c.counts_in_metrics=1 AND c.version_status='current' AND c.final_status='paid') AS cents
            FROM periods p
          )
          SELECT round(b.cents/100.0/b.member_months-a.cents/100.0/a.member_months, 2) AS change_usd_per_member_month,
                 a.month AS from_month, b.month AS to_month, a.member_months AS from_member_months, b.member_months AS to_member_months
          FROM rates a JOIN rates b ON a.ord=1 AND b.ord=2 WHERE a.member_months>0 AND b.member_months>0''',
        'grain': [], 'empty': 'One or both comparison months have no recorded member-month denominator for this payer',
        'patterns': [
            r'for (?P<payer>[\w -]+),? (?:by how many dollars did|how (?:much )?did) (?:current )?final[- ]paid medical (?:spend(?:ing)? per member[- ]month|pmpm) change from (?P<first>[a-z]+) to (?P<last>[a-z]+) (?P<year>20\d{2})(?:[?.] use current claims by service month and (?P=payer) member[- ]months in the same month)?(?:[?.] report (?P=last) minus (?P=first)(?:,? rounded to cents)?(?:,? with the sign)?)?',
            r'(?:show|calculate) (?:the )?change in (?:current )?final[- ]paid medical pmpm for (?P<payer>[\w -]+) from (?P<first>[a-z]+) to (?P<last>[a-z]+) (?P<year>20\d{2})',
        ]},
    'pmpm_by_line_of_business': {
        'title': "Cost per member per month in one year by line of business: member months, members, payer paid dollars on claims that count in metrics, and paid per member per month",
        'params': {'year': {'type': 'year'}},
        'sql': "WITH mm AS (SELECT line_of_business, COUNT(*) AS member_months, COUNT(DISTINCT patient_id) AS members FROM member_month WHERE substr(month, 1, 4) = :year GROUP BY 1), "
               "paid AS (SELECT c.line_of_business, SUM(c.paid_cents) AS paid_cents FROM payer_claim c WHERE c.counts_in_metrics = 1 AND substr(c.service_from, 1, 4) = :year GROUP BY 1) "
               "SELECT mm.line_of_business, mm.member_months, mm.members, ROUND(COALESCE(paid.paid_cents, 0) / 100.0, 2) AS paid_dollars, "
               "ROUND(COALESCE(paid.paid_cents, 0) / 100.0 / mm.member_months, 2) AS paid_pmpm_dollars, :year AS year FROM mm LEFT JOIN paid ON paid.line_of_business = mm.line_of_business ORDER BY mm.member_months DESC",
        'grain': ['line_of_business'],
        'patterns': [r'what (?:was|is) the (?:cost|spend|paid amount) per member per month (?:in|for) ' + YEAR + r'(?: by line of business)?', r'what (?:was|is) the pmpm (?:in|for) ' + YEAR + r'(?: by line of business)?']},
    # ---- the ACO job (2026-11-16): the MSSP population (the payer named in aco_contract), its spend against the contract benchmark,
    # shared savings, CMS-HCC V28 risk scores and the members driving spend. Contract terms come from aco_contract
    # (config/agere/contracts; the demo terms are authored), risk scores from risk_score / patient_hcc (aco.py).
    'aco_population': {
        'title': 'The ACO (MSSP) population in one year: members with a member month for the payer named in aco_contract, their member months, and the practices they are attributed to',
        'params': {'year': {'type': 'year'}},
        'sql': _ACO_MM + "SELECT COUNT(DISTINCT patient_id) AS members, COUNT(*) AS member_months, COUNT(DISTINCT attribution_practice_id) AS attributed_practices, :year AS year FROM mm",
        'grain': ['year'],
        'patterns': [r'how many (?:members|beneficiaries|patients) (?:were |are )?(?:in|assigned to|attributed to) (?:our |the )?(?:aco|mssp)(?: population)? (?:in|for|during) ' + YEAR,
                     r'how many (?:aco|mssp) (?:members|beneficiaries) (?:were there |did we have )?(?:in|for|during) ' + YEAR]},
    'aco_pmpm': {
        'title': 'ACO (MSSP) spending per member per month in one year against the contract benchmark: member months, paid dollars on the ACO payer\'s claims that count in metrics, actual PMPM, benchmark PMPM and the difference',
        'params': {'year': {'type': 'year'}},
        'sql': _ACO_MM + ", " + _ACO_PAID + "SELECT (SELECT COUNT(*) FROM mm) AS member_months, ROUND((SELECT cents FROM paid) / 100.0, 2) AS paid_dollars, "
               "ROUND((SELECT cents FROM paid) / 100.0 / (SELECT COUNT(*) FROM mm), 2) AS actual_pmpm_dollars, k.benchmark_pmpm_dollars, "
               "ROUND(k.benchmark_pmpm_dollars - (SELECT cents FROM paid) / 100.0 / (SELECT COUNT(*) FROM mm), 2) AS below_benchmark_pmpm_dollars, :year AS year "
               "FROM (SELECT 1) LEFT JOIN aco_contract k ON k.payer_id IN (SELECT payer_id FROM aco_contract) AND k.year = :year",
        'grain': ['year'], 'nullable': ('benchmark_pmpm_dollars', 'below_benchmark_pmpm_dollars'),
        'patterns': [r'what (?:was|is) (?:the |our )?(?:aco|mssp) (?:pmpm|cost per member per month|spend(?:ing)? per member per month) (?:in|for) ' + YEAR + r'(?: (?:against|versus|vs\.?|compared (?:to|with)) (?:the )?benchmark)?',
                     r'what (?:was|is) (?:the |our )?(?:pmpm|cost per member per month) for (?:our |the )?(?:aco|mssp) (?:population )?(?:in|for) ' + YEAR]},
    'aco_shared_savings': {
        'title': 'ACO (MSSP) shared savings for one performance year from the contract terms on file: member months, actual and benchmark PMPM, total savings, savings rate, whether the minimum savings rate and quality standard are met, the sharing rate, the shared savings earned, and whether the terms are authored for a demonstration',
        'params': {'year': {'type': 'year'}},
        'sql': _ACO_MM + ", " + _ACO_PAID + ", s AS (SELECT k.*, (SELECT COUNT(*) FROM mm) AS member_months, (SELECT cents FROM paid) / 100.0 AS paid_dollars "
               "FROM aco_contract k WHERE k.payer_id IN (SELECT payer_id FROM aco_contract) AND k.year = :year), "
               "v AS (SELECT *, paid_dollars / member_months AS actual_pmpm, (benchmark_pmpm_dollars * member_months - paid_dollars) AS savings FROM s) "
               "SELECT member_months, ROUND(actual_pmpm, 2) AS actual_pmpm_dollars, benchmark_pmpm_dollars, ROUND(savings, 2) AS total_savings_dollars, "
               "ROUND(savings / (benchmark_pmpm_dollars * member_months), 4) AS savings_rate, minimum_savings_rate, "
               "CASE WHEN savings / (benchmark_pmpm_dollars * member_months) >= minimum_savings_rate THEN 1 ELSE 0 END AS meets_minimum_savings_rate, "
               "quality_standard_met, sharing_rate, "
               "ROUND(CASE WHEN savings / (benchmark_pmpm_dollars * member_months) >= minimum_savings_rate AND quality_standard_met = 1 THEN savings * sharing_rate ELSE 0 END, 2) AS shared_savings_dollars, "
               "authored_synthetic AS terms_are_demonstration_assumptions, :year AS year FROM v",
        'grain': ['year'],
        'empty': 'No contract terms are on file for that year: give the benchmark PMPM, minimum savings rate and sharing rate',
        'patterns': [r'what (?:were|are|was|is) (?:our |the )?(?:projected |expected )?(?:aco |mssp )?shared savings (?:in|for) ' + YEAR,
                     r'(?:how much|what) (?:did|will|would) (?:we|the aco) (?:earn|get|receive|make) in shared savings (?:in|for) ' + YEAR]},
    'aco_risk_score': {
        'title': 'CMS-HCC V28 risk scores of the ACO (MSSP) population for one diagnosis year: members scored, average payment risk score, average raw V28 score, average demographic-only score, and members with at least one payment HCC',
        'params': {'year': {'type': 'year'}},
        'sql': _ACO_MM + "SELECT COUNT(*) AS members_scored, ROUND(AVG(r.payment_raf), 3) AS average_payment_risk_score, ROUND(AVG(r.v28_raw), 3) AS average_v28_raw_score, "
               "ROUND(AVG(r.demographic_raf), 3) AS average_demographic_score, SUM(r.hcc_count > 0) AS members_with_an_hcc, :year AS year "
               "FROM risk_score r WHERE r.year = :year AND r.patient_id IN (SELECT patient_id FROM mm)",
        'grain': ['year'],
        'patterns': [r'what (?:was|is) the average (?:cms[- ]hcc |v28 |hcc )*(?:risk score|raf|risk adjustment factor) (?:of|for) (?:our |the )?(?:aco|mssp) (?:members|population|beneficiaries) (?:in|for) ' + YEAR]},
    'aco_top_hccs': {
        'title': 'The most common CMS-HCC V28 payment HCCs among ACO (MSSP) members in one diagnosis year: HCC, label and members',
        'params': {'year': {'type': 'year'}, 'n': {'type': 'int', 'min': 1, 'max': 115}},
        'sql': _ACO_MM + "SELECT h.hcc, h.label, COUNT(DISTINCT h.patient_id) AS members FROM patient_hcc h WHERE h.year = :year AND h.patient_id IN (SELECT patient_id FROM mm) "
               "GROUP BY h.hcc, h.label ORDER BY members DESC, h.hcc LIMIT :n",
        'grain': ['hcc'],
        'patterns': [r'what (?:were|are) the (?:top |most common )?(?P<n>\d{1,3}) (?:most common )?(?:hccs|hcc categories|risk conditions) (?:among|in|for) (?:our |the )?(?:aco|mssp) (?:members|population) (?:in|for) ' + YEAR]},
    'aco_spend_drivers': {
        'title': 'The ACO (MSSP) members driving spend in one year: paid dollars on the ACO payer\'s claims that count in metrics, their attributed practice, payment risk score, payment HCCs, hospital stays (each counted once), readmissions and emergency visits that year, highest paid first',
        'params': {'year': {'type': 'year'}, 'n': {'type': 'int', 'min': 1, 'max': 500, 'default': 25}},
        'sql': _ACO_MM + ", paid AS (SELECT patient_id, SUM(paid_cents) AS cents FROM payer_claim WHERE payer_id IN (SELECT payer_id FROM aco_contract) AND counts_in_metrics = 1 "
               "AND substr(service_from, 1, 4) = :year AND patient_id IN (SELECT patient_id FROM mm) GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT :n) "
               "SELECT p.patient_id, ROUND(p.cents / 100.0, 2) AS paid_dollars, "
               "(SELECT x.attribution_practice_id FROM mm x WHERE x.patient_id = p.patient_id ORDER BY x.month DESC LIMIT 1) AS attributed_practice, "
               "(SELECT r.payment_raf FROM risk_score r WHERE r.patient_id = p.patient_id AND r.year = :year) AS payment_risk_score, "
               "(SELECT r.hcc_count FROM risk_score r WHERE r.patient_id = p.patient_id AND r.year = :year) AS payment_hccs, "
               "(SELECT COUNT(*) FROM stay_episode e WHERE e.patient_id = p.patient_id AND substr(e.admit_date, 1, 4) = :year) AS hospital_stays, "
               "(SELECT COUNT(*) FROM stay_episode e WHERE e.patient_id = p.patient_id AND e.is_readmission = 1 AND substr(e.admit_date, 1, 4) = :year) AS readmissions, "
               "(SELECT COUNT(*) FROM utilization_event u WHERE u.patient_id = p.patient_id AND u.kind = 'ed_visit' AND substr(u.event_date, 1, 4) = :year) AS ed_visits "
               "FROM paid p ORDER BY p.cents DESC, p.patient_id",
        'grain': ['patient_id'], 'nullable': ('payment_risk_score', 'payment_hccs'),
        'patterns': [r'which (?:aco|mssp) members (?:drove|drive|account(?:ed)? for) the most (?:spend(?:ing)?|cost) (?:in|for) ' + YEAR,
                     r'(?:who|which) (?:were|are) the (?:top )?(?P<n>\d{1,3}) (?:highest[- ]cost|most expensive) (?:aco|mssp) members (?:in|for) ' + YEAR]},
    'aco_spend_by_claim_type': {
        'title': 'ACO (MSSP) spending by claim type in one year: claims that count in metrics, paid dollars and paid per member per month, for institutional and professional claims',
        'params': {'year': {'type': 'year'}},
        'sql': _ACO_MM + "SELECT c.claim_type, COUNT(*) AS claims, ROUND(SUM(c.paid_cents) / 100.0, 2) AS paid_dollars, ROUND(SUM(c.paid_cents) / 100.0 / (SELECT COUNT(*) FROM mm), 2) AS paid_pmpm_dollars "
               "FROM payer_claim c WHERE c.payer_id IN (SELECT payer_id FROM aco_contract) AND c.counts_in_metrics = 1 AND substr(c.service_from, 1, 4) = :year GROUP BY c.claim_type ORDER BY paid_dollars DESC",
        'grain': ['claim_type'],
        'patterns': [r'how (?:did|does) (?:aco|mssp) spend(?:ing)? (?:in|for) ' + YEAR + r' (?:split|break down) by claim type', r'what (?:was|is) (?:aco|mssp) spend(?:ing)? by claim type (?:in|for) ' + YEAR]},
    # ---- hospital operations core (2026-11-16): ED throughput and boarding, the ED timeliness eCQM thresholds the data can
    # evaluate, discharge timing, and sepsis and heart failure hospitalizations, all over the governed hospital_visit view.
    'ed_admissions_by_month': {
        'title': 'Observed ED visits leading to inpatient admission, by arrival month and calendar year',
        'params': {'year': {'type':'year'}},
        'sql': _ED_ADMISSIONS + ' SELECT month,COUNT(*) AS admitted_ed_visits FROM admitted GROUP BY month ORDER BY month',
        'grain': ['month'],
        'patterns': [r'how many ed visits (?:led to|ended in) inpatient admission by month (?:in|during) ' + YEAR,
                     r'monthly counts of ed visits leading to inpatient admission in ' + YEAR]},
    'ed_boarding_coverage_by_month_facility': {
        'title': 'ED boarding for admitted visits by facility and month, with missing, low-precision and invalid clocks, '
                 'substituted departures and median comparisons with and without substituted departures',
        'params': {'year': {'type':'year'}},
        'sql': _ED_BOARDING_COVERAGE,
        'grain': ['facility_id','month'],
        'nullable': ('median_boarding_minutes','median_recorded_departure_only_minutes'),
        'patterns': [r'for ed visits leading to inpatient admission in ' + YEAR +
                     r', show ed boarding by facility and month with missing, low-precision, invalid and substituted timestamps']},
    'ed_length_of_stay': {
        'title': 'Emergency department length of stay in one year (arrival to departure, by arrival year, or visit date when no arrival time), for patients discharged, admitted and placed in observation: ED visits, visits with usable minute-level times, the median and mean minutes, and visits whose times are implausible (excluded)',
        'params': {'year': {'type': 'year'}},
        'sql': "WITH v AS (SELECT * FROM hospital_visit WHERE has_ed = 1 AND substr(COALESCE(ed_arrival, start_date), 1, 4) = :year), "
               "r AS (SELECT ed_outcome, ed_minutes, ROW_NUMBER() OVER (PARTITION BY ed_outcome ORDER BY ed_minutes) AS rn, COUNT(*) OVER (PARTITION BY ed_outcome) AS n FROM v WHERE ed_minutes IS NOT NULL), "
               "med AS (SELECT ed_outcome, ROUND(AVG(ed_minutes), 1) AS median_minutes FROM r WHERE rn IN ((n + 1) / 2, (n + 2) / 2) GROUP BY 1) "
               "SELECT v.ed_outcome, COUNT(*) AS ed_visits, SUM(v.ed_minutes IS NOT NULL) AS visits_with_times, med.median_minutes, ROUND(AVG(v.ed_minutes), 1) AS mean_minutes, "
               "SUM(v.implausible_times) AS visits_with_implausible_times FROM v LEFT JOIN med USING (ed_outcome) GROUP BY v.ed_outcome ORDER BY ed_visits DESC",
        'grain': ['ed_outcome'], 'nullable': ('median_minutes', 'mean_minutes'),
        'patterns': [r'what (?:was|is) the (?:median |average )?(?:ed|emergency department|er) length of stay (?:in|for) ' + YEAR, r'how long did (?:patients|people) (?:stay|spend) in the (?:ed|emergency department|er) (?:in|during) ' + YEAR]},
    'ed_boarding': {
        'title': 'ED boarding in one year: patients admitted from the ED (by arrival year), those with a decision-to-admit time, the median and mean minutes from the decision to admit to leaving the ED, and how many boarded over 4 hours',
        'params': {'year': {'type': 'year'}},
        'sql': "WITH v AS (SELECT * FROM hospital_visit WHERE has_ed = 1 AND has_inpatient = 1 AND substr(COALESCE(ed_arrival, start_date), 1, 4) = :year), "
               "r AS (SELECT boarding_minutes, ROW_NUMBER() OVER (ORDER BY boarding_minutes) AS rn, COUNT(*) OVER () AS n FROM v WHERE boarding_minutes IS NOT NULL) "
               "SELECT COUNT(*) AS admitted_from_ed, SUM(boarding_minutes IS NOT NULL) AS with_decision_time, "
               "(SELECT ROUND(AVG(boarding_minutes), 1) FROM r WHERE rn IN ((n + 1) / 2, (n + 2) / 2)) AS median_boarding_minutes, "
               "ROUND(AVG(boarding_minutes), 1) AS mean_boarding_minutes, SUM(ecat_boarding_over_4h) AS boarded_over_4_hours, :year AS year FROM v",
        'grain': ['year'], 'nullable': ('median_boarding_minutes', 'mean_boarding_minutes'),
        'patterns': [r'what (?:was|is) (?:the )?(?:median |average )?(?:ed |emergency department )?boarding time (?:in|for) ' + YEAR, r'how (?:long|many hours) did (?:admitted )?patients board in the (?:ed|emergency department) (?:in|during) ' + YEAR]},
    'ed_timeliness_thresholds': {
        'title': 'The ED timeliness eCQM (Emergency Care Access and Timeliness) thresholds the data can evaluate, for ED visits arriving in one year: admitted patients evaluable for boarding and those boarding over 4 hours; discharged patients evaluable for length of stay and those staying over 8 hours. Time to a treatment space and leaving before evaluation are not recorded and are not computed',
        'params': {'year': {'type': 'year'}},
        'sql': "SELECT COUNT(*) AS ed_visits, SUM(ecat_boarding_over_4h IS NOT NULL) AS admitted_evaluable_for_boarding, SUM(ecat_boarding_over_4h) AS boarded_over_4_hours, "
               "SUM(ecat_discharged_over_8h IS NOT NULL) AS discharged_evaluable_for_length_of_stay, SUM(ecat_discharged_over_8h) AS discharged_stayed_over_8_hours, :year AS year "
               "FROM hospital_visit WHERE has_ed = 1 AND substr(COALESCE(ed_arrival, start_date), 1, 4) = :year",
        'grain': ['year'],
        'patterns': [r'how did we do on the (?:ed|emergency) (?:timeliness|access and timeliness) (?:measure|ecqm)s? (?:in|for) ' + YEAR, r'how many ed visits failed the (?:ecat|ed timeliness) thresholds? (?:in|for) ' + YEAR]},
    'ed_arrivals_by_hour': {
        'title': 'ED arrivals by hour of the day in one year, from minute-level arrival times',
        'params': {'year': {'type': 'year'}},
        'sql': "SELECT CAST(substr(ed_arrival, 12, 2) AS INTEGER) AS arrival_hour, COUNT(*) AS arrivals FROM hospital_visit WHERE has_ed = 1 AND time_precision = 'minute' "
               "AND substr(COALESCE(ed_arrival, start_date), 1, 4) = :year GROUP BY 1 ORDER BY 1",
        'grain': ['arrival_hour'],
        'patterns': [r'(?:what|which) (?:hours?|times? of (?:the )?day) (?:do|did) (?:patients|people) (?:arrive|come) (?:in|to) the (?:ed|emergency department|er) (?:in|during) ' + YEAR, r'(?:ed|emergency department) arrivals by hour (?:in|for) ' + YEAR]},
    'discharges_before_noon': {
        'title': 'Inpatient discharges before noon in one year: discharges with a recorded discharge time (by discharge year), how many left before 12:00, and the share',
        'params': {'year': {'type': 'year'}},
        'sql': "SELECT COUNT(*) AS discharges_with_time, SUM(CAST(substr(discharge_time, 12, 2) AS INTEGER) < 12) AS before_noon, "
               "ROUND(1.0 * SUM(CAST(substr(discharge_time, 12, 2) AS INTEGER) < 12) / COUNT(*), 4) AS share_before_noon, :year AS year "
               "FROM hospital_visit WHERE has_inpatient = 1 AND discharge_time IS NOT NULL AND substr(discharge_time, 1, 4) = :year",
        'grain': ['year'],
        'patterns': [r'what (?:share|percent(?:age)?|fraction) of (?:inpatient )?discharges (?:happened|were|occurred) before noon (?:in|during) ' + YEAR, r'how many (?:inpatient )?discharges (?:were|happened) before noon (?:in|during) ' + YEAR]},
    'ed_admission_rate': {
        'title': 'ED visits arriving in one year and what happened next: discharged, placed in observation, admitted, and the share admitted',
        'params': {'year': {'type': 'year'}},
        'sql': "SELECT COUNT(*) AS ed_visits, SUM(ed_outcome = 'discharged') AS discharged, SUM(ed_outcome = 'observation') AS observation, SUM(ed_outcome = 'admitted') AS admitted, "
               "ROUND(1.0 * SUM(ed_outcome = 'admitted') / COUNT(*), 4) AS admission_rate, :year AS year FROM hospital_visit WHERE has_ed = 1 AND substr(COALESCE(ed_arrival, start_date), 1, 4) = :year",
        'grain': ['year'],
        'patterns': [r'what (?:was|is) the (?:ed|emergency department) admission rate (?:in|for) ' + YEAR, r'what share of (?:ed|emergency department) visits (?:were|ended in an) admi(?:tted|ssion) (?:in|during) ' + YEAR]},
    'sepsis_hospitalizations': _COHORT_OUTCOMES('is_sepsis', 'sepsis (principal diagnosis A40, A41 or R65.2)', r'sepsis'),
    'heart_failure_hospitalizations': _COHORT_OUTCOMES('is_heart_failure', 'heart failure (principal diagnosis I50)', r'heart failure|hf'),
    'in_hospital_mortality': {
        'title': 'In-hospital mortality in one year: inpatient hospital visits discharged that year, patients who died in hospital, and the rate',
        'params': {'year': {'type': 'year'}},
        'sql': "SELECT COUNT(*) AS inpatient_visits, SUM(died_in_hospital) AS died_in_hospital, ROUND(1.0 * SUM(died_in_hospital) / COUNT(*), 4) AS mortality_rate, :year AS year "
               "FROM hospital_visit WHERE has_inpatient = 1 AND substr(end_date, 1, 4) = :year",
        'grain': ['year'],
        'patterns': [r'what (?:was|is) (?:the |our )?in[- ]hospital mortality(?: rate)? (?:in|for) ' + YEAR, r'how many (?:inpatients|patients) died in (?:the )?hospital (?:in|during) ' + YEAR]},
    # ---- hospital harm eCQMs (2026-11-16), to the CMS 2026 specifications (ecqi.healthit.gov/ecqm/hosp-inpt/2026/...), over an EMR's
    # medication administration record, timed results, location history and diagnoses with present-on-admission (fhir_import.py).
    # Inpatient encounters of patients 18 or older, ending in the year; the encounter includes ED time before admission.
    'harm_severe_hypoglycemia': {
        'title': 'Hospital Harm - Severe Hypoglycemia (CMS816v5) for inpatient encounters ending in one year: encounters with a hypoglycemic medication (insulin or a sulfonylurea) administered, encounters with a glucose under 40 mg/dL within 24 hours after one (not counted when a repeat glucose over 80 mg/dL follows within 5 minutes), and the rate',
        'params': {'year': {'type': 'year'}},
        'sql': _HARM_ENC + ", den AS (SELECT DISTINCT e.* FROM enc e JOIN medication_administration m ON m.encounter_id = e.eid AND m.drug_class IN ('insulin', 'sulfonylurea', 'meglitinide')), "
               "harm AS (SELECT DISTINCT d.eid FROM den d JOIN measurement g ON g.patient_id = d.patient_id AND g.concept = 'glucose' AND g.value_canonical < 40 "
               "AND g.event_time BETWEEN d.t0 AND d.t1 WHERE EXISTS (SELECT 1 FROM medication_administration m WHERE m.encounter_id = d.eid "
               "AND m.drug_class IN ('insulin', 'sulfonylurea', 'meglitinide') AND m.administered_at <= g.event_time AND julianday(g.event_time) - julianday(m.administered_at) <= 1) "
               "AND NOT EXISTS (SELECT 1 FROM measurement r WHERE r.patient_id = g.patient_id AND r.concept = 'glucose' AND r.value_canonical > 80 AND r.event_time > g.event_time "
               "AND (julianday(r.event_time) - julianday(g.event_time)) * 1440 <= 5)) "
               "SELECT (SELECT COUNT(*) FROM den) AS encounters_with_hypoglycemic_medication, (SELECT COUNT(*) FROM harm) AS encounters_with_severe_hypoglycemia, "
               "ROUND(1.0 * (SELECT COUNT(*) FROM harm) / NULLIF((SELECT COUNT(*) FROM den), 0), 4) AS rate, :year AS year",
        'grain': ['year'], 'nullable': ('rate',),
        'patterns': [r'what (?:was|is) (?:our |the )?(?:severe )?hypoglycemia (?:harm )?(?:rate|measure)(?: \\(cms816\\))? (?:in|for) ' + YEAR,
                     r'how many (?:inpatient )?encounters had severe hypoglycemia (?:in|during) ' + YEAR]},
    'harm_opioid_adverse_events': {
        'title': 'Hospital Harm - Opioid-Related Adverse Events (CMS819v4) for inpatient encounters ending in one year: encounters with an opioid administered outside the operating room, encounters with a non-enteral opioid antagonist (naloxone, nalmefene) given outside the operating room within 12 hours after an opioid, and the rate',
        'params': {'year': {'type': 'year'}},
        'sql': _HARM_ENC + ", den AS (SELECT DISTINCT e.* FROM enc e JOIN medication_administration m ON m.encounter_id = e.eid AND m.drug_class = 'opioid' AND COALESCE(m.location_type, '') <> 'OR'), "
               "harm AS (SELECT DISTINCT d.eid FROM den d JOIN medication_administration a ON a.encounter_id = d.eid AND a.drug_class = 'opioid_antagonist' AND a.enteral = 0 "
               "AND COALESCE(a.location_type, '') <> 'OR' WHERE EXISTS (SELECT 1 FROM medication_administration o WHERE o.encounter_id = d.eid AND o.drug_class = 'opioid' "
               "AND COALESCE(o.location_type, '') <> 'OR' AND o.administered_at <= a.administered_at AND (julianday(a.administered_at) - julianday(o.administered_at)) * 24 <= 12)) "
               "SELECT (SELECT COUNT(*) FROM den) AS encounters_with_opioid_outside_or, (SELECT COUNT(*) FROM harm) AS encounters_with_antagonist_rescue, "
               "ROUND(1.0 * (SELECT COUNT(*) FROM harm) / NULLIF((SELECT COUNT(*) FROM den), 0), 4) AS rate, :year AS year",
        'grain': ['year'], 'nullable': ('rate',),
        'patterns': [r'what (?:was|is) (?:our |the )?opioid[- ]related adverse events? (?:rate|measure)(?: \\(cms819\\))? (?:in|for) ' + YEAR,
                     r'how many (?:inpatient )?encounters had (?:an )?opioid[- ]related adverse events? (?:in|during) ' + YEAR, r'how many naloxone rescues (?:were there |did we have )?(?:in|during) ' + YEAR]},
    'harm_acute_kidney_injury': {
        'title': 'Hospital Harm - Acute Kidney Injury (CMS832v3, core logic) for inpatient encounters ending in one year: encounters of 48 hours or more with two or more creatinine results in the first 48 hours and one after, not rising 0.3 mg/dL or more from the index value in the first 48 hours; and those with a creatinine after 48 hours at least twice the lowest earlier value of the encounter and above the sex-specific normal (female 1.02, male 1.18 mg/dL), stage 2 or greater. The specification\'s eGFR, present-on-admission condition, dialysis and device exclusions and its risk adjustment are not applied',
        'params': {'year': {'type': 'year'}},
        'sql': _HARM_ENC + ", cr AS (SELECT e.eid, e.sex, g.event_time AS t, g.value_canonical AS v, (julianday(g.event_time) - julianday(e.t0)) * 24 AS h FROM enc e "
               "JOIN measurement g ON g.patient_id = e.patient_id AND g.concept = 'creatinine' AND g.event_time BETWEEN e.t0 AND e.t1 WHERE (julianday(e.t1) - julianday(e.t0)) * 24 >= 48), "
               "ix AS (SELECT eid, COALESCE(MIN(CASE WHEN h <= 24 THEN v END), (SELECT c2.v FROM cr c2 WHERE c2.eid = cr.eid AND c2.h <= 48 ORDER BY c2.t LIMIT 1)) AS idx, "
               "SUM(h <= 48) AS early, SUM(h > 48) AS late, MAX(CASE WHEN h <= 48 THEN v END) AS early_max FROM cr GROUP BY eid), "
               "den AS (SELECT eid FROM ix WHERE early >= 2 AND late >= 1 AND early_max - idx < 0.3), "
               "harm AS (SELECT DISTINCT c.eid FROM cr c JOIN den USING (eid) WHERE c.h > 48 AND c.v > CASE c.sex WHEN 'F' THEN 1.02 ELSE 1.18 END "
               "AND c.v >= 2 * (SELECT MIN(c2.v) FROM cr c2 WHERE c2.eid = c.eid AND c2.t < c.t)) "
               "SELECT (SELECT COUNT(*) FROM den) AS eligible_encounters, (SELECT COUNT(*) FROM harm) AS encounters_with_stage_2_aki, "
               "ROUND(1.0 * (SELECT COUNT(*) FROM harm) / NULLIF((SELECT COUNT(*) FROM den), 0), 4) AS rate, :year AS year",
        'grain': ['year'], 'nullable': ('rate',),
        'patterns': [r'what (?:was|is) (?:our |the )?(?:hospital[- ]acquired )?(?:acute kidney injury|aki) (?:rate|measure)(?: \\(cms832\\))? (?:in|for) ' + YEAR,
                     r'how many (?:inpatient )?encounters had (?:hospital[- ]acquired )?(?:acute kidney injury|aki) (?:in|during) ' + YEAR]},
    'harm_pressure_injury': {
        'title': 'Hospital Harm - Pressure Injury, by diagnosis (CMS826 intent) for inpatient encounters ending in one year: adult inpatient encounters, those with a stage 2, 3 or 4 pressure injury diagnosis not present on admission, and the rate',
        'params': {'year': {'type': 'year'}},
        'sql': _HARM_ENC + ", harm AS (SELECT DISTINCT e.eid FROM enc e JOIN encounter_diagnosis d ON d.encounter_id = e.eid AND d.icd10 LIKE 'L89%' "
               "AND substr(d.icd10, -1) IN ('2', '3', '4') AND d.poa = 'N') "
               "SELECT (SELECT COUNT(*) FROM enc) AS inpatient_encounters, (SELECT COUNT(*) FROM harm) AS encounters_with_new_pressure_injury, "
               "ROUND(1.0 * (SELECT COUNT(*) FROM harm) / NULLIF((SELECT COUNT(*) FROM enc), 0), 4) AS rate, :year AS year",
        'grain': ['year'], 'nullable': ('rate',),
        'patterns': [r'what (?:was|is) (?:our |the )?(?:hospital[- ]acquired )?pressure injur(?:y|ies) (?:rate|measure) (?:in|for) ' + YEAR,
                     r'how many (?:patients|encounters) (?:had|developed) (?:a )?(?:hospital[- ]acquired )?pressure injur(?:y|ies) (?:in|during) ' + YEAR]},
    'harm_falls_with_injury': {
        'title': 'Hospital Harm - Falls with Injury, by diagnosis (CMS1017 intent) for inpatient encounters ending in one year: adult inpatient encounters, those with a fall (W00-W19) and an injury diagnosis both not present on admission, and the rate',
        'params': {'year': {'type': 'year'}},
        'sql': _HARM_ENC + ", harm AS (SELECT DISTINCT e.eid FROM enc e JOIN encounter_diagnosis f ON f.encounter_id = e.eid AND f.icd10 GLOB 'W[01][0-9]*' AND f.poa = 'N' "
               "JOIN encounter_diagnosis i ON i.encounter_id = e.eid AND (i.icd10 LIKE 'S%' OR i.icd10 LIKE 'T0%' OR i.icd10 LIKE 'T1%') AND i.poa = 'N') "
               "SELECT (SELECT COUNT(*) FROM enc) AS inpatient_encounters, (SELECT COUNT(*) FROM harm) AS encounters_with_fall_with_injury, "
               "ROUND(1.0 * (SELECT COUNT(*) FROM harm) / NULLIF((SELECT COUNT(*) FROM enc), 0), 4) AS rate, :year AS year",
        'grain': ['year'], 'nullable': ('rate',),
        'patterns': [r'what (?:was|is) (?:our |the )?(?:inpatient )?falls? with injury (?:rate|measure) (?:in|for) ' + YEAR,
                     r'how many (?:inpatient )?falls with injury (?:were there |did we have )?(?:in|during) ' + YEAR]},
    'harm_severe_hyperglycemia': {
        'title': 'Hospital Harm - Severe Hyperglycemia, by day (CMS871v5 core logic) for inpatient encounters ending in one year with diabetes, a hypoglycemic medication or a glucose of 200 mg/dL or more: eligible hospital days (24-hour periods from the start, days 2 to 10, complete days only), days with a glucose over 300 mg/dL, and the rate. The no-result-after-two-high-days rule and the exclusions are not applied',
        'params': {'year': {'type': 'year'}},
        'sql': _HARM_ENC + ", den AS (SELECT e.* FROM enc e WHERE EXISTS (SELECT 1 FROM condition c WHERE c.patient_id = e.patient_id AND (c.icd10 LIKE 'E10%' OR c.icd10 LIKE 'E11%' OR c.icd10 LIKE 'E13%')) "
               "OR EXISTS (SELECT 1 FROM medication_administration m WHERE m.encounter_id = e.eid AND m.drug_class IN ('insulin', 'sulfonylurea', 'meglitinide')) "
               "OR EXISTS (SELECT 1 FROM measurement g WHERE g.patient_id = e.patient_id AND g.concept = 'glucose' AND g.value_canonical >= 200 AND g.event_time BETWEEN e.t0 AND e.t1)), "
               "d(k) AS (VALUES (2), (3), (4), (5), (6), (7), (8), (9), (10)), "
               "days AS (SELECT den.eid, den.patient_id, d.k, strftime('%Y-%m-%dT%H:%M', den.t0, '+' || ((d.k - 1) * 24) || ' hours') AS s, strftime('%Y-%m-%dT%H:%M', den.t0, '+' || (d.k * 24) || ' hours') AS f "
               "FROM den JOIN d ON (julianday(den.t1) - julianday(den.t0)) >= d.k), "
               "ev AS (SELECT DISTINCT days.eid, days.k FROM days JOIN measurement g ON g.patient_id = days.patient_id AND g.concept = 'glucose' AND g.value_canonical > 300 "
               "AND g.event_time >= days.s AND g.event_time < days.f) "
               "SELECT (SELECT COUNT(*) FROM den) AS eligible_encounters, (SELECT COUNT(*) FROM days) AS eligible_days, (SELECT COUNT(*) FROM ev) AS hyperglycemic_days, "
               "ROUND(1.0 * (SELECT COUNT(*) FROM ev) / NULLIF((SELECT COUNT(*) FROM days), 0), 4) AS rate, :year AS year",
        'grain': ['year'], 'nullable': ('rate',),
        'patterns': [r'what (?:was|is) (?:our |the )?(?:severe )?hyperglycemia (?:harm )?(?:rate|measure)(?: \\(cms871\\))? (?:in|for) ' + YEAR]},
    'attributed_panel_by_practice': {
        'title': "Each attributed practice's panel in one year: members, member months, payer paid per member per month, inpatient admissions and emergency visits per 1,000 member-years (claims and events in the months the member was attributed to that practice)",
        'params': {'year': {'type': 'year'}},
        'sql': "WITH mm AS (SELECT patient_id, month, attribution_practice_id AS practice FROM member_month WHERE substr(month, 1, 4) = :year AND attribution_practice_id IS NOT NULL), "
               "paid AS (SELECT mm.practice, SUM(c.paid_cents) AS cents FROM payer_claim c JOIN mm ON mm.patient_id = c.patient_id AND mm.month = substr(c.service_from, 1, 7) "
               "WHERE c.counts_in_metrics = 1 GROUP BY 1), "
               "ev AS (SELECT mm.practice, SUM(u.kind = 'inpatient') AS admissions, SUM(u.kind = 'ed_visit') AS ed_visits FROM utilization_event u JOIN mm ON mm.patient_id = u.patient_id "
               "AND mm.month = substr(u.event_date, 1, 7) GROUP BY 1), "
               "p AS (SELECT practice, COUNT(DISTINCT patient_id) AS members, COUNT(*) AS member_months FROM mm GROUP BY 1) "
               "SELECT p.practice AS attribution_practice_id, p.members, p.member_months, ROUND(COALESCE(paid.cents, 0) / 100.0 / p.member_months, 2) AS paid_pmpm_dollars, "
               "ROUND(1000.0 * 12 * COALESCE(ev.admissions, 0) / p.member_months, 1) AS admissions_per_1000, ROUND(1000.0 * 12 * COALESCE(ev.ed_visits, 0) / p.member_months, 1) AS ed_visits_per_1000 "
               "FROM p LEFT JOIN paid ON paid.practice = p.practice LEFT JOIN ev ON ev.practice = p.practice ORDER BY p.member_months DESC, p.practice",
        'grain': ['attribution_practice_id'],
        'patterns': [r'(?:show|what is) (?:each|every) (?:attributed )?practice(?:\'s)? panel (?:in|for) ' + YEAR, r'how do (?:the )?attributed practices compare (?:in|for) ' + YEAR + r'(?: on cost and utili[sz]ation)?']},
    'high_cost_members': {
        'title': "The highest-cost members in one year: payer paid dollars on claims that count in metrics, with their attributed practice, chronic conditions on record, inpatient admissions and emergency visits that year",
        'params': {'year': {'type': 'year'}, 'n': {'type': 'int', 'min': 1, 'max': 500}},
        'sql': "WITH paid AS (SELECT patient_id, SUM(paid_cents) AS cents FROM payer_claim WHERE counts_in_metrics = 1 AND substr(service_from, 1, 4) = :year GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT :n) "
               "SELECT paid.patient_id, ROUND(paid.cents / 100.0, 2) AS paid_dollars, "
               "COALESCE((SELECT m.attribution_practice_id FROM member_month m WHERE m.patient_id = paid.patient_id AND substr(m.month, 1, 4) = :year ORDER BY m.month DESC LIMIT 1), 'not attributed') AS attribution_practice_id, "
               "(SELECT COUNT(DISTINCT concept) FROM condition c WHERE c.patient_id = paid.patient_id AND c.chronic IS NOT 0 AND c.concept IN (SELECT concept FROM condition WHERE chronic = 1) "
               "AND COALESCE(c.event_date, '') <= :year || '-12-31') AS chronic_conditions, "
               "(SELECT COUNT(*) FROM utilization_event u WHERE u.patient_id = paid.patient_id AND u.kind = 'inpatient' AND substr(u.event_date, 1, 4) = :year) AS admissions, "
               "(SELECT COUNT(*) FROM utilization_event u WHERE u.patient_id = paid.patient_id AND u.kind = 'ed_visit' AND substr(u.event_date, 1, 4) = :year) AS ed_visits "
               "FROM paid ORDER BY paid.cents DESC, paid.patient_id",
        'grain': ['patient_id'],
        'patterns': [r'who (?:were|are) the (?:top )?(?P<n>\d{1,3}) (?:highest[- ]cost|most expensive) members (?:in|for) ' + YEAR, r'list the (?:top )?(?P<n>\d{1,3}) (?:highest[- ]cost|most expensive) members (?:in|for) ' + YEAR]},
    'care_gaps_summary': {
        'title': "Measure-style care gaps in one year among members enrolled that year (simplified, not certified measure results): diabetes with no HbA1c in the year or the latest above 9 (ages 18 to 75); coronary disease or heart attack with no statin fill in the year (ages 21 to 75); women 52 to 74 with no screening mammogram from 1 October two years earlier to year end; Medicare members with no annual wellness visit in the year",
        'params': {'year': {'type': 'year'}},
        'sql': "WITH " + _CARE_GAPS + " SELECT :year AS year, measure, COUNT(*) AS eligible, SUM(gap = 0) AS met, SUM(gap) AS gaps, ROUND(1.0 * SUM(gap = 0) / COUNT(*), 4) AS rate_met FROM g GROUP BY measure ORDER BY measure",
        'grain': ['measure'],
        'patterns': [r'what are (?:the |our )?care gaps (?:in|for) ' + YEAR, r'how are we doing on quality measures (?:in|for) ' + YEAR, r'summari[sz]e (?:the )?care gaps (?:in|for) ' + YEAR]},
    'care_gaps_by_practice': {
        'title': "Measure-style care gaps in one year by attributed practice (same simplified rules as the care-gap summary): eligible members, gaps and rate met for each measure and practice",
        'params': {'year': {'type': 'year'}},
        'sql': "WITH " + _CARE_GAPS + " SELECT practice AS attribution_practice_id, measure, COUNT(*) AS eligible, SUM(gap) AS gaps, ROUND(1.0 * SUM(gap = 0) / COUNT(*), 4) AS rate_met FROM g "
               "GROUP BY practice, measure ORDER BY measure, gaps DESC, practice",
        'grain': ['attribution_practice_id', 'measure'],
        'patterns': [r'(?:show )?care gaps by (?:attributed )?practice (?:in|for) ' + YEAR, r'which practices have the most care gaps (?:in|for) ' + YEAR]},
    'care_gap_list': {
        'title': "The members with an open care gap in one year for one measure (diabetes_a1c, statin_cardiovascular, breast_cancer_screening or annual_wellness_visit), one row each with their attributed practice and what is missing: the worklist behind the care-gap summary",
        'params': {'year': {'type': 'year'}, 'measure': {'type': 'enum', 'values': ['diabetes_a1c', 'statin_cardiovascular', 'breast_cancer_screening', 'annual_wellness_visit']}},
        'sql': "WITH " + _CARE_GAPS + " SELECT patient_id, practice AS attribution_practice_id, detail AS what_is_missing FROM g WHERE gap = 1 AND measure = :measure ORDER BY practice, patient_id",
        'grain': ['patient_id'],
        'empty': 'No member has an open gap for that measure in that year',
        'patterns': [r'(?:list|show|who has) (?:the )?(?:open )?(?P<measure>diabetes_a1c|statin_cardiovascular|breast_cancer_screening|annual_wellness_visit) gaps? (?:in|for) ' + YEAR]},
    'stays_discharged_each_once': {
        'title': "Inpatient hospital stays discharged in one year, each stay counted once (rows that repeat, overlap or continue one stay are one stay): how many, and the average length of stay in days (discharge date minus admission date)",
        'params': {'year': {'type': 'year'}},
        'sql': "WITH " + _STAYS + "d AS (SELECT admit_date, discharge_date FROM st WHERE discharge_date IS NOT NULL AND substr(discharge_date, 1, 4) = :year) "
               "SELECT :year AS year, COUNT(*) AS stays_discharged, ROUND(AVG(julianday(discharge_date) - julianday(admit_date)), 2) AS average_length_of_stay_days FROM d",
        'grain': ['year'],
        'patterns': [r'how many (?:inpatient )?(?:hospital )?stays were discharged (?:in|during) ' + YEAR + r'(?:,? counting each (?:hospital )?stay once)?',
                     r'what was the average length of stay (?:in days )?for (?:inpatient )?(?:hospital )?stays discharged (?:in|during) ' + YEAR + r'(?:,? counting each (?:hospital )?stay once)?']},
    # Added 2026-11-16 after proof_v7: a plain count of readmissions or admissions had no recipe of its own, so a summary recipe
    # or the inpatient-event count answered it. Both read stay_episode, the governed merge of stay rows.
    'readmissions_in_year': {
        'title': '30-day readmissions that began in one year: inpatient hospital stays (each stay counted once) admitted that year 1 to 30 days after an earlier inpatient discharge',
        'params': {'year': {'type': 'year'}},
        'sql': "SELECT COUNT(*) AS readmissions FROM stay_episode WHERE is_readmission = 1 AND substr(admit_date, 1, 4) = :year",
        'patterns': [r'how many (?:30[- ]day )?readmissions (?:were there|happened|began|occurred|did we have) (?:in|during) ' + YEAR + r'(?:,? counting each (?:hospital )?stay once)?']},
    'stays_admitted_in_year': {
        'title': 'Inpatient hospital stays admitted in one year, each stay counted once (rows that repeat, overlap or continue one stay are one stay)',
        'params': {'year': {'type': 'year'}},
        'sql': "SELECT COUNT(*) AS stays_admitted FROM stay_episode WHERE substr(admit_date, 1, 4) = :year",
        'patterns': [r'how many (?:inpatient |hospital )+(?:admissions|stays) (?:were there|happened|began|started|did we have) (?:in|during) ' + YEAR + r'(?:,? (?:each|counting each) (?:hospital )?stay (?:counted )?once)?']},
    'readmission_labs': {
        'title': "For one patient, lab and vital results by period around the admission on a given date: the stay before it, between the stays, and the readmission (count, lowest, highest, last date)",
        'params': {'patient_id': {'type': 'patient'}, 'readmit_date': {'type': 'date'}},
        'sql': _READMIT_CTE + ", m AS (SELECT x.concept, x.value_canonical, x.event_date, CASE "
               "WHEN x.event_date >= w.readmit_admit AND x.event_date <= date(COALESCE(w.readmit_discharge, w.readmit_admit), '+1 day') THEN 'readmission' "
               "WHEN x.event_date >= w.index_admit AND x.event_date <= w.index_discharge THEN 'stay before the readmission' "
               "WHEN x.event_date > w.index_discharge AND x.event_date < w.readmit_admit THEN 'between the two stays' END AS period "
               "FROM measurement x, w WHERE x.patient_id = :patient_id AND x.concept IS NOT NULL AND w.readmit_admit IS NOT NULL) "
               "SELECT period, concept, COUNT(*) AS results, MIN(value_canonical) AS lowest, MAX(value_canonical) AS highest, MAX(event_date) AS last_date FROM m WHERE period IS NOT NULL GROUP BY 1, 2 "
               "UNION ALL SELECT 'readmission', '(any lab or vital)', COUNT(*), NULL, NULL, COALESCE(MAX(event_date), '') FROM m WHERE period = 'readmission' ORDER BY 1, 2",
        'grain': ['period', 'concept'], 'nullable': ('lowest', 'highest'),
        'patterns': [r"what lab and vital results are on record for patient (?P<patient_id>[a-z0-9-]+) around the admission on " + DATE]},
    # --- every readmission in a year: the committee view. A readmission is an inpatient stay beginning 1 to 30 days after an
    #     earlier inpatient discharge; a stay recorded twice on the same day is not one. ---
    'readmission_review_summary': {
        'title': "Readmissions in one year (an inpatient stay beginning 1 to 30 days after an earlier inpatient discharge): how many, and how many had an outpatient visit within 7 days of the prior discharge, no contact at all between the stays, came back within 7 days, had two or more prior admissions in 12 months, or a positive social-need screen",
        'params': {'year': {'type': 'year'}},
        'sql': _READMIT_PAIRS + ", f AS (SELECT p.*, "
               "EXISTS (SELECT 1 FROM visit v WHERE v.patient_id = p.patient_id AND v.event_date > p.index_discharge AND v.event_date <= date(p.index_discharge, '+7 day') "
               "AND v.event_date < p.readmit_admit AND v.type NOT IN ('inpatient', 'emergency', 'observation', 'telephone', 'orders_only')) AS visit7, "
               "EXISTS (SELECT 1 FROM visit v WHERE v.patient_id = p.patient_id AND v.event_date > p.index_discharge AND v.event_date < p.readmit_admit "
               "AND v.type NOT IN ('inpatient', 'emergency', 'observation', 'orders_only')) AS any_contact, "
               "(SELECT COUNT(DISTINCT s.admit_date) FROM st s WHERE s.patient_id = p.patient_id AND s.type = 'inpatient' AND s.admit_date < p.readmit_admit "
               "AND s.admit_date >= date(p.readmit_admit, '-365 day')) AS prior12, "
               "EXISTS (SELECT 1 FROM social_need n WHERE n.patient_id = p.patient_id AND n.positive = 1 AND n.event_date <= p.readmit_admit) AS social, "
               "CAST(julianday(p.readmit_admit) - julianday(p.index_discharge) AS INTEGER) AS days FROM pairs p) "
               "SELECT 'readmissions' AS finding, COUNT(*) AS readmissions, 1.0 AS share FROM f "
               "UNION ALL SELECT 'patients readmitted', COUNT(DISTINCT patient_id), NULL FROM f "
               "UNION ALL SELECT 'outpatient visit within 7 days of the prior discharge', SUM(visit7), ROUND(1.0 * SUM(visit7) / COUNT(*), 4) FROM f "
               "UNION ALL SELECT 'no outpatient visit within 7 days', SUM(1 - visit7), ROUND(1.0 * SUM(1 - visit7) / COUNT(*), 4) FROM f "
               "UNION ALL SELECT 'no visit or telephone contact at all between the stays', SUM(1 - any_contact), ROUND(1.0 * SUM(1 - any_contact) / COUNT(*), 4) FROM f "
               "UNION ALL SELECT 'readmitted within 7 days of discharge', SUM(days <= 7), ROUND(1.0 * SUM(days <= 7) / COUNT(*), 4) FROM f "
               "UNION ALL SELECT 'two or more inpatient admissions in the prior 12 months', SUM(prior12 >= 2), ROUND(1.0 * SUM(prior12 >= 2) / COUNT(*), 4) FROM f "
               "UNION ALL SELECT 'a positive social-need screen on record', SUM(social), ROUND(1.0 * SUM(social) / COUNT(*), 4) FROM f",
        'patterns': [r'summari[sz]e (?:the |our )?readmissions (?:in|for) ' + YEAR, r'what do (?:the |our )?readmissions (?:in|for) ' + YEAR + r' have in common']},
    'readmission_documented_patterns': {
        'title': "What the charts state across every readmission in one year: how many have a stated reason, whether it is the same problem as the stay before, whether the prior discharge summary gave a follow-up instruction and whether a visit followed, and the most common stated reasons (every document around each readmission is read by code)",
        'params': {'year': {'type': 'year'}},
        'sql': _READMIT_DOCS,
        'read': {'statement': 'The document states why the patient was admitted to hospital.', 'mode': 'readmission_patterns'},
        'columns': ['finding', 'readmissions', 'share'],
        'patterns': [r'what do the charts say about (?:the |our )?readmissions (?:in|for) ' + YEAR, r'why were patients readmitted (?:in|during) ' + YEAR,
                     r'what reasons do the charts give for (?:the |our )?readmissions (?:in|for) ' + YEAR]},
    'readmission_case_list': {
        'title': "Every readmission in one year, one row each: the reason its chart states, the problem group, whether it is the same problem as the stay before, the follow-up instruction given and whether a visit followed within 7 days (documents read by code)",
        'params': {'year': {'type': 'year'}},
        'sql': _READMIT_DOCS,
        'read': {'statement': 'The document states why the patient was admitted to hospital.', 'mode': 'readmission_cases'},
        'columns': ['patient_id', 'prior_discharge_date', 'readmission_date', 'days_between', 'stated_reason', 'problem_group', 'compared_with_prior_stay',
                    'follow_up_instruction', 'outpatient_visit_within_7_days'],
        'patterns': [r'list (?:the |every |all )?readmissions (?:in|for) ' + YEAR + r'(?: with what (?:the|their) charts? (?:state|say)s?)?', r'show (?:me )?(?:the |every |all )?readmissions (?:in|for) ' + YEAR + r' (?:one by one|case by case)']},
    'readmissions_instruction_no_visit': {
        'title': "Readmissions in one year where the prior discharge summary gave a follow-up instruction and no outpatient visit followed within 7 days, one row each with the instruction quoted",
        'params': {'year': {'type': 'year'}},
        'sql': _READMIT_DOCS,
        'read': {'statement': 'The document states why the patient was admitted to hospital.', 'mode': 'readmission_cases', 'only': 'instruction_no_visit'},
        'columns': ['patient_id', 'prior_discharge_date', 'readmission_date', 'days_between', 'stated_reason', 'problem_group', 'compared_with_prior_stay',
                    'follow_up_instruction', 'outpatient_visit_within_7_days'],
        'patterns': [r'which readmissions (?:in|for) ' + YEAR + r' had a follow[- ]up instruction (?:but|and) no (?:outpatient )?visit(?: within 7 days)?']},
    'readmissions_same_problem': {
        'title': "Readmissions in one year whose stated reason is in the same problem group as the stay before, one row each",
        'params': {'year': {'type': 'year'}},
        'sql': _READMIT_DOCS,
        'read': {'statement': 'The document states why the patient was admitted to hospital.', 'mode': 'readmission_cases', 'only': 'same_problem'},
        'columns': ['patient_id', 'prior_discharge_date', 'readmission_date', 'days_between', 'stated_reason', 'problem_group', 'compared_with_prior_stay',
                    'follow_up_instruction', 'outpatient_visit_within_7_days'],
        'patterns': [r'which readmissions (?:in|for) ' + YEAR + r' were for the same problem as the (?:stay|admission) before']},
    'readmissions_no_stated_reason': {
        'title': "Readmissions in one year for which no document states why the patient was admitted, one row each",
        'params': {'year': {'type': 'year'}},
        'sql': _READMIT_DOCS,
        'read': {'statement': 'The document states why the patient was admitted to hospital.', 'mode': 'readmission_cases', 'only': 'no_stated_reason'},
        'columns': ['patient_id', 'prior_discharge_date', 'readmission_date', 'days_between', 'stated_reason', 'problem_group', 'compared_with_prior_stay',
                    'follow_up_instruction', 'outpatient_visit_within_7_days'],
        'patterns': [r'which readmissions (?:in|for) ' + YEAR + r' have no (?:stated|documented) reason']},
    'readmission_drivers_summary': {
        'title': "What else is on record that drives a return, across every readmission in one year: advanced illness, social need, an emergency note saying the workup was unremarkable and the patient was admitted, discharge to a nursing or rehabilitation facility, and whether the patient could manage at home (markers on record, counted by code; how each is marked is stated beside it)",
        'params': {'year': {'type': 'year'}},
        'sql': _READMIT_DOCS,
        'read': {'statement': 'The record carries a marker of what drove the return.', 'mode': 'readmission_drivers'},
        'columns': ['finding', 'readmissions', 'share', 'how_it_is_marked'],
        'patterns': [r'what (?:is driving|drives|drove) (?:the |our )?readmissions (?:in|for) ' + YEAR, r'why are patients (?:really )?coming back (?:in|during) ' + YEAR]},
    'readmission_driver_list': {
        'title': "Every readmission in one year, one row each, with where the stay before discharged the patient to and which of five drivers the record marks: advanced illness, social need, emergency department threshold, sent back from a facility, self-care at home",
        'params': {'year': {'type': 'year'}},
        'sql': _READMIT_DOCS,
        'read': {'statement': 'The record carries a marker of what drove the return.', 'mode': 'readmission_driver_cases'},
        'columns': ['patient_id', 'prior_discharge_date', 'readmission_date', 'prior_discharge_to', 'advanced_illness', 'social_need', 'emergency_department_threshold', 'sent_back_from_a_facility', 'self_care_at_home'],
        'patterns': [r'list (?:the |every |all )?readmissions (?:in|for) ' + YEAR + r' by (?:driver|what drove them)']},
    'readmission_documented_barriers': {
        'title': "What the notes written between discharge and readmission say got in the way, across every readmission in one year: a missed visit, an unconfirmed medication list, cost or supply, transport, a refusal, a side effect, a lab limit (each note is read; one example quoted per kind)",
        'params': {'year': {'type': 'year'}},
        'sql': _READMIT_DOCS,
        'read': {'statement': 'The sentence describes something that got in the way of care after discharge.', 'mode': 'readmission_barriers'},
        'columns': ['finding', 'readmissions', 'share', 'example_from_a_note'],
        'patterns': [r'what do the notes say got in the way before (?:the |our )?readmissions (?:in|for) ' + YEAR, r'what barriers do the notes document before (?:the |our )?readmissions (?:in|for) ' + YEAR]},
    'readmission_barriers_summary': {
        'title': "What is on record before each readmission in one year that could have got in the way: a missed or cancelled appointment, no appointment at all, no pharmacy fill, a documented medication barrier in the prior 90 days, a positive social-need screen",
        'params': {'year': {'type': 'year'}},
        'sql': _READMIT_PAIRS + ", f AS (SELECT p.*, "
               "EXISTS (SELECT 1 FROM appointment a WHERE a.patient_id = p.patient_id AND a.scheduled_date > p.index_discharge AND a.scheduled_date < p.readmit_admit AND a.final_status = 'no_show') AS no_show, "
               "EXISTS (SELECT 1 FROM appointment a WHERE a.patient_id = p.patient_id AND a.scheduled_date > p.index_discharge AND a.scheduled_date < p.readmit_admit AND a.final_status = 'cancelled') AS cancelled, "
               "NOT EXISTS (SELECT 1 FROM appointment a WHERE a.patient_id = p.patient_id AND a.scheduled_date > p.index_discharge AND a.scheduled_date < p.readmit_admit) AS no_appointment, "
               "NOT EXISTS (SELECT 1 FROM fill x WHERE x.patient_id = p.patient_id AND x.fill_date > p.index_discharge AND x.fill_date < p.readmit_admit) AS no_fill, "
               "EXISTS (SELECT 1 FROM therapy_barrier b WHERE b.patient_id = p.patient_id AND b.event_date <= p.readmit_admit AND b.event_date >= date(p.readmit_admit, '-90 day')) AS barrier, "
               "EXISTS (SELECT 1 FROM social_need n WHERE n.patient_id = p.patient_id AND n.positive = 1 AND n.event_date <= p.readmit_admit) AS social FROM pairs p) "
               "SELECT 'readmissions' AS on_record_before_the_readmission, COUNT(*) AS readmissions, 1.0 AS share FROM f "
               "UNION ALL SELECT 'no appointment scheduled between the stays', SUM(no_appointment), ROUND(1.0 * SUM(no_appointment) / COUNT(*), 4) FROM f "
               "UNION ALL SELECT 'a no-show appointment between the stays', SUM(no_show), ROUND(1.0 * SUM(no_show) / COUNT(*), 4) FROM f "
               "UNION ALL SELECT 'a cancelled appointment between the stays', SUM(cancelled), ROUND(1.0 * SUM(cancelled) / COUNT(*), 4) FROM f "
               "UNION ALL SELECT 'no pharmacy fill between the stays', SUM(no_fill), ROUND(1.0 * SUM(no_fill) / COUNT(*), 4) FROM f "
               "UNION ALL SELECT 'a documented medication barrier in the prior 90 days', SUM(barrier), ROUND(1.0 * SUM(barrier) / COUNT(*), 4) FROM f "
               "UNION ALL SELECT 'a positive social-need screen on record', SUM(social), ROUND(1.0 * SUM(social) / COUNT(*), 4) FROM f "
               "UNION ALL SELECT 'medication barrier: ' || b.barrier_type, COUNT(DISTINCT p.patient_id || p.readmit_admit), ROUND(1.0 * COUNT(DISTINCT p.patient_id || p.readmit_admit) / (SELECT COUNT(*) FROM pairs), 4) "
               "FROM pairs p JOIN therapy_barrier b ON b.patient_id = p.patient_id AND b.event_date <= p.readmit_admit AND b.event_date >= date(p.readmit_admit, '-90 day') GROUP BY b.barrier_type "
               "UNION ALL SELECT 'social need: ' || n.need, COUNT(DISTINCT p.patient_id || p.readmit_admit), ROUND(1.0 * COUNT(DISTINCT p.patient_id || p.readmit_admit) / (SELECT COUNT(*) FROM pairs), 4) "
               "FROM pairs p JOIN social_need n ON n.patient_id = p.patient_id AND n.positive = 1 AND n.event_date <= p.readmit_admit GROUP BY n.need",
        'patterns': [r'what got in the way before (?:the |our )?readmissions (?:in|for) ' + YEAR, r'what barriers are on record (?:for|before) (?:the |our )?readmissions (?:in|for) ' + YEAR]},
    'readmission_rate_each_stay_once': {
        'title': "30-day readmission rate for inpatient stays discharged in one year, counting each stay once (a stay recorded by two sources is one stay) and a readmission as an inpatient admission 1 to 30 days after discharge",
        'params': {'year': {'type': 'year'}},
        'sql': _STAY_ONCE + "SELECT COUNT(*) AS stays, SUM(readmitted) AS readmitted_within_30_days, ROUND(1.0 * SUM(readmitted) / COUNT(*), 4) AS rate FROM d",
        'patterns': [r'what was the 30[- ]day readmission rate (?:in|for) ' + YEAR + r' counting each stay once', r'what was the true 30[- ]day readmission rate (?:in|for) ' + YEAR]},
    'readmission_rate_by_condition': {
        'title': "30-day readmission rate by condition for inpatient stays discharged in one year, each stay counted once: stays, readmitted within 30 days and rate for patients with each condition",
        'params': {'year': {'type': 'year'}},
        'sql': _STAY_ONCE + "SELECT c.concept AS condition, COUNT(*) AS stays, SUM(d.readmitted) AS readmitted_within_30_days, ROUND(1.0 * SUM(d.readmitted) / COUNT(*), 4) AS rate "
               "FROM d JOIN concept_patient c ON c.patient_id = d.patient_id AND c.kind = 'condition' GROUP BY c.concept HAVING COUNT(*) >= 10 ORDER BY 2 DESC, 1",
        'grain': ['condition'],
        'patterns': [r'what was the 30[- ]day readmission rate by condition (?:in|for) ' + YEAR, r'which conditions had the highest readmission rates? (?:in|for) ' + YEAR]},
    'frequent_readmitters': {
        'title': "Patients with two or more readmissions in one year (an inpatient admission 1 to 30 days after an earlier inpatient discharge), with how many",
        'params': {'year': {'type': 'year'}},
        'sql': _READMIT_PAIRS + "SELECT patient_id, COUNT(*) AS readmissions, MIN(readmit_admit) AS first_readmission, MAX(readmit_admit) AS last_readmission FROM pairs "
               "GROUP BY patient_id HAVING COUNT(*) >= 2 ORDER BY 2 DESC, 1",
        'grain': ['patient_id'],
        'patterns': [r'which patients were readmitted (?:more than once|two or more times|repeatedly) (?:in|during) ' + YEAR, r'who are the frequent readmitters (?:in|for) ' + YEAR]},
    'readmissions_without_follow_up': {
        'title': "Readmissions in one year with no outpatient visit within 7 days of the prior discharge, one row per readmission (patient, prior discharge date, readmission date, days between)",
        'params': {'year': {'type': 'year'}},
        'sql': _READMIT_PAIRS + "SELECT p.patient_id, p.index_discharge AS prior_discharge_date, p.readmit_admit AS readmission_date, "
               "CAST(julianday(p.readmit_admit) - julianday(p.index_discharge) AS INTEGER) AS days_between FROM pairs p WHERE NOT EXISTS ("
               "SELECT 1 FROM visit v WHERE v.patient_id = p.patient_id AND v.event_date > p.index_discharge AND v.event_date <= date(p.index_discharge, '+7 day') "
               "AND v.event_date < p.readmit_admit AND v.type NOT IN ('inpatient', 'emergency', 'observation', 'telephone', 'orders_only')) ORDER BY 3, 1",
        'grain': ['patient_id', 'readmission_date'],
        'patterns': [r'which readmissions (?:in|for) ' + YEAR + r' had no (?:outpatient )?follow[- ]up visit within 7 days',
                     r'list (?:the )?readmissions (?:in|for) ' + YEAR + r' (?:with no|without) (?:outpatient )?follow[- ]up(?: visit)? within 7 days']},
    # ---- revenue cycle (2026-11-16), HFMA Claim Integrity Task Force denial metrics over the health system's own submitted claims
    # (claim_source 'medical_claims'), by the year of first adjudication. Payer-reported claims (payer_medical_claims) are not the
    # hospital's billing.
    'rc_initial_denial_rate': {
        'title': "Initial denial rate for claims first adjudicated in one year (HFMA): the health system's adjudicated claims, those denied at first adjudication, the rate by claims, billed dollars on both, and the rate by dollars",
        'params': {'year': {'type': 'year'}},
        'sql': "SELECT COUNT(*) AS claims_adjudicated, SUM(first_status = 'denied') AS initially_denied, ROUND(1.0 * SUM(first_status = 'denied') / COUNT(*), 4) AS initial_denial_rate, "
               "ROUND(SUM(billed_cents) / 100.0, 2) AS billed_dollars, ROUND(SUM(CASE WHEN first_status = 'denied' THEN billed_cents ELSE 0 END) / 100.0, 2) AS denied_billed_dollars, "
               "ROUND(1.0 * SUM(CASE WHEN first_status = 'denied' THEN billed_cents ELSE 0 END) / SUM(billed_cents), 4) AS initial_denial_rate_by_dollars, :year AS year "
               + _RC_CLAIMS,
        'grain': ['year'],
        'patterns': [r'what (?:was|is) (?:our |the )?(?:initial|first[- ]pass) denial rate (?:in|for) ' + YEAR, r'what share of (?:our )?claims (?:were|was) denied (?:at first|on first|initially)(?: adjudication)? (?:in|during) ' + YEAR]},
    'rc_final_denial_rate': {
        'title': "Final denial rate for claims first adjudicated in one year (HFMA): adjudicated claims, those still denied at their final status, and the rate by claims and by billed dollars",
        'params': {'year': {'type': 'year'}},
        'sql': "SELECT COUNT(*) AS claims_adjudicated, SUM(final_status = 'denied') AS finally_denied, ROUND(1.0 * SUM(final_status = 'denied') / COUNT(*), 4) AS final_denial_rate, "
               "ROUND(SUM(CASE WHEN final_status = 'denied' THEN billed_cents ELSE 0 END) / 100.0, 2) AS final_denied_billed_dollars, "
               "ROUND(1.0 * SUM(CASE WHEN final_status = 'denied' THEN billed_cents ELSE 0 END) / SUM(billed_cents), 4) AS final_denial_rate_by_dollars, :year AS year " + _RC_CLAIMS,
        'grain': ['year'],
        'patterns': [r'what (?:was|is) (?:our |the )?final denial rate (?:in|for) ' + YEAR, r'how many claims (?:were|stayed) (?:finally|permanently) denied (?:in|during) ' + YEAR]},
    'rc_denial_overturn_rate': {
        'title': "Denial overturn rate for claims first adjudicated in one year (HFMA): claims denied at first adjudication, those later paid, and the share overturned",
        'params': {'year': {'type': 'year'}},
        'sql': "SELECT SUM(first_status = 'denied') AS initially_denied, SUM(first_status = 'denied' AND final_status = 'paid') AS overturned, "
               "ROUND(1.0 * SUM(first_status = 'denied' AND final_status = 'paid') / NULLIF(SUM(first_status = 'denied'), 0), 4) AS overturn_rate, :year AS year " + _RC_CLAIMS,
        'grain': ['year'], 'nullable': ('overturn_rate',),
        'patterns': [r'what (?:was|is) (?:our |the )?(?:denial )?overturn rate (?:in|for) ' + YEAR, r'what share of (?:initially )?denied claims (?:were|got) (?:overturned|paid on appeal|eventually paid) (?:in|for) ' + YEAR]},
    'rc_denials_by_payer': {
        'title': "Denials by payer for claims first adjudicated in one year: each payer's adjudicated claims, initial denials and rate, final denials and rate, highest initial rate first",
        'params': {'year': {'type': 'year'}},
        'sql': "SELECT payer, COUNT(*) AS claims_adjudicated, SUM(first_status = 'denied') AS initially_denied, ROUND(1.0 * SUM(first_status = 'denied') / COUNT(*), 4) AS initial_denial_rate, "
               "SUM(final_status = 'denied') AS finally_denied, ROUND(1.0 * SUM(final_status = 'denied') / COUNT(*), 4) AS final_denial_rate " + _RC_CLAIMS + " GROUP BY payer ORDER BY 4 DESC, 1",
        'grain': ['payer'],
        'patterns': [r'(?:what (?:were|are) (?:the |our )?)?denial rates? by payer (?:in|for) ' + YEAR, r'which payers? den(?:y|ied) the most claims (?:in|during) ' + YEAR]},
    'rc_days_to_payment': {
        'title': "Days from claim submission to first payer payment, for claims first adjudicated in one year: claims paid, mean and median days",
        'params': {'year': {'type': 'year'}},
        'sql': "WITH d AS (SELECT julianday(first_payer_cash_date) - julianday(first_submitted_date) AS days " + _RC_CLAIMS + " AND first_submitted_date IS NOT NULL AND first_payer_cash_date IS NOT NULL) "
               "SELECT COUNT(*) AS claims_paid, ROUND(AVG(days), 1) AS mean_days, (SELECT ROUND(AVG(days), 1) FROM (SELECT days FROM d ORDER BY days LIMIT 2 - (SELECT COUNT(*) FROM d) % 2 "
               "OFFSET ((SELECT COUNT(*) FROM d) - 1) / 2)) AS median_days, :year AS year FROM d",
        'grain': ['year'],
        'patterns': [r'how (?:many days|long) (?:does it take|did it take|do we wait) (?:to get paid|from (?:claim )?submission to payment) (?:in|for) ' + YEAR, r'(?:average|median) days to payment (?:in|for) ' + YEAR]},
    'rc_days_to_submit': {
        'title': "Days from discharge (or service date) to first claim submission, for claims first adjudicated in one year: claims submitted, mean and median days",
        'params': {'year': {'type': 'year'}},
        'sql': "WITH d AS (SELECT julianday(first_submitted_date) - julianday(COALESCE(discharge_date, service_date)) AS days " + _RC_CLAIMS + " AND first_submitted_date IS NOT NULL) "
               "SELECT COUNT(*) AS claims_submitted, ROUND(AVG(days), 1) AS mean_days, (SELECT ROUND(AVG(days), 1) FROM (SELECT days FROM d ORDER BY days LIMIT 2 - (SELECT COUNT(*) FROM d) % 2 "
               "OFFSET ((SELECT COUNT(*) FROM d) - 1) / 2)) AS median_days, :year AS year FROM d",
        'grain': ['year'],
        'patterns': [r'how (?:many days|long) (?:does it take|did it take) (?:us )?to (?:submit|bill|drop) (?:a )?claims? (?:in|for) ' + YEAR, r'(?:average|median) days to (?:submit|bill) (?:in|for) ' + YEAR]},
    # ---- medication adherence by PDC (2026-11-17, research triage): the therapy-course code, not plain SQL (adherence.py)
    'adherence_pdc': {
        'title': 'Medication adherence by drug class in one year: patients with two or more fills, adherent (PDC 80% or more) and the adherent share, by the therapy-course method',
        'params': {'year': {'type': 'year'}},
        'sql': "SELECT MIN(fill_date) FROM fill", 'compute': 'adherence', 'grain': ['drug_class'],
        'patterns': [r'(?:what (?:is|was) (?:our |the )?)?(?:medication )?adherence (?:\(pdc\) )?(?:by (?:drug )?class )?(?:in|for) ' + YEAR,
                     r'(?:what share of|how many) patients (?:were|are) adherent to (?:their )?medications? (?:by (?:drug )?class )?(?:in|for) ' + YEAR]},
    'adherence_pdc_class': {
        'title': 'Medication adherence for one drug class in one year: patients with two or more fills, adherent (PDC 80% or more) and the adherent share, by the therapy-course method',
        'params': {'drug_class': {'type': 'enum', 'values': list(ADHERENCE_CLASSES)}, 'year': {'type': 'year'}},
        'sql': "SELECT MIN(fill_date) FROM fill", 'compute': 'adherence', 'grain': ['drug_class'],
        'patterns': [r'(?:what (?:is|was) (?:our |the )?)?' + _alt(ADHERENCE_CLASSES) % 'drug_class' + r' adherence (?:\(pdc\) )?(?:in|for) ' + YEAR,
                     r'(?:what share of|how many) patients (?:on|taking) ' + _alt(ADHERENCE_CLASSES) % 'drug_class' + r' (?:were|are) adherent(?: \(pdc[^)]*\))? (?:in|for) ' + YEAR]},
    # ---- claims runout / IBNR (2026-11-17, Mike approved after the trial): chain-ladder completion factors, computed by code
    'claims_runout': {
        'title': 'Estimated ultimate paid claims and IBNR (incurred but not yet paid) for the most recent incurred months as of a valuation date, by chain-ladder completion factors',
        'params': {'valuation_date': {'type': 'date'}, 'months': {'type': 'int', 'min': 1, 'max': 12, 'default': 6}},
        # The governed definition of paid amounts (payer_claim, counts_in_metrics = 1, dated by service_from), paid by the valuation date.
        'sql': "SELECT service_from, paid_date, paid_cents FROM payer_claim WHERE counts_in_metrics = 1 AND service_from IS NOT NULL AND paid_date IS NOT NULL "
               "AND paid_date <= :valuation_date",
        'compute': 'runout',
        'grain': ['incurred_month'],
        'patterns': [r'(?:what (?:is|are) (?:our |the )?)?(?:estimated )?(?:ibnr|incurred but not (?:yet )?(?:reported|paid)(?: claims)?|claims? runout|ultimate (?:paid )?claims)'
                     r'(?: for the (?:last|most recent) (?P<months>\d{1,2}) (?:incurred )?months)? (?:as of|at) (?P<valuation_date>20\d{2}-\d{2}-\d{2})',
                     r'(?:estimate|project) (?:the )?(?:ibnr|claims? runout|ultimate (?:paid )?claims)(?: for the (?:last|most recent) (?P<months>\d{1,2}) (?:incurred )?months)? '
                     r'(?:as of|at) (?P<valuation_date>20\d{2}-\d{2}-\d{2})']},
    # ---- perioperative (2026-11-16), over an EMR's procedure record (fhir_import.py): a case is a procedure_event in the OR, its minutes
    # patient in room to out of room (AACD). After hours is outside 07:00 to 17:00, Monday to Friday (a local definition, stated).
    'or_volume': {
        'title': 'Operating room cases starting in one year: cases, total OR minutes (patient in room to out of room), mean minutes per case',
        'params': {'year': {'type': 'year'}},
        'sql': "SELECT COUNT(*) AS or_cases, CAST(SUM((julianday(end) - julianday(start)) * 1440) AS INTEGER) AS or_minutes, "
               "ROUND(AVG((julianday(end) - julianday(start)) * 1440), 1) AS mean_case_minutes, :year AS year FROM procedure_event "
               "WHERE location_type = 'OR' AND start IS NOT NULL AND end IS NOT NULL AND substr(start, 1, 4) = :year",
        'grain': ['year'],
        'patterns': [r'how many (?:or|operating room|surgical) cases (?:did we (?:do|have|perform) |were there )?(?:in|during) ' + YEAR, r'(?:what (?:was|is) (?:our )?)?(?:or|operating room) volume (?:in|for) ' + YEAR]},
    'or_cases_by_procedure': {
        'title': 'Operating room cases starting in one year by procedure: cases and mean minutes per case, most cases first',
        'params': {'year': {'type': 'year'}},
        'sql': "SELECT name AS procedure, COUNT(*) AS or_cases, ROUND(AVG((julianday(end) - julianday(start)) * 1440), 1) AS mean_case_minutes FROM procedure_event "
               "WHERE location_type = 'OR' AND start IS NOT NULL AND end IS NOT NULL AND substr(start, 1, 4) = :year GROUP BY name ORDER BY 2 DESC, 1",
        'grain': ['procedure'],
        'patterns': [r'(?:or|operating room|surgical) cases by procedure (?:in|for) ' + YEAR, r'which procedures (?:did we do|were done) most (?:often )?in the (?:or|operating room) (?:in|during) ' + YEAR]},
    'or_after_hours': {
        'title': 'Operating room cases starting after hours in one year (before 07:00, at or after 17:00, or on a weekend): cases, after-hours cases, and the share',
        'params': {'year': {'type': 'year'}},
        'sql': "SELECT COUNT(*) AS or_cases, SUM(CAST(strftime('%H', start) AS INTEGER) < 7 OR CAST(strftime('%H', start) AS INTEGER) >= 17 OR strftime('%w', start) IN ('0', '6')) AS after_hours_cases, "
               "ROUND(1.0 * SUM(CAST(strftime('%H', start) AS INTEGER) < 7 OR CAST(strftime('%H', start) AS INTEGER) >= 17 OR strftime('%w', start) IN ('0', '6')) / COUNT(*), 4) AS after_hours_share, "
               ":year AS year FROM procedure_event WHERE location_type = 'OR' AND start IS NOT NULL AND end IS NOT NULL AND substr(start, 1, 4) = :year",
        'grain': ['year'],
        'patterns': [r'how many (?:or|operating room|surgical) cases (?:started|were done) after hours (?:in|during) ' + YEAR, r'what share of (?:or|operating room|surgical) cases (?:started|were) after hours (?:in|during) ' + YEAR]},
}
ENUM_WORDS = {'kind': KINDS, 'group': PATIENT_GROUPS, 'drug_class': ADHERENCE_CLASSES}
def vocabulary(spec, db=None):
    cache = store.scoped('recipe_vocabulary')   # per warehouse: a live one-patient layer has its own values
    if spec['query'] not in cache:
        cache[spec['query']] = sorted(r[0] for r in store.run(spec['query'], db=db)[1])
    return cache[spec['query']]


SECOND_QUESTION = re.compile(r'(?:[,;?]|\band\b|\balso\b|\bplus\b)\s*(?:and\s+|also\s+|then\s+)?(?:how many|how much|what|which|who|show|list|count|give|tell)\b', re.I)


EACH_STAY_ONCE = re.compile(r'\b(?:each|every) (?:hospital |inpatient )?stay (?:counted )?(?:once|a single time)|\b(?:duplicat|overlapp)\w* (?:stay|row)', re.I)


def needs_whole_stays(question, sql):
    """Code only. The question asks for each hospital stay counted once, and the query counts stay rows or events instead of
    whole stays (the _STAYS episode logic). -> a message, or None."""
    if not EACH_STAY_ONCE.search(question): return None
    if 'st AS (' in str(sql) or 'raw AS (' in str(sql) or re.search(r'(?i)\bstay_episode\b', str(sql)): return None   # stay_episode is the merge
    return 'The question asks for each hospital stay counted once; this query does not merge repeated, overlapping or continuing stay rows into one stay'




_KDIGO_EDITION = re.compile(
    r'\bKDIGO[ \t]+(?:\([ \t]*)?20\d{2}(?![\w-])'
    r'|(?<![\w-])20\d{2}[ \t]+KDIGO(?=[ \t]+(?:CKD|guidelines?|recommendations?)\b)',
    re.I,
)


def without_kdigo_edition(question):
    """Mask explicit KDIGO edition references for checks of record dates."""
    return _KDIGO_EDITION.sub(' ', str(question))


def years_without_data(question, db=None):
    """Code only. Years the question names that the warehouse recorded no care or coverage in (stays, visits, claims, member
    months, appointments, fills, results; not diagnosis onset dates). -> (missing years, the years held), or ([], ...)."""
    # A year, not any number: not an identifier (P-2031) or a count ("more than 2000 visits").
    asked = sorted(set(y for y, after in re.findall(r'(?<![\w-])(20\d{2})(?![\w-])(\s+[a-z]+)?', without_kdigo_edition(question))
                       if not (after and re.match(r'\s+(?:visits?|patients?|claims?|members?|admissions?|stays?|encounters?|cases?|people|dollars?|times?|days?|hours?|minutes?)$', after, re.I))))
    if not asked: return [], []
    held_years = store.scoped('data_years')   # per warehouse; filled once from its own records
    counts = Counter()
    if 'years' not in held_years and store.foreign():
        # A warehouse that is not this semantic layer: every date-like column of every table counts.
        conn = db or store.connect()
        for table in store.tables(conn):
            for col in [c[1] for c in conn.execute(f'PRAGMA table_info("{table}")') if re.search(r'date|month|_dt$|time', c[1].lower())]:
                try:
                    for y, n in conn.execute(f'SELECT substr("{col}", 1, 4), COUNT(*) FROM "{table}" WHERE "{col}" IS NOT NULL GROUP BY 1'): counts[str(y)] += n
                except Exception:
                    pass
    if 'years' not in held_years and not counts:
        conn = db or store.connect()
        for table, column in (('stay', 'admit_date'), ('utilization_event', 'event_date'), ('payer_claim', 'service_from'), ('member_month', 'month'),
                              ('appointment', 'scheduled_date'), ('fill', 'fill_date'), ('visit', 'event_date'),
                              # condition dates are excluded: a diagnosis carries its onset (back to 1927 here), which is history, not
                              # a year the warehouse recorded care in (proof_v11 U01: "admitted in 2019" answered 0 by every arm)
                              ('measurement', 'event_date'), ('death', 'death_date'), ('immunization', 'event_date'), ('social_need', 'event_date'),
                              ('enrollment_span', 'coverage_start'), ('claim', 'service_date')):
            try:
                for y, n in conn.execute(f'SELECT substr({column}, 1, 4), COUNT(*) FROM {table} WHERE {column} IS NOT NULL GROUP BY 1'): counts[str(y)] += n
            except Exception:
                pass
    if counts:
        # A year counts as held when it has at least a tenth of a typical year's records: a few stray history rows (16 visits
        # in 2021 against thousands a year from 2026) do not make "readmitted in 2021" answerable as zero.
        typical = sorted(counts.values())[len(counts) // 2]
        held_years['years'] = {y for y, n in counts.items() if n >= typical / 10}
    years = held_years.setdefault('years', set())
    held = sorted(y for y in years if y and y.isdigit())
    if not held: return [], []   # nothing could be read: no year is declined on that account
    return [y for y in asked if y not in years], held


# The fallback may inspect warehouse-wide category vocabulary for a scoped
# query. It must not use that lookup to inspect patient identifiers or text.
CATEGORY_COLUMNS = frozenset({
    'concept', 'drug_class', 'icd10', 'icd10_category', 'snomed', 'kind',
    'claim_type', 'final_status', 'network_status', 'version_status', 'result_status',
    'note_type', 'note_status', 'document_type', 'source', 'stream',
})


def _literal_filters(sql, params, columns, categories_only):
    """Yield (table, column, operator, value) for resolved text predicates."""
    import sqlglot
    from sqlglot import exp
    from sqlglot.optimizer.scope import Scope, traverse_scope

    try:
        scopes = list(traverse_scope(sqlglot.parse_one(sql, read='sqlite')))
    except (sqlglot.errors.ParseError, sqlglot.errors.TokenError):
        return

    def unwrap(node):
        while isinstance(node, (exp.Alias, exp.Paren, exp.Lower, exp.Upper)):
            node = node.this
        return node

    def bound(node, scope, visited=frozenset()):
        node = unwrap(node)
        if not isinstance(node, exp.Column):
            return None
        name, table = node.name.casefold(), node.table.casefold()
        key = (id(scope), table, name)
        if key in visited:
            return None
        found = set()
        for alias, (_, source) in scope.selected_sources.items():
            if table and alias.casefold() != table:
                continue
            if isinstance(source, exp.Table) and name in columns(source.name.casefold()):
                found.add((source.name.casefold(), name))
            elif isinstance(source, Scope) and isinstance(source.expression, exp.Select):
                for index, item in enumerate(source.expression.selects):
                    label = source.outer_columns[index] if index < len(source.outer_columns) else item.alias_or_name
                    if label.casefold() == name:
                        binding = bound(item, source, visited | {key})
                    elif item.is_star:
                        binding = bound(exp.column(name, table=getattr(item, 'table', None)), source, visited | {key})
                    else:
                        continue
                    if binding:
                        found.add(binding)
        if len(found) == 1:
            return next(iter(found))
        if not found and table and scope.parent is not None:
            return bound(node, scope.parent, visited | {key})
        return None

    def literal(node):
        node = unwrap(node)
        if isinstance(node, exp.Literal) and node.is_string:
            return node.this
        if isinstance(node, exp.Placeholder) and isinstance(params, dict):
            value = params.get(node.name)
            return value.get('value') if isinstance(value, dict) else value
        return None

    supported = (exp.EQ, exp.In, exp.Like, exp.Glob, exp.NEQ) if categories_only else (exp.EQ, exp.In, exp.Like, exp.Glob)
    for scope in scopes:
        try:
            for predicate in scope.find_all(*supported):
                if not categories_only and not isinstance(predicate, exp.EQ) and (
                        predicate.args.get('negate') or isinstance(predicate.parent, exp.Not)):
                    continue
                col, tests = predicate.this, [predicate.expression]
                if isinstance(predicate, exp.In):
                    tests = predicate.expressions  # IN (SELECT ...) has no literal list
                elif isinstance(predicate, (exp.EQ, exp.NEQ)) and isinstance(unwrap(tests[0]), exp.Column):
                    col, tests = tests[0], [col]
                op = 'GLOB' if isinstance(predicate, exp.Glob) else 'LIKE' if isinstance(predicate, exp.Like) else '='
                values = [literal(node) for node in tests]
                values = [v for v in values if isinstance(v, str) and 0 < len(v.strip('%*?_ ')) <= 80]
                if not values:
                    continue
                source = bound(col, scope)
                if source and (not categories_only or source[1] in CATEGORY_COLUMNS):
                    yield from ((*source, op, value) for value in values)
        except sqlglot.errors.OptimizeError:
            continue  # SQLite decides whether this query can run.


def unknown_filter_values(sql, params, db=None, *, categories_only=False):
    """Report a text predicate outside the referenced column's warehouse vocabulary."""
    own = db is None
    conn = db or store.connect()
    column_tables = store.scoped('column_tables')

    def columns(table):
        if table not in column_tables:
            quoted = '"' + table.replace('"', '""') + '"'
            column_tables[table] = {row[1].casefold() for row in conn.execute(f'PRAGMA table_info({quoted})')}
        return column_tables[table]

    try:
        for table, column, op, value in _literal_filters(sql, params or {}, columns, categories_only):
            if op == '=' and re.fullmatch(r'[\d\-.:/ ]+', value) and column not in CATEGORY_COLUMNS:
                continue
            field = '"' + column.replace('"', '""') + '"'
            relation = '"' + table.replace('"', '""') + '"'
            predicate = f'lower(CAST({field} AS TEXT)) = lower(?)' if op == '=' else f'{field} {op} ?'
            if conn.execute(f'SELECT 1 FROM {relation} WHERE {predicate} LIMIT 1', (value,)).fetchone():
                continue
            if op != '=':
                return (f"No row of {table}.{column} matches {op} '{value}': this warehouse does not record that in coded data, "
                        'so a count of 0 would be wrong. If the question is about notes or documents, return a reading plan '
                        'over the document table.')
            seen = conn.execute(f'SELECT DISTINCT {field} FROM {relation} WHERE {field} IS NOT NULL LIMIT 15').fetchall()
            return f"The value '{value}' does not occur in column {column} of {table}; its values look like: " + ', '.join(str(r[0]) for r in seen)
        return None
    finally:
        if own:
            conn.close()


def narrowed_vocabulary(question, params, db=None):
    """A recipe value that is a narrower vocabulary value than the question's own word ("type_2_diabetes" when the
    question says "diabetes" and diabetes is itself a value). -> a message, or None."""
    words = ' ' + ' '.join(re.findall(r'[a-z0-9]+', question.lower())) + ' '
    for query in ("SELECT DISTINCT concept FROM concept_patient WHERE kind = 'condition'", 'SELECT DISTINCT drug_class FROM fill WHERE drug_class IS NOT NULL'):
        try:
            values = {str(r[0]).lower() for r in store.run(query, None, db)[1]}
        except store.RecipeError:   # a mapped or foreign warehouse without this table: nothing to compare against
            continue
        for value in params.values():
            used = str(value).lower()
            if used not in values or f" {used.replace('_', ' ')} " in words: continue
            said = [v for v in values if v != used and re.search(rf'(?:^|_){re.escape(v)}(?:_|$)', used) and f" {v.replace('_', ' ')} " in words]
            if said: return f'The question says "{said[0]}", which is an exact vocabulary value; use it, not the narrower "{used}"'
    return None


def normalize(recipe_id, raw, db=None):
    """Typed parameters or None. Every value is checked against its type; nothing is guessed."""
    out = {}
    for name, spec in RECIPES[recipe_id]['params'].items():
        value = raw.get(name)
        if value is None and 'default' in spec: value = spec['default']   # a stated default (a list's length), never a period or a value
        if value is None: return None
        text = ' '.join(str(value).lower().replace('_', ' ').split())
        kind = spec['type']
        if kind == 'year':
            if not re.fullmatch(r'20\d{2}', text): return None
            out[name] = text
        elif kind == 'calendar_month':
            import calendar
            month_names = {label.casefold(): i for i in range(1, 13) for label in (calendar.month_name[i], calendar.month_abbr[i])}
            month = int(text) if text.isdigit() and len(text) <= 2 else month_names.get(text)
            if month is None or not 1 <= month <= 12: return None
            out[name] = month
        elif kind == 'month':
            if not re.fullmatch(r'20\d{2}-(0[1-9]|1[0-2])', text): return None
            out[name] = text
        elif kind == 'date':
            if not re.fullmatch(r'20\d{2}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])', text): return None
            out[name] = text
        elif kind == 'int':
            if not text.isdigit() or not spec['min'] <= int(text) <= spec['max']: return None
            out[name] = int(text)
        elif kind in ('enum', 'identifier'):
            key = _key(ENUM_WORDS.get(name, {}), text) or (str(value) if str(value) in spec['values'] else None)
            if key not in spec['values']: return None
            out[name] = key
        elif kind == 'vocabulary':
            words = {v.replace('_', ' ').lower(): v for v in vocabulary(spec, db)}
            if text not in words: return None
            out[name] = words[text]
        elif kind == 'patient':  # an identifier that exists, returned as stored; never a near match
            found = store.run('SELECT patient_id FROM document WHERE lower(patient_id) = lower(:p) LIMIT 1', {'p': str(value).strip()}, db)[1]
            if not found:   # a patient with no documents is still a patient: four readmitted patients in 2029 have none
                try:
                    found = store.run('SELECT patient_id FROM patient WHERE lower(patient_id) = lower(:p) LIMIT 1', {'p': str(value).strip()}, db)[1]
                except Exception:
                    found = []
            if not found: return None
            out[name] = found[0][0]
        elif kind == 'text':  # free words from the question, kept as written; used only as a reading statement
            words = ' '.join(str(value).split()).rstrip('?.')
            if not 3 <= len(words) <= 200: return None
            if SECOND_QUESTION.search(words): return None  # the words run on into another question: not one statement
            out[name] = words
        else: return None
    return out


def reads(sql):
    """Table names a query reads (FROM and JOIN targets), without its own CTE names."""
    low = str(sql).lower()
    own = set(re.findall(r'(?:\bwith(?:\s+recursive)?|,)\s*([a-z_][a-z0-9_]*)\s*(?:\([^)]*\))?\s+as\s*\(', low))
    return set(re.findall(r'\b(?:from|join)\s+([a-z_][a-z0-9_]*)', low)) - own


def runnable(recipe_id):
    """A built-in recipe applies only where every table it reads, and every table its vocabularies are read from, exists:
    on a mapped warehouse a recipe over an unmapped table is not a candidate. On the semantic layer itself (or a partial
    copy of it) every recipe is a candidate; on a foreign warehouse none is. Code only; cached per warehouse."""
    if store.foreign(): return False
    if not store.mapping(): return recipe_id in RECIPES
    cache = store.scoped('runnable')
    if 'ok' not in cache:
        db = store.connect()
        try:
            have = {r[0].lower() for r in db.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view') UNION SELECT name FROM sqlite_temp_master WHERE type IN ('table', 'view')")}
        finally:
            db.close()
        ok = {}
        for rid, r in RECIPES.items():
            needs = reads(r['sql']) | {t for spec in r['params'].values() if spec.get('query') for t in reads(spec['query'])}
            ok[rid] = needs <= have
        cache['ok'] = ok
    return cache['ok'].get(recipe_id, False)


def match(question, db=None):
    """Deterministic pattern match: (recipe_id, params) or None. No model."""
    text = ' '.join(question.lower().strip().rstrip('?.').split())
    from . import governed
    for recipe_id, recipe in RECIPES.items():
        if not runnable(recipe_id): continue
        for pattern in recipe['patterns']:
            m = re.fullmatch(pattern, text) or re.fullmatch(pattern, text + '?')
            if m:
                params = normalize(recipe_id, m.groupdict(), db)
                # a wording match whose SQL contradicts a governed definition for this question gives way to the next recipe
                if params is not None and not governed.check(question, recipe['sql'], params): return recipe_id, params
    return None


def execute(recipe_id, params, db=None):
    recipe = RECIPES[recipe_id]
    sql = recipe['sql']
    if recipe.get('compute'):   # the SQL selects the inputs; code computes the answer (runout.py, adherence.py)
        from . import adherence, runout
        columns, rows = {'runout': runout, 'adherence': adherence}[recipe['compute']].compute(sql, params, db or store.connect())
        return sql, columns, rows
    bound = dict(params)
    for name, spec in recipe['params'].items():
        if spec['type'] == 'identifier':  # a whitelisted column name; never free text
            if bound[name] not in spec['values']: raise store.RecipeError('Unknown column')
            sql = sql.replace('{' + name + '}', bound.pop(name))
    used = set(re.findall(r'(?<![:\w]):([a-z_][a-z0-9_]*)', sql))
    columns, rows = store.run(sql, {k: v for k, v in bound.items() if k in used}, db)
    return sql, columns, rows


def validate(question, sql, params, columns, rows, *, grain=None, total=None, db=None, nullable=()):
    """Deterministic checks on an executed answer. -> {'ok', 'checks': [{'name','ok','detail'}]}."""
    checks = []
    def add(name, ok, detail=''): checks.append({'name': name, 'ok': bool(ok), 'detail': detail})
    add('rows_returned', len(rows) > 0, f'{len(rows)} rows')
    add('row_shape', all(len(r) == len(columns) for r in rows) and len(set(columns)) == len(columns), f'{len(columns)} columns')
    # nullable: columns a recipe declares may be wholly empty when the supported answer is "none on record" (a patient with no lab results).
    empty = [c for i, c in enumerate(columns) if c not in nullable and rows and all(r[i] is None for r in rows)]
    add('no_all_null_column', not empty, ', '.join(empty))
    mixed = [c for i, c in enumerate(columns) if len({type(r[i]).__name__ for r in rows if r[i] is not None} - {'int', 'float'}) > 1
             or {'str'} < {type(r[i]).__name__ for r in rows if r[i] is not None}]
    add('column_types_consistent', not mixed, ', '.join(mixed))
    if grain:
        missing = [g for g in grain if g not in columns]
        keys = [tuple(r[columns.index(g)] for g in grain) for r in rows] if not missing else []
        add('grain_unique', not missing and len(keys) == len(set(keys)), f"grain {grain}" + (f' missing {missing}' if missing else ''))
    wanted = set(re.findall(r'(?<![\d-])20\d{2}(?:-\d{2})?(?![\d])', without_kdigo_edition(question)))
    seen = sql + ' ' + ' '.join(str(v) for v in (params or {}).values())
    absent = sorted(w for w in wanted if w not in seen and w[:4] not in seen)
    add('time_window_bound', not absent, 'question periods not in the recipe: ' + ', '.join(absent) if absent else ', '.join(sorted(wanted)))
    from . import governed
    explicit_window = governed.explicit_window_issue(question, [(sql, params or {})])
    if explicit_window:
        add('explicit_date_window', False, explicit_window)
    if db is not None and 'member_month' in sql.lower() and "-01'" in sql:
        add('calendar_month_grain', governed.calendar_month_ranges(sql, db) == sql,
            'A membership interval must use bounds at the storage grain of the selected source.')
    if total and total['column'] in columns:
        _, _, ref = execute(total['recipe'], {k: params[k] for k in RECIPES[total['recipe']]['params']}, db)
        got = sum(r[columns.index(total['column'])] or 0 for r in rows)
        add('total_reconciles', ref and got == ref[0][0], f"sum {got} vs {total['recipe']} {ref[0][0] if ref else None}")
    return {'ok': all(c['ok'] for c in checks), 'checks': checks}
