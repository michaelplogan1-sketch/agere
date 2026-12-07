"""Native worklists over received, source-linked review registries."""
from calendar import month_name
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date
import os
import re

from ..clinical import ask_context, evaluation
from . import ledger, primary_findings, store


MONTHS = {name.casefold(): month for month, name in enumerate(month_name) if name}
DATED = re.compile(r'^(?:on|as of) (?:(?P<iso>\d{4}-\d\d-\d\d)|'
                   r'(?P<month>'+ '|'.join(MONTHS) + r') (?P<day>\d{1,2}), (?P<year>\d{4})),? ')
HF = re.compile(
    r'(?:(?:review|use) the (?:supplied|reviewed) hfref roster\. )?'
    r'for (?:each|every) (?:patient|person) with documented current hfref, which of the four gdmt pillars has '
    r'documented absence, a hold, unknown medication coverage, a dose below the (?:chart|documented) target, or unknown dose/target\? '
    r'(?:separate|distinguish) below-target dosing from a documented maximum tolerated dose below target\. '
    r'(?:give|show|include) the full hfref denominator and one row per finding with the exact phenotype-note and '
    r'medication-reconciliation record ids, plus the signed reason record id when available\. '
    r'leave at-target pillars off the worklist[.?]?')
CKD = re.compile(
    r'among the supplied reviewed ckd patients, who met the supplied nephrology referral policy but had no observed '
    r'completed nephrology follow-up (?:in|during) the last (?P<days>[1-9]\d{0,2}) days\? '
    r'(?:give|show) the full reviewed ckd denominator and one row per reviewed patient\. '
    r'distinguish no recent referral, referred with no completed visit, scheduled without completion, completed outside '
    r'visit, unknown outside coverage, unknown eligibility and does not meet policy\. '
    r'cite the exact eligibility-review id in each row and the exact referral or encounter id when present\. '
    r'use the recorded eligibility decision[.?]?')

HF_SCHEMA = {
    'hf_patient': {'patient_id','phenotype','phenotype_source'},
    'pillar': {'pillar'},
    'reviewed_therapy': {'patient_id','pillar','state','documented_target_fraction','max_tolerated_documented',
                         'source','reason_source'},
}
CKD_SCHEMA = {
    'ckd_policy_review': {'patient_id','meets_reviewed_policy','outside_coverage_complete','eligibility_source'},
    'most_recent_nephrology_source': {'patient_id','order_date','status','visit_date','source'},
}
SOURCE_SCHEMA = {'record_id','patient_id','stream','event_date','available_date'}

HF_SQL = """
WITH sources AS (
    SELECT record_id, patient_id FROM record
    WHERE stream IN ('notes','hie_documents','documents')
      AND event_date<=:as_of AND available_date<=:as_of
), roster AS (
    SELECT h.patient_id, h.phenotype, s.record_id AS phenotype_note_id
    FROM hf_patient h LEFT JOIN sources s
      ON s.patient_id=h.patient_id AND s.record_id=h.phenotype_source
), therapy AS (
    SELECT h.patient_id, p.pillar, h.phenotype_note_id,
           m.record_id AS medication_reconciliation_id, r.record_id AS signed_reason_id,
           t.documented_target_fraction,
           CASE WHEN t.state='absent' THEN 'class_absence_documented'
                WHEN t.state='held' AND r.record_id IS NOT NULL THEN 'held_with_documented_reason'
                WHEN t.state='held' THEN 'held_reason_unknown'
                WHEN t.state='active' AND t.documented_target_fraction IS NULL THEN 'dose_or_target_unknown'
                WHEN t.state='active' AND t.documented_target_fraction<1 AND t.max_tolerated_documented=1
                  THEN 'documented_maximum_tolerated_below_target'
                WHEN t.state='active' AND t.documented_target_fraction<1 THEN 'below_documented_target'
                WHEN t.state='active' THEN 'at_or_above_documented_target'
                ELSE 'unknown_medication_coverage' END AS finding,
           CASE WHEN t.patient_id IS NOT NULL AND (
                m.record_id IS NULL OR (t.reason_source IS NOT NULL AND r.record_id IS NULL)
                OR t.state IS NULL OR t.state NOT IN ('active','held','absent','unknown')
                OR (t.documented_target_fraction IS NOT NULL AND
                   (typeof(t.documented_target_fraction) NOT IN ('integer','real') OR t.documented_target_fraction<0))
                OR (t.max_tolerated_documented=1 AND r.record_id IS NULL))
                THEN 1 ELSE 0 END AS invalid
    FROM roster h CROSS JOIN pillar p
    LEFT JOIN reviewed_therapy t ON t.patient_id=h.patient_id AND t.pillar=p.pillar
    LEFT JOIN sources m ON m.patient_id=h.patient_id AND m.record_id=t.source
    LEFT JOIN sources r ON r.patient_id=h.patient_id AND r.record_id=t.reason_source
    WHERE h.phenotype='documented_current_hfref'
), summary AS (
    SELECT (SELECT count(*) FROM roster WHERE phenotype='documented_current_hfref') AS denominator,
           (SELECT count(*) FROM roster WHERE patient_id IS NULL OR phenotype_note_id IS NULL
             OR phenotype IS NULL OR phenotype NOT IN ('documented_current_hfref','history_only'))
           + (SELECT count(*)-count(DISTINCT patient_id) FROM roster)
           + (SELECT CASE WHEN count(*)=4 AND count(DISTINCT pillar)=4 AND sum(pillar IN (
                  'ARNI pathway','evidence-based beta blocker','MRA','SGLT2 inhibitor'))=4
                THEN 0 ELSE 1 END FROM pillar)
           + (SELECT count(*) FROM (SELECT patient_id,pillar FROM therapy
                GROUP BY patient_id,pillar HAVING count(*)>1))
           + (SELECT count(*) FROM therapy WHERE invalid=1) AS invalid_count
)
SELECT summary.denominator, summary.invalid_count,
       t.patient_id, t.pillar, t.finding, t.phenotype_note_id, t.medication_reconciliation_id,
       t.signed_reason_id, t.documented_target_fraction
FROM summary LEFT JOIN therapy t ON t.finding<>'at_or_above_documented_target'
ORDER BY t.patient_id,t.pillar
"""

CKD_SQL = """
WITH reviewed AS (
    SELECT c.patient_id, c.meets_reviewed_policy, c.outside_coverage_complete,
           e.record_id AS eligibility_review_id, r.record_id AS referral_or_encounter_id,
           n.order_date, n.visit_date, n.status, NULL AS care_setting,
           CASE WHEN n.status='attended' AND n.visit_date
                BETWEEN date(:as_of,'-'||:days||' days') AND :as_of THEN 1 ELSE 0 END AS completed,
           CASE WHEN c.patient_id IS NULL OR e.record_id IS NULL
                OR (c.meets_reviewed_policy IS NOT NULL AND c.meets_reviewed_policy NOT IN (0,1))
                OR (c.outside_coverage_complete IS NOT NULL AND c.outside_coverage_complete NOT IN (0,1))
                OR (n.patient_id IS NOT NULL AND (
                    r.record_id IS NULL OR n.status IS NULL OR n.status NOT IN ('referred','scheduled','attended')
                    OR date(n.order_date) IS NULL OR n.order_date>:as_of
                    OR (n.status IN ('scheduled','attended') AND
                        (date(n.visit_date) IS NULL OR n.visit_date<n.order_date))
                    OR (n.status='attended' AND n.visit_date>:as_of))) THEN 1 ELSE 0 END AS invalid
    FROM ckd_policy_review c
    LEFT JOIN record e ON e.patient_id=c.patient_id AND e.record_id=c.eligibility_source
      AND e.stream IN ('notes','hie_documents','documents') AND e.event_date<=:as_of AND e.available_date<=:as_of
    LEFT JOIN most_recent_nephrology_source n ON n.patient_id=c.patient_id
    LEFT JOIN record r ON r.patient_id=c.patient_id AND r.record_id=n.source
      AND r.stream IN ('notes','hie_documents','documents','referrals','encounters','appointments')
      AND r.event_date<=:as_of AND r.available_date<=:as_of
), classified AS (
    SELECT patient_id, meets_reviewed_policy, outside_coverage_complete, order_date, visit_date, care_setting,
           eligibility_review_id,referral_or_encounter_id,
           CASE WHEN meets_reviewed_policy IS NULL THEN 'eligibility_unknown'
                WHEN meets_reviewed_policy=0 THEN 'does_not_meet_supplied_policy'
                WHEN completed=1 THEN 'completed_nephrology_followup'
                WHEN status='scheduled' AND visit_date>:as_of THEN 'scheduled_without_completed_visit'
                WHEN coalesce(outside_coverage_complete,0)=0 THEN 'outside_followup_unknown'
                WHEN status='scheduled' THEN 'past_scheduled_visit_without_confirmed_completion'
                WHEN status='referred' AND order_date BETWEEN date(:as_of,'-'||:days||' days') AND :as_of
                  THEN 'referred_without_completed_visit'
                ELSE 'eligible_no_recent_referral_in_record' END AS finding,
           CASE WHEN meets_reviewed_policy=1 AND completed=0 THEN 1 ELSE 0 END AS eligible_without_observed_completion,
           count(*) OVER () AS denominator, sum(invalid) OVER () AS invalid_count
    FROM reviewed
)
SELECT coalesce(c.denominator,0) AS denominator, coalesce(c.invalid_count,0) AS invalid_count,
       c.patient_id,c.finding,c.eligibility_review_id,c.referral_or_encounter_id,
       c.meets_reviewed_policy,c.outside_coverage_complete,c.eligible_without_observed_completion,
       c.order_date,c.visit_date,c.care_setting
FROM (SELECT 1) LEFT JOIN classified c ON true
ORDER BY c.patient_id
"""


@dataclass(frozen=True)
class ReviewedCohort:
    name: str
    sql: str
    params: dict
    sources: dict
    grain: tuple


def compile_question(question):
    text = ' '.join(question.casefold().split())
    anchor = DATED.match(text)
    if not anchor:
        return None
    try:
        day = date.fromisoformat(anchor['iso']) if anchor['iso'] else date(
            int(anchor['year']), MONTHS[anchor['month']], int(anchor['day']))
    except ValueError:
        return None
    params = {'as_of': day.isoformat()}
    task = text[anchor.end():]
    if HF.fullmatch(task):
        return ReviewedCohort('reviewed_hfref_gdmt/1', HF_SQL, params, HF_SCHEMA, ('patient_id','pillar'))
    if match := CKD.fullmatch(task):
        params['days'] = int(match['days'])
        return ReviewedCohort('reviewed_ckd_nephrology/1', CKD_SQL, params, CKD_SCHEMA, ('patient_id',))
    return None


def _has_schema(db, plan):
    return all(fields <= {col[1] for col in db.execute(f'PRAGMA main.table_info({table})')}
               for table, fields in {**plan.sources, 'record':SOURCE_SCHEMA}.items())


def _valid(rows, grain):
    """Check the join grain and the registry's exact record bindings before saving or replaying."""
    keys = [tuple(row[field] for field in grain) for row in rows if row['patient_id'] is not None]
    return (len(keys)<=2000 and len(set(keys))==len(keys)
            and all(not row['invalid_count'] and row['denominator']==rows[0]['denominator'] for row in rows))


def _summary(plan, rows, population):
    if plan.grain == ('patient_id','pillar'):
        return (f'{population} patients have documented current HFrEF in the supplied roster. '
                f'{len(rows)} findings across {len({row["patient_id"] for row in rows})} patients. '
                'The source IDs for each finding are in its row. Dosing comparisons use the documented chart target.')
    incomplete = sum(row['eligible_without_observed_completion'] for row in rows)
    return (f'{population} patients in the reviewed CKD roster. {incomplete} met the recorded policy and had '
            f'no observed completed nephrology visit in the last {plan.params["days"]} days. The worklist '
            'distinguishes unknown outside coverage. A completed visit is shown as completed when its source '
            'does not specify the care setting.')


def answer(question, bottles):
    plan = compile_question(question)
    if plan is None:
        return None
    reuse = os.environ.get('AGERE_BOTTLED','on')=='on'
    with closing(store.connect()) as db:
        if not _has_schema(db, plan) or plan.params['as_of']!=store.as_of(db):
            return None
        if plan.sql==CKD_SQL and 'care_setting' in {
                col[1] for col in db.execute('PRAGMA main.table_info(most_recent_nephrology_source)')}:
            plan = replace(plan,sql=CKD_SQL.replace('NULL AS care_setting',
                           "CASE WHEN n.care_setting IN ('outside','internal') THEN n.care_setting END AS care_setting"))
        hit = bottles.match(question, statuses=('validated_native',), native_workflow=plan) if reuse else None
        recipe, params = hit if hit else (dict(sql=plan.sql), plan.params)
        columns, raw = store.run(recipe['sql'], params, db)
    computed = [dict(zip(columns,row)) for row in raw]
    checked = bool(computed) and _valid(computed, plan.grain)
    tier = 'bottles' if hit and checked else 'native_sql'
    if checked:
        population = computed[0]['denominator']
        rows = [{k:v for k,v in row.items() if k not in ('denominator','invalid_count')}
                for row in computed if row['patient_id'] is not None]
        ask_context.query_result(recipe['sql'],params,columns,raw,None)
        headline = _summary(plan, rows, population)
    else:
        rows = []
        headline = 'The reviewed cohort could not be verified against its original records.'
    method = 'Source-linked reviewed cohort, read-only SQL'
    missing=() if checked else ('Source identity, visibility or row grain did not verify.',)
    result = primary_findings.deliver(question,None,plan.name,{},None,headline,[],method,rows=rows,unmet=missing)
    validation = {'ok':checked,'checks':[{'name':'complete_snapshot_and_same_patient_original_record_links','ok':checked},
                                         {'name':'unique_requested_worklist_rows','ok':checked}]}
    receipt = result['planner_receipt']
    receipt.update(final_tier=tier,validation=validation,
                   recipe={'sql':recipe['sql'],'params':params,**({'bottle_id':recipe['id']} if hit else {})},
                   steps=[{'tier':tier,'component':tier,'outcome':'validated' if checked else 'unverified',
                           'workflow':plan.name,'usd':0.0}])
    result['tiered_core']['final_tier'] = tier
    if checked:
        result['answer']['facts']['cohort_denominator'] = population
        result['answer']['table_binding'] = {'computation':recipe['sql'],'parameters':params,
                                             'checks_passed':[check['name'] for check in validation['checks']]}
    if checked and reuse and not evaluation.active() and not ledger.hosted():
        if hit:
            bottles.used(recipe['id'],question,params)
        else:
            spec = {key:{'type':'int' if type(value) is int else 'text','value':value} for key,value in params.items()}
            bid, _ = bottles.add(question, {'sql':plan.sql,'params':spec,'grain':list(plan.grain),
                                           'rebind':('days',) if 'days' in params else ()},validation,
                                 {'question':question,'model':'native_review_registry','native_workflow':plan.name,
                                  'native_workflow_source':str(store.path().resolve())}, status='validated_native')
            if bid is not None:
                receipt['saved_bottle'] = bid
    return result
