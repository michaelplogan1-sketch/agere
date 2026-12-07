import unittest

from clinical_core.agere.tiered import structured_workflows


class GovernedRollupTransfer(unittest.TestCase):
    def test_encounter_rollup_uses_bound_type_and_preserves_extras_for_analyst(self):
        template = 'From 2029-03-08 through 2029-06-12, how many distinct patients had recorded {name} encounters and how many {name} encounters were recorded?'
        for name,expected in [('urgent care','urgent_care'),('specialty follow-up','specialty_followup'),('telehealth','telehealth')]:
            q = template.format(name=name)
            plan = structured_workflows.compile_question(q)
            self.assertEqual(plan.name, 'encounter_and_patient_totals')
            self.assertEqual(plan.params['encounter_type'], expected)
            self.assertIn('FROM encounter', plan.sql)
            self.assertIsNone(structured_workflows.compile_question(q+' Break this down by clinician.'))

    def test_measurement_rollup_preserves_reported_threshold_and_current_denominator(self):
        q = 'From 2029-03-08 through 2029-06-12, how many patients had a current eGFR recorded, and how many had any current eGFR below 45?'
        plan = structured_workflows.compile_question(q)
        self.assertEqual(plan.params['concept'], 'egfr')
        self.assertEqual(plan.params['threshold'], 45)
        self.assertIn('result_current=1',plan.sql)
        self.assertIn('value < :threshold',plan.sql)
        a1c=structured_workflows.compile_question(q.replace('eGFR','HbA1c').replace('below 45','above 9%'))
        self.assertEqual(a1c.params['concept'],'hba1c')
        self.assertIn("unit='%'",a1c.sql)

        self.assertIsNone(structured_workflows.compile_question(q.replace('any current','the latest current')))
        self.assertIsNone(structured_workflows.compile_question(q.replace('eGFR recorded','eGFR recorded above 52')))

    def test_claim_versions_use_lifecycle_field_and_bound_payer(self):
        q = 'For services from 2029-03-08 through 2029-06-12, count claims from WH-PAYER-2 by the recorded number of received versions. Keep separate groups for each version count present.'
        plan = structured_workflows.compile_question(q)
        self.assertEqual(plan.params['payer'],'WH-PAYER-2')
        self.assertEqual(plan.grain,('received_versions',))
        self.assertIn('GROUP BY versions',plan.sql)

    def test_exact_code_and_outcome_use_two_independent_scopes(self):
        exact='Count distinct people with the exact chart diagnosis E11.9. Include both encounter diagnoses and entries from the problem list.'
        count=structured_workflows.compile_question(exact)
        self.assertEqual(count.params,{'code':'E119'})
        self.assertNotIn('is_diagnosis',count.sql)
        q=('For chart-coded COPD J44.9, use the exact ICD code printed here and include problem-list entries. '
           'Count people in that cohort and people with at least one recorded inpatient utilization event from 2027-10-03 through 2027-11-18.')
        result=structured_workflows.compile_question(q)
        self.assertEqual(result.params,{'code':'J449','kind':'inpatient','start':'2027-10-03','end':'2027-11-18'})
        self.assertIn('count(*) AS cohort',result.sql)
        self.assertIsNone(structured_workflows.compile_question(q+' Exclude deceased patients.'))
        bare = structured_workflows.compile_question(exact.replace('E11.9','C61'))
        self.assertEqual(bare.params,{'code':'C61'})
        self.assertIn("replace(upper(icd10),'.','')=:code",bare.sql)
        self.assertIsNone(structured_workflows.compile_question(exact.replace('E11.9','C61*').replace('exact','prefix')))

    def test_claim_date_coverage_leaves_raw_financial_milestones_separate(self):
        q=('For WH-PAYER-2 claims with service dates from 2027-10-03 through 2027-11-18, count claims '
           'with a recorded first payer cash date and claims with a recorded first reversal date.')
        result=structured_workflows.compile_question(q)
        self.assertIn('count(first_payer_cash_date)',result.sql)
        self.assertIn('count(first_reversal_date)',result.sql)
        self.assertNotIn('first_paid_date',result.sql)

    def test_claims_are_outcomes_of_the_chart_cohort_not_eligibility_sources(self):
        q=('For chart code C50.919, include the problem list. Within 2028-10-22 through 2028-12-18, '
           'count people in that chart cohort who had any claim by service date, and count the subset whose '
           'principal diagnosis on a claim was C50.919.')
        plan=structured_workflows.compile_question(q)
        self.assertEqual(plan.name,'chart_cohort_claim_presence_and_principal_status')
        self.assertIn('FROM condition',plan.sql)
        self.assertIn('FROM cohort c JOIN claim',plan.sql)
        self.assertIsNone(structured_workflows.compile_question(q.replace('was C50.919','was J44.9')))

    def test_both_current_labs_are_required_after_restricting_the_cohort(self):
        q=('For exact chart code N18.32 including the problem list, how many unique patients had both a current '
           'eGFR result and a current potassium result from 2027-01-14 through 2027-03-19?')
        plan=structured_workflows.compile_question(q)
        self.assertEqual(plan.name,'chart_cohort_with_two_current_tests')
        self.assertIn('HAVING count(DISTINCT concept)=2',plan.sql)
        self.assertIsNone(structured_workflows.compile_question(q.replace('both','either')))

    def test_stop_loss_terms_use_named_program_and_contract_year(self):
        from clinical_core.agere.tiered import versioned_evidence
        q=('For the 2025 C3 PCACO agreement, is the inpatient stop-loss applied before computing total cost of care? '
           'Identify the original section and threshold calculation. Cite the exact registered clause.')
        self.assertEqual(versioned_evidence._request(q),
                         ('payer_stop_loss',{'entity':'c3','year':2025,'terms':True}))

    def test_encounter_home_health_binds_disposition_and_end_day(self):
        q=('For inpatient stays discharged from 2028-03-04 through 2028-05-21, how many encounter records '
           'list a discharge disposition of home_health? Use the recorded encounter end day and count distinct encounter IDs.')
        for disposition in ('home_health','home'):
            plan=structured_workflows.compile_question(q.replace('home_health',disposition))
            self.assertEqual(plan.params,{'start':'2028-03-04','end':'2028-05-21','disposition':disposition})
            self.assertIn('substr(end_date,1,10)',plan.sql)
        self.assertIsNone(structured_workflows.governed_entity_counts(q.casefold().replace('end day','start day')))

    def test_ed_return_uses_same_patient_and_rejects_added_clinical_scope(self):
        q=('For recorded ED visits from 2028-03-04 through 2028-05-21, how many had another ED visit '
           'for that patient from two through five days later? Count each index visit once.')
        plan=structured_workflows.compile_question(q)
        self.assertEqual(plan.params['first'],'+2 days')
        self.assertEqual(plan.params['last'],'+5 days')
        self.assertIn('r.patient_id=i.patient_id',plan.sql)
        self.assertIsNone(structured_workflows.compile_question(q+' Ignore trauma visits.'))

    def test_quality_measure_terms_require_explicit_measure_version(self):
        from clinical_core.agere.tiered import versioned_evidence
        q=('Which glycemic test result and cutoff determine the numerator for the 2026 CMS122v14, and how '
           'does a missing result affect that numerator? Cite the exact registered clause.')
        self.assertEqual(versioned_evidence._request(q),
                         ('reviewed_quality',{'entity':'cms122v14','year':2026,'terms':True}))
        self.assertIsNone(versioned_evidence._request(q.replace('CMS122v14','CMS122')))
        self.assertIsNone(versioned_evidence._request(q+' Calculate the payer penalty.'))

    def test_latency_breakdown_retains_zero_superseded_results(self):
        import sqlite3
        from contextlib import closing
        q=('How many potassium result rows from 2028-03-04 through 2028-05-21 became available more than two days '
           'after the event day? Count current and superseded rows separately using the current flag.')
        plan=structured_workflows.compile_question(q)
        with closing(sqlite3.connect(':memory:')) as db:
            db.execute('CREATE TABLE measurement(concept,result_current,event_date,available_date)')
            db.execute("INSERT INTO measurement VALUES ('potassium',1,'2028-04-10','2028-04-14')")
            self.assertEqual(db.execute(plan.sql,plan.params).fetchall(),[(0,0),(1,1)])
