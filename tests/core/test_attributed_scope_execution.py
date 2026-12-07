import sqlite3
import unittest

from clinical_core.agere.tiered import aco, population_query


class AttributedScope(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE member_month(patient_id,payer_id,month);
            INSERT INTO member_month VALUES ('p','TEST-ALPHA','2031-05'),('p','TEST-ALPHA','2031-05'),
                 ('q','TEST-ALPHA','2031-05'),('q','TEST-ALPHA','2031-06'),('z','TEST-BETA','2031-05');
            CREATE TABLE measurement(patient_id,concept,event_date,record_id,value,unit,result_status,result_current,excluded_reason);
            INSERT INTO measurement VALUES ('p','sodium','2031-05-03','m1',135,'mmol/L','corrected',1,NULL),
                ('p','sodium','2031-05-03','m0',133,'mmol/L','final',0,'superseded'),
                ('q','sodium','2031-06-01','m2',140,'mmol/L','final',1,NULL),
                ('z','sodium','2031-05-03','m3',141,'mmol/L','final',1,NULL);
            CREATE TABLE fill(patient_id,fill_date,drug_name,drug_class);
            INSERT INTO fill VALUES ('p','2031-05-30','furosemide','loop_diuretic'),('q','2031-06-01','furosemide','loop_diuretic');
        """)
        aco.install_attribution(self.db,{'member_month','measurement','fill'})

    def test_cohort_and_clinical_clock_are_independent_of_contract_configuration(self):
        question='Among people attributed to Alpha in May 2031, how many had a finalized sodium specimen and a loop diuretic fill?'
        bound=population_query.resolve(question,self.db)
        self.assertEqual(bound.base['rows'],[[2]])
        result=bound.execute("""SELECT count(*) AS members,count(CASE WHEN EXISTS
            (SELECT 1 FROM member_final_labs l WHERE l.patient_id=m.patient_id AND l.concept='sodium')
            AND EXISTS (SELECT 1 FROM member_fills f WHERE f.patient_id=m.patient_id AND f.drug_class='loop_diuretic')
            THEN 1 END) AS both FROM eligible_members m""",self.db)
        self.assertEqual(result['rows'],[[2,1]])
        self.assertEqual(result['attribution_scope']['payer'],'TEST-ALPHA')
        self.assertTrue(aco.membership_evidence([result]))
        self.assertIsNone(population_query.member_scope(question.replace('Alpha','Alpha or Beta'),self.db))
        self.assertIsNone(population_query.member_scope(question.replace('May 2031','2031'),self.db))

    def test_named_roster_keeps_earlier_fills_and_excludes_other_members(self):
        self.db.executemany('INSERT INTO fill VALUES (?,?,?,?)',[
            ('p','2031-04-15','example','example'),('z','2031-04-15','example','example')])
        scope=population_query.member_scope("In Alpha's May 2031 member-month roster, count members with a covering fill.",self.db)
        observed=scope.execute("SELECT count(DISTINCT patient_id) AS members FROM roster_fill_history WHERE fill_date='2031-04-15'",self.db)
        self.assertEqual(observed['rows'],[[1]])
        self.assertEqual(observed['attribution_scope']['month'],'2031-05')
        proof=observed['execution_scope']
        self.assertEqual(proof['bindings'],{'payer':'TEST-ALPHA','month':'2031-05'})
        self.assertIn('attribution_payer_id=:payer',proof['definitions']['eligible_members'])
        self.assertIn('eligible_members',proof['definitions']['roster_fill_history'])
        self.assertNotIn('member_final_labs',proof['definitions'])
        self.assertIsNone(population_query.member_scope("Compare Alpha's May 2031 roster and June 2031 roster.",self.db))

    def test_retention_uses_same_members_other_month(self):
        bound=population_query.resolve('Which people attributed to Alpha in May 2031 stayed attributed in June?',self.db)
        self.assertEqual(bound.base['rows'],[[2]])
        got=bound.execute("SELECT count(DISTINCT patient_id) AS retained FROM attribution_history WHERE attribution_month='2031-06'",self.db)
        self.assertEqual(got['rows'],[[1]])


    def test_handoff_preserves_denominator_and_explicit_source_limit(self):
        bound = population_query.resolve(
            'Of patients attributed to Alpha in May 2031, how many had a final lab result? '
            'Does a missing specimen prove it was never ordered?', self.db)
        detail = {'population_sql': "SELECT DISTINCT patient_id FROM member_month WHERE payer_id='TEST-ALPHA' AND month='2031-05'",
                  'grain_key': 'patient_id'}
        enriched = population_query.from_query(detail, self.db, established=bound)
        result = enriched.execute('SELECT count(*) AS people FROM cohort_rows', self.db)
        self.assertEqual(result['rows'], [[2]])
        self.assertEqual(result['base_counts'], {'eligible_people': 2})
        self.assertIn('whether a test was ordered', result['interpretation'])
        self.assertEqual(result['attribution_scope']['payer'], 'TEST-ALPHA')
        narrower = {**detail, 'population_sql': detail['population_sql'] + " AND patient_id='p'"}
        other_two = {**detail, 'population_sql': "SELECT DISTINCT patient_id FROM member_month WHERE patient_id IN ('p','z')"}
        for changed in (narrower, other_two):
            with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, 'changes the already established base'):
                population_query.from_query(changed, self.db, established=bound)

    def test_inference_question_must_be_separate_from_a_document_lookup(self):
        from clinical_core.agere.tiered import evidence_delivery
        clause = 'Can these data show whether medication caused the change?'
        request = {'clause': clause, 'kind': 'causation'}
        self.assertIn('cannot establish causation', evidence_delivery.interpretation_limit('Count the cases. '+clause, request))
        self.assertIsNone(evidence_delivery.interpretation_limit('Read the notes. '+clause, request))
        open_question = 'Why did the patient leave early?'
        self.assertIsNone(evidence_delivery.interpretation_limit(open_question, {'clause':open_question, 'kind':'causation'}))
        self.assertIsNone(evidence_delivery.interpretation_limit('List the payments.', request))

    def test_event_grain_keeps_members_without_events_and_excludes_other_members(self):
        scope = population_query.resolve('For people attributed to Alpha in May 2031, list all their measurement records regardless of specimen date or status.', self.db)
        spec = {'population_sql':'SELECT record_id, patient_id FROM measurement', 'grain_key':'record_id'}
        enriched = population_query.from_query(spec, self.db, established=scope)
        result = enriched.execute('SELECT (SELECT count(*) FROM eligible_members) AS denominator, '
                                  'group_concat(record_id) AS specimens FROM cohort_rows', self.db)
        self.assertEqual(result['rows'][0][0], 2)
        self.assertEqual(set(result['rows'][0][1].split(',')), {'m0','m1','m2'})
        self.assertEqual(enriched.schema['cohort_rows']['parent_relation'], 'eligible_members')

    def test_complete_group_delivery_retains_all_groups_beyond_planner_preview(self):
        from clinical_core.agere.tiered import evidence_delivery, store
        sql = 'SELECT payer_id, count(DISTINCT patient_id) AS people FROM member_month GROUP BY payer_id ORDER BY payer_id LIMIT 1'
        cols, rows = store.run(sql, db=self.db)
        preview = {'sql':sql, 'columns':cols, 'rows':rows}
        full = evidence_delivery.complete_groups('How many people were with each payer?', preview, self.db)
        self.assertEqual(full['rows'], [['TEST-ALPHA',2], ['TEST-BETA',1]])
        self.assertIsNone(evidence_delivery.complete_groups('Show the top one of all payers.', preview, self.db))

    def test_unknown_synonym_is_resolved_before_reporting_zero(self):
        self.db.execute('CREATE TABLE drug_class_vocabulary(drug_class)')
        self.db.executemany('INSERT INTO drug_class_vocabulary VALUES (?)',[('mra',),('statin',)])
        bound = population_query.resolve(
            'People attributed to Alpha in May 2031 with a mineralocorticoid receptor antagonist (MRA) fill',self.db)
        self.assertIn('mra',bound.requested_codes['drug_class'])
        with self.assertRaisesRegex(ValueError,'mra'):
            bound.execute("SELECT count(*) FROM member_fills WHERE drug_class='mineralocorticoid receptor antagonist'",self.db)
        self.assertEqual(bound.execute("SELECT count(*) FROM member_fills WHERE drug_class='mra'",self.db)['rows'],[[0]])
        self.assertEqual(bound.execute("SELECT count(*) FROM member_fills WHERE drug_class='statin'",self.db)['rows'],[[0]])
