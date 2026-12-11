import sqlite3
from unittest import TestCase
from unittest.mock import patch

from clinical_core.agere.tiered import latest_observations, original_chart_record, routine_counts


class RoutineCountsTest(TestCase):
    def test_diagnosed_cohort_keeps_assessments_out_of_the_requested_denominator(self):
        question=('Among distinct patients with a recorded type 2 diabetes diagnosis starting with ICD-10 E11 during 2028, '
                  'how many had a numeric A1c result that same year? Give the tested patient count and the total number of patients with that diagnosis.')
        db=sqlite3.connect(':memory:')
        db.executescript('''CREATE TABLE meta(key,value); INSERT INTO meta VALUES('as_of','2029-01-01');
            CREATE TABLE condition(patient_id,icd10,event_date,is_diagnosis,diagnosis_basis);
            CREATE TABLE measurement(patient_id,concept,event_date,value);
            INSERT INTO condition VALUES ('a','E11.9','2028-01-01',1,NULL),('a','E11.9','2028-02-01',1,NULL),
                ('b','E11.22','2028-02-01',NULL,'ehr_problem_list'),('c','E11.9','2028-01-01',0,NULL),
                ('a','E11.9','2027-02-03',1,NULL);
            INSERT INTO measurement VALUES ('a','hba1c','2028-04-01',7.0),('a','hba1c','2028-04-02',7.1),
                ('b','hba1c','2027-02-03',6.5),('c','hba1c','2028-04-02',8.0);''')
        cache = {}
        with (patch.object(routine_counts.store,'connect',return_value=db),
              patch.object(routine_counts.store,'scoped',side_effect=lambda key: cache.setdefault(key,{}))):
            out=routine_counts.answer(question)
        self.assertEqual(out['answer']['evidence_tables'][0]['rows'],[[1,2,2,3]])
        self.assertEqual(out['new_paid_api_calls'],0)

    def test_age_and_recorded_coverage_bind_to_the_same_distinct_patient(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript('CREATE TABLE patient(patient_id, age_latest, coverage_type);'
            "INSERT INTO patient VALUES ('a', 70, 'medicare'), ('b', 71, 'medicare'),"
            "('a', 70, 'medicare'), ('c', 91, 'medicaid'), ('d', 69, 'medicare'),"
            "('e', NULL, 'medicare');")
        for q, count in (
            ('How many distinct patients age 70 or older have a recorded coverage type of Medicare?',2),
            ('How many patients over 70 are listed as Medicare?',1),
            ('How many patients aged 70+ are listed as Medicaid?',1),
        ):
            with self.subTest(question=q):
                plan = routine_counts.routine_plan(q)
                self.assertEqual(db.execute(plan.sql,plan.params).fetchone(),(count,))
        self.assertIsNone(routine_counts.routine_plan(
            'How many patients aged 70 or older are listed as Medicare or Medicaid?'))
        self.assertIsNone(routine_counts.routine_plan(
            'How many patients aged 70 or older are listed as Medicare as of 2028-12-01?'))

    def test_complete_matching_sql_can_be_used_without_the_analyst_summary(self):
        question='How many distinct patients are in the current warehouse patient table?'
        exact={'kind':'read_only_query','cohort_digest':None,
               'evidence':{'sql':'SELECT count(DISTINCT patient_id) AS patients FROM patient','params':{},'rows':[[12]],'complete':True}}
        self.assertIn('12 distinct patients',routine_counts.recover(question,[exact])['answer']['headline'])
        for modified in ({**exact,'cohort_digest':'saved-cohort'},
                {**exact,'evidence':{**exact['evidence'],'complete':False}},
                {**exact,'evidence':{**exact['evidence'],'sql':exact['evidence']['sql']+' WHERE age_latest>65'}},
                {**exact,'evidence':{**exact['evidence'],'rows':[[12],[13]]}}):
            self.assertIsNone(routine_counts.recover(question,[modified]))

    def test_matching_projection_with_a_different_window_is_not_promoted(self):
        question='How many distinct patients had a recorded numeric A1c result from 2028-01-01 through 2028-06-30?'
        plan=routine_counts.routine_plan(question)
        evidence={'kind':'read_only_query','cohort_digest':None,
                  'evidence':{'sql':plan.sql,'params':plan.params,'rows':[[9]],'complete':True}}
        self.assertIn('9 distinct patients',routine_counts.recover(question,[evidence])['answer']['headline'])
        wrong_window={**evidence,'evidence':{**evidence['evidence'],'params':{**plan.params,'end':'2028-07-31'}}}
        self.assertIsNone(routine_counts.recover(question,[wrong_window]))

    def test_chart_latest_question_variants_and_material_extra_scope(self):
        q='What is this patient’s most recent hemoglobin A1c result? Include the value, unit, and date.'
        self.assertEqual(latest_observations.bind(q),['hba1c'])
        self.assertIsNone(latest_observations.bind(q+' Does it prove diabetes?'))
        self.assertIsNone(routine_counts.routine_plan('How many patients had a numeric final A1c result in 2028?'))
        self.assertIsNone(routine_counts.routine_plan('How many patients had a numeric A1c and potassium result in 2028?'))

    def test_ingestion_time_is_never_inferred_from_a_dated_order(self):
        db=sqlite3.connect(':memory:')
        db.executescript('''CREATE TABLE medication(record_id,patient_id,source_stream,event_date,drug_name,status);
            INSERT INTO medication VALUES('order1','p','medication_orders','2028-04-03','amlodipine 2.5 mg tablet','active'),
                                         ('order2','other','medication_orders','2028-04-03','amlodipine','stopped');''')
        with patch.object(original_chart_record.store,'connect',return_value=db):
            out=original_chart_record.dated_named_order('Does the amlodipine order dated 2028-04-03 tell us the exact time the patient swallowed that dose?','p',[])
        self.assertEqual(out['answer']['sources'],['order1'])
        self.assertIn('recorded status active',out['answer']['headline'])
        self.assertIn('does not establish that the patient swallowed a dose',out['answer']['headline'])

    def test_ordinary_dated_comparison_uses_the_scoped_numeric_projection(self):
        db=sqlite3.connect(':memory:')
        db.executescript('''CREATE TABLE measurement(record_id,patient_id,concept,event_date,value,unit,
                           result_current,excluded_reason,value_censor,result_status);
          INSERT INTO measurement VALUES('earlier','p','potassium','2028-02-03',4.1,'mmol/L',1,NULL,NULL,'final'),
          ('later','p','potassium','2028-03-04',4.0,'mmol/L',1,NULL,NULL,'final'),
          ('other','q','potassium','2028-03-04',6.0,'mmol/L',1,NULL,NULL,'final');''')
        question='What potassium values and units were recorded on 2028-02-03 and 2028-03-04? Was the later result higher, lower, or unchanged?'
        with patch.object(latest_observations.store,'connect',return_value=db):
            result=latest_observations.recorded_comparison(question,'p')
        self.assertIn('later value was lower',result['answer']['headline'])
        self.assertEqual(result['answer']['sources'],['earlier','later'])
