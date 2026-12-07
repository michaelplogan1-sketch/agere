import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from clinical_core.agere.clinical import population_scope
from clinical_core.agere.tiered import bottles, structured_source as source


class StructuredSource(unittest.TestCase):
    def test_native_count_lead_explicitly_states_a_valid_zero(self):
        with sqlite3.connect(':memory:') as db:
            db.execute('CREATE TABLE condition(patient_id,icd10)')
            question = ('Count distinct people with the exact chart diagnosis E11.9. '
                        'Include both encounter diagnoses and entries from the problem list.')
            with patch('clinical_core.agere.clinical.evaluation.active',return_value=True):
                result = source.native_workflow(question,db)
        self.assertEqual(result['answer']['headline'],'0 patients.')
        self.assertEqual(result['answer']['evidence_tables'][0]['rows'],[[0]])

    def test_inpatient_and_dispensing_both_use_the_same_period(self):
        db = sqlite3.connect(':memory:')
        db.executescript("""
            CREATE TABLE condition(patient_id,icd10,is_diagnosis);
            INSERT INTO condition VALUES ('a','I50.32',NULL),('b','I5032',1),('c','I50.32',1),
                ('d','I50.32',0),('e','I50.22',1),('a','I5032',NULL);
            CREATE TABLE visit_group(patient_id,has_inpatient,start_date);
            INSERT INTO visit_group VALUES ('a',1,'2028-12-31'),('b',1,'2027-12-31'),
                ('c',0,'2028-02-04'),('d',1,'2028-02-04'),('e',1,'2028-04-09');
            CREATE TABLE fill(patient_id,drug_class,fill_date);
            INSERT INTO fill VALUES ('a','mra','2028-01-01'),('a','mra','2028-03-14'),('b','mra','2028-02-04'),
                ('c','mra','2028-03-14'),('d','mra','2029-01-01'),('e','mra','2028-03-14');
        """)
        question = ('For the exact I50.32 chart diagnosis cohort, how many distinct people had a recorded '
                    'inpatient visit group and an MRA dispensing during 2028? Give the eligible cohort '
                    'denominator and count individuals once.')
        with (
            patch.object(source.store, 'connect', return_value=db),
            patch.object(source.models, '_claude', side_effect=AssertionError('unexpected model call')),
        ):
            self.assertIsNone(source.cohort_inpatient_dispensing(question.replace('during 2028','in 2028 or 2029'),db,('I50.32',)))
            result = source.answer(question)
        self.assertEqual(result['answer']['evidence_tables'][0]['rows'], [[4,1]])
        self.assertEqual(result['planner_receipt']['recipe']['params']['end'], '2028-12-31')
        self.assertEqual(result['new_paid_api_calls'], 0)

    def test_explicit_chart_code_is_local_and_ed_qualifies_within_one_visit_group(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE condition(patient_id,icd10);
            INSERT INTO condition VALUES ('a','I12.9'),('b','I12.9'),('c','I12.9'),('d','I13.0');
            CREATE TABLE visit_group(patient_id,start_date,has_ed,has_inpatient);
            INSERT INTO visit_group VALUES ('a','2027-03-01',1,0),('a','2027-03-02',1,1),
                ('b','2027-03-02',1,1),('b','2027-03-03',0,0),
                ('c','2026-11-20',1,0),('d','2027-03-03',1,0);
        """)
        question = ('For the exact I12.9 chart diagnosis cohort, how many people had any ED visit group in 2027 '
                    'whose flags show no inpatient care in that group? Give the total cohort.')
        with (
            patch.object(population_scope.warehouse_gpt, 'registered_scope', return_value=True),
            patch.object(population_scope.models, '_claude', side_effect=AssertionError('unexpected model call')),
        ):
            self.assertTrue(population_scope.local_population(question))
            self.assertFalse(population_scope.local_population('Use the saved patient list. '+question))
        result = source.cohort_ed_without_inpatient(question,db,('I12.9',))
        self.assertEqual(result['answer']['evidence_tables'][0]['rows'], [[3,1]])

    def test_code_does_not_reduce_the_received_cohort_to_billing_rows(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE condition(patient_id, icd10, is_diagnosis);
            INSERT INTO condition VALUES ('a','I12.9',0),('a','I12.9',0),('b','I12.9',1),
                ('b','I13.0',1),('c','I13.0',0),('d','I12.90',1);
        """)
        question = ('In the entire received chart snapshot, how many people have I12.9, '
                    'how many have I13.0, and how many have both? Use the exact codes.')
        result = source.code_counts(question,db,('I12.9','I13.0'))
        self.assertEqual(result['answer']['evidence_tables'][0]['rows'], [[2,2,1]])

    def test_model_query_uses_only_the_requested_code_rowset_and_outcome(self):
        tables,codes = source.scope('For the exact I12.9 diagnosis cohort, count people with a potassium result.')
        self.assertEqual((tables,codes),(('measurement',),('I12.9',)))
        self.assertTrue(source.proposal('SELECT COUNT(*) FROM measurement JOIN requested_cohort USING(patient_id)',tables,codes))
        self.assertFalse(source.proposal('SELECT COUNT(*) FROM measurement JOIN condition USING(patient_id) WHERE is_diagnosis=1',tables,codes))
        self.assertFalse(source.proposal('SELECT COUNT(*) FROM measurement',tables,codes))
        self.assertEqual(source.scope('For the I12.9 diagnosis cohort, cite the note.'),((),()))

    def test_known_discharge_date_without_clock_is_in_eligible_inpatient_groups(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE visit_group(patient_id,visit_group_id,start_date,end_date,has_inpatient,
                                     discharge_known,principal_icd10,discharge_time);
            INSERT INTO visit_group VALUES ('a','1','2027-01-06','2027-01-10',1,1,'I12.9',NULL),
                ('a','2','2027-01-20','2027-01-22',1,1,'I13.0',NULL),
                ('b','3','2027-01-12','2027-01-14',1,0,'I12.9',NULL),
                ('c','4','2027-04-09','2027-04-11',1,1,'I12.9','2027-04-11T11:00:00Z');
        """)
        question = ('Among inpatient visit groups starting in 2027 with principal I12.9 and a known '
                    'discharge date, how many had a subsequent inpatient visit group for the same patient '
                    'starting 1 to 15 days after discharge? Give the numerator and denominator by index start year.')
        result = source.inpatient_return_groups(question,db)
        self.assertEqual(result['answer']['evidence_tables'][0]['rows'],[['2027',2,1]])

    def test_readmission_worded_window_binds_only_the_index_start_year(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE visit_group(patient_id,visit_group_id,start_date,end_date,has_inpatient,
                                     discharge_known,principal_icd10);
            INSERT INTO visit_group VALUES
                ('a','1','2028-12-22','2028-12-28',1,1,'A41.9'),
                ('a','2','2029-01-11','2029-01-14',1,1,'I50.22'),
                ('b','3','2028-04-01','2028-04-03',1,1,'A419'),
                ('b','4','2028-04-18','2028-04-20',1,1,'I50.22'),
                ('c','5','2027-07-01','2027-07-03',1,1,'A41.9'),
                ('c','6','2027-07-06','2027-07-08',1,1,'I50.22'),
                ('d','7','2028-10-01',NULL,1,0,'A41.9');
        """)
        question = ('Of 2028 principal A41.9 inpatient visit groups with known discharge dates, how many had an '
                    'inpatient visit group for the same patient starting one to fourteen days after discharge? '
                    'Give the number of eligible index groups.')
        result = source.inpatient_return_groups(question, db)
        self.assertEqual(result['answer']['evidence_tables'][0]['rows'], [['2028',2,1]])
        self.assertEqual(result['planner_receipt']['recipe']['params']['year0'], '2028')
        with (
            patch.object(population_scope.warehouse_gpt, 'registered_scope', return_value=True),
            patch.object(population_scope.models, '_claude', side_effect=AssertionError('unexpected population model call')),
        ):
            self.assertTrue(population_scope.local_population(question))
        self.assertIsNone(source.inpatient_return_groups(question.replace('2028','December 2028'), db))
        self.assertIsNone(source.inpatient_return_groups(question.replace('2028','2027 through 2029'), db))

    def test_recorded_home_disposition_counts_only_the_named_category(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE visit_group(patient_id,visit_group_id,start_date,has_inpatient,principal_icd10,disposition);
            INSERT INTO visit_group VALUES ('a','1','2029-01-06',1,'A41.9','home'),
                ('a','2','2029-09-06',1,'A419','home'),
                ('b','3','2029-07-03',1,'A41.9','home_health'),
                ('c','4','2029-04-01',1,'A41.9',NULL),
                ('d','5','2029-04-02',0,'A41.9','home'),
                ('e','6','2028-04-02',1,'A41.9','home'),
                ('f','7','2029-04-02',1,'I50.22','home');
        """)
        question = ('For principal A41.9 inpatient visit groups starting in calendar 2029, how many distinct patients '
                    'had a group with a recorded home discharge disposition? '
                    'Give the number of those groups and the total principal A41.9 inpatient groups that year.')
        home = source.inpatient_disposition_counts(question,db)
        self.assertEqual(home['answer']['evidence_tables'][0]['rows'], [[1,2,4]])
        self.assertEqual(home['planner_receipt']['recipe']['params']['disposition'], 'home')
        with (
            patch.object(population_scope.warehouse_gpt, 'registered_scope', return_value=True),
            patch.object(population_scope.models, '_claude', side_effect=AssertionError('unexpected population model call')),
        ):
            self.assertTrue(population_scope.local_population(question))
        home_health = source.inpatient_disposition_counts(question.replace('recorded home','recorded home health'),db)
        self.assertEqual(home_health['answer']['evidence_tables'][0]['rows'], [[1,1,4]])
        self.assertEqual(home_health['planner_receipt']['recipe']['params']['disposition'], 'home_health')
        self.assertIsNone(source.inpatient_disposition_counts(question+' Include rehabilitation.',db))

    def test_dispensing_exclusion_keeps_both_the_total_and_the_exclusive_subset(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE condition(patient_id,icd10,is_diagnosis);
            INSERT INTO condition VALUES ('a','I50.22',0),('b','I5022',1),('c','I50.22',1),
                ('d','I50.22',0),('e','I50.32',1);
            CREATE TABLE fill(patient_id,drug_class,fill_date);
            INSERT INTO fill VALUES ('a','arni','2028-01-01'),('a','arni','2028-12-31'),
                ('b','arni','2028-09-01'),('b','arni','2027-12-31'),('c','arni','2027-01-01'),
                ('d','mra','2028-05-02'),('e','arni','2028-05-02');
        """)
        question = ('For the exact I50.22 chart diagnosis cohort, how many distinct people had a recorded ARNI '
                    'dispensing in 2028 but none in 2027? Give the number with any ARNI dispensing in 2028 '
                    'and the cohort size.')
        answer = source.dispensing(question,db,('I50.22',))
        self.assertEqual(answer['answer']['evidence_tables'][0]['rows'], [[4,2,1]])
        empty = source.dispensing(question.replace('2028','2029'),db,('I50.22',))
        self.assertEqual(empty['answer']['evidence_tables'][0]['rows'], [[4,0,0]])
        self.assertIsNone(source.dispensing(question.replace('in 2028','in January 2028'),db,('I50.22',)))

    def test_inclusion_split_keeps_excluded_and_unknown_received_claims(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE payer_claim(payer_id,service_from,counts_in_metrics,version_status);
            INSERT INTO payer_claim VALUES ('WH-PAYER-TEST','2027-03-01',1,'current'),
                ('WH-PAYER-TEST','2027-03-02',0,'duplicate_submission'),
                ('WH-PAYER-TEST','2027-03-03',NULL,'current');
        """)
        question = ('For WH-PAYER-TEST services starting in March 2027, how many current claims count '
                    'in metrics and how many do not? Use the inclusion flag and show unknown flags separately.')
        result = source.use_of_claims(question,db)
        self.assertEqual(result['answer']['evidence_tables'][0]['rows'],
            [['Counts in metrics',1],['Does not count',1],['Unknown inclusion flag',1]])

    def test_received_claim_diagnosis_counts_code_text_in_the_requested_scope(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE payer_claim(payer_id,service_from,counts_in_metrics,principal_diagnosis_received TEXT);
            INSERT INTO payer_claim VALUES ('WH-PAYER-TEST','2028-12-01',1,'E119'),
                ('WH-PAYER-TEST','2028-12-31',1,' R69 '),
                ('WH-PAYER-TEST','2028-12-03',1,NULL),
                ('WH-PAYER-TEST','2028-12-03',1,''),
                ('WH-PAYER-TEST','2028-12-04',1,char(9,32,10)),
                ('WH-PAYER-TEST','2028-12-03',0,'I10'),
                ('WH-PAYER-TEST','2028-11-30',1,'J45909'),
                ('WH-PAYER-OTHER','2028-12-02',1,'I10');
        """)
        question = ('For WH-PAYER-TEST claims that count in metrics with services starting in December 2028, '
                    'how many claim rows have a received principal diagnosis and how many do not? Give the total too.')
        with (
            patch.object(source.store, 'connect', return_value=db),
            patch.object(source.models, '_claude', side_effect=AssertionError('unexpected model call')),
        ):
            self.assertIsNone(source.received_claim_diagnosis_counts(question+' Break down by claim type.',db))
            self.assertIsNone(source.received_claim_diagnosis_counts(question.replace('December 2028','December 2027 through 2028'),db))
            result = source.answer(question)
        self.assertEqual(result['answer']['evidence_tables'][0]['rows'], [[2,3,5]])
        self.assertEqual(result['new_paid_api_calls'], 0)

    def test_current_measurement_threshold_preserves_eligible_and_tested_cohorts(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE condition(patient_id,icd10,is_diagnosis);
            INSERT INTO condition VALUES ('a','I12.9',0),('b','I129',1),('c','I12.9',0);
            CREATE TABLE measurement(patient_id,value,unit,result_current,result_status,excluded_reason,event_date,concept);
            INSERT INTO measurement VALUES ('a',5.1,'mmol/L',1,'corrected',NULL,'2027-04-02','potassium'),
                ('a',5.2,'mmol/L',0,'final',NULL,'2027-03-02','potassium'),
                ('b',4.9,'mmol/L',1,'final',NULL,'2027-04-02','potassium'),
                ('c',9,'mmol/L',1,'final','excluded','2027-04-02','potassium');
        """)
        question = ('For the exact I12.9 chart diagnosis cohort, how many distinct patients had a recorded '
                    'nonexcluded final or corrected potassium result in 2027, and how many had at least one '
                    'such result above 5.0 mmol/L? Use current observations and report both denominators.')
        result = source.current_cohort_measurement(question,db,('I12.9',))
        self.assertEqual(result['answer']['evidence_tables'][0]['rows'],[[3,2,1]])

    def test_native_measurement_bottle_rebinds_the_lab_unit_and_threshold(self):
        with tempfile.TemporaryDirectory() as root:
            database = Path(root) / 'semantic.sqlite3'
            with closing(sqlite3.connect(database)) as db:
                db.executescript("""
                    CREATE TABLE meta(key,value);
                    INSERT INTO meta VALUES ('version','test'),('source_digest','test-source');
                    CREATE TABLE condition(patient_id,icd10);
                    INSERT INTO condition VALUES ('a','I50.32'),('b','I50.32');
                    CREATE TABLE measurement(patient_id,value,unit,result_current,excluded_reason,event_date,concept);
                    INSERT INTO measurement VALUES ('a',5.1,'mmol/L',1,NULL,'2027-04-02','potassium'),
                        ('b',1.4,'mg/dL',1,NULL,'2028-05-03','creatinine');
                """)
                question = ('For the exact I50.32 chart diagnosis cohort, how many distinct patients had any current '
                            'usable potassium in 2027, and how many had a current usable value above 5.0 mmol/L? '
                            'Give the full cohort denominator.')
                next_question = question.replace('potassium','creatinine').replace('2027','2028').replace('5.0 mmol/L','1.7 mg/dL')
                with (
                    patch.object(source.store,'path',return_value=database),
                    patch.object(source.store,'schema_version',return_value='test'),
                    patch('clinical_core.agere.clinical.evaluation.active',return_value=False),
                    bottles.bind(Path(root) / 'bottles.sqlite3'),
                ):
                    cold = source.native_workflow(question,db)
                    warm = source.native_workflow(next_question,db)
        self.assertEqual(warm['planner_receipt']['recipe']['bottle_id'],cold['planner_receipt']['saved_bottle'])
        self.assertEqual(warm['planner_receipt']['final_tier'],'bottles')
        self.assertEqual(warm['answer']['evidence_tables'][0]['rows'],[[2,1,0]])

    def test_order_totals_use_the_mapped_class_and_order_grain(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE condition(patient_id,icd10);
            INSERT INTO condition VALUES ('a','I12.9'),('b','I12.9');
            CREATE TABLE prescription(patient_id,record_id,ordered_date,fills_received);
            INSERT INTO prescription VALUES ('a','ord1','2027-02-04',2),('a','ord2','2027-03-01',NULL),
                ('b','ord3','2027-01-05',1);
            CREATE TABLE medication(patient_id,record_id,drug_class);
            INSERT INTO medication VALUES ('a','ord1','mra'),('a','ord1','mra'),('a','ord2','mra'),
                ('b','ord3','arni');
        """)
        question = ('For 2027 prescription orders in the exact I12.9 cohort, count MRA orders with a '
                    'linked fill and orders with no received linked fill. Give the total orders as well.')
        result = source.linked_cohort_orders(question,db,('I12.9',))
        self.assertEqual(result['answer']['evidence_tables'][0]['rows'],[[2,1,1]])
        result = source.linked_cohort_orders(question.replace('MRA','SGLT2 inhibitor'),db,('I12.9',))
        self.assertEqual(result['answer']['evidence_tables'][0]['rows'],[[0,0,0]])

    def test_tested_and_inclusive_threshold_share_the_same_window(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE condition(patient_id,icd10);
            INSERT INTO condition VALUES ('a','I12.9'),('b','I12.9'),('c','I12.9'),('d','I12.9');
            CREATE TABLE measurement(patient_id,value,unit,result_current,result_status,excluded_reason,event_date,concept);
            INSERT INTO measurement VALUES ('a',140,'mm[Hg]',1,'final',NULL,'2027-04-02','systolic_bp'),
                ('a',150,'mmHg',1,'final',NULL,'2027-04-04','systolic_bp'),
                ('b',190,'mmHg',1,'final',NULL,'2026-04-02','systolic_bp'),
                ('b',123,'mmHg',1,'final',NULL,'2027-04-03','systolic_bp'),
                ('c',180,'mmHg',1,'final','excluded','2027-04-02','systolic_bp'),
                ('d',1.4,'mg/dL',1,'final',NULL,'2027-03-02','creatinine');
        """)
        question = ('For patients in the I12.9 chart cohort, how many had any current usable systolic blood pressure '
                    'in 2027 and how many ever had one at or above 140 mmHg? Show the tested count and total eligible people.')
        result = source.current_cohort_measurement(question,db,('I12.9',))
        self.assertEqual(result['answer']['evidence_tables'][0]['rows'],[[4,2,1]])
        question = ('In the exact I12.9 chart diagnosis cohort, how many people had a current final creatinine result '
                    'during calendar 2027, and how many had none? Report the cohort denominator.')
        result = source.current_cohort_measurement(question,db,('I12.9',))
        self.assertEqual(result['answer']['evidence_tables'][0]['rows'],[[4,1,3]])

    def test_current_measurements_count_people_on_distinct_dates_including_problem_lists(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE condition(patient_id,icd10,is_diagnosis);
            INSERT INTO condition VALUES ('a','I50.32',1),('b','I5032',NULL),('c','I50.32',0),('d','I50.22',1);
            CREATE TABLE measurement(patient_id,value,unit,result_current,result_status,excluded_reason,event_date,concept);
            INSERT INTO measurement VALUES
                ('a',4.3,'mmol/L',1,'final',NULL,'2027-01-02','potassium'),
                ('a',4.4,'mmol/L',1,'final',NULL,'2027-01-02','potassium'),
                ('a',4.4,'mmol/L',0,'final',NULL,'2027-01-03','potassium'),
                ('b',4.2,'mmol/L',1,'corrected',NULL,'2027-01-03','potassium'),
                ('b',4.3,'mmol/L',1,'final',NULL,'2027-02-01','potassium'),
                ('c',NULL,'mmol/L',1,'final',NULL,'2027-01-03','potassium'),
                ('d',4.2,'mmol/L',1,'final',NULL,'2027-01-03','potassium'),
                ('a',1.3,'mg/dL',1,'final',NULL,'2027-01-02','creatinine'),
                ('b',1.7,'mg/dL',1,'final',NULL,'2027-01-03','creatinine');
        """)
        question = ('For the exact I50.32 chart diagnosis cohort, how many distinct people had a current usable '
                    'potassium result on at least two different dates during 2027? Give the cohort size and '
                    'how many had a result on any date in 2027.')
        result = source.current_cohort_measurement(question,db,('I50.32',))
        self.assertEqual(result['answer']['evidence_tables'][0]['rows'], [[3,2,1]])
        threshold = ('In the exact I50.32 chart diagnosis cohort, how many distinct people had a current usable '
                     'creatinine result in 2027, and how many had one above 1.5 mg/dL? Give both counts and the eligible cohort denominator.')
        result = source.current_cohort_measurement(threshold,db,('I50.32',))
        self.assertEqual(result['answer']['evidence_tables'][0]['rows'], [[3,2,1]])
        self.assertEqual(source.exact_chart_code(question), 'I50.32')
        self.assertIsNone(source.exact_chart_code(question+' Exclude problem-list entries.'))

    def test_current_qualifying_results_deliver_the_full_cohort_split(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE condition(patient_id,icd10);
            INSERT INTO condition VALUES ('a','I12.9'),('b','I12.9'),('c','I12.9');
            CREATE TABLE measurement(patient_id,value,unit,result_current,result_status,excluded_reason,event_date,concept);
            INSERT INTO measurement VALUES ('a',1.1,'mg/dL',1,'amended',NULL,'2027-04-02','creatinine'),
                ('a',1.3,'mg/dL',0,'final',NULL,'2027-04-01','creatinine'),
                ('b',1.2,'mg/dL',1,'preliminary',NULL,'2027-04-02','creatinine'),
                ('c',1.4,'mg/dL',1,'corrected',NULL,'2027-04-03','creatinine');
        """)
        question = ('In the exact I12.9 chart diagnosis cohort, how many people had a current final, corrected, '
                    'or amended creatinine result in 2027? Give the total cohort size and the number without such a result.')
        result = source.current_cohort_measurement(question, db, ('I12.9',))
        table = result['answer']['evidence_tables'][0]
        self.assertEqual(table['columns'], ['eligible_patients', 'patients_with_result', 'patients_without_result'])
        self.assertEqual(table['rows'], [[3,2,1]])
        self.assertIsNone(source.current_cohort_measurement(
            question + ' Explain why each test was ordered.', db, ('I12.9',)))

    def test_claim_version_counts_keep_the_inclusion_flag_in_each_group(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE payer_claim(payer_id,service_from,counts_in_metrics,version_status);
            INSERT INTO payer_claim VALUES ('WH-PAYER-TEST','2027-03-01',1,'current'),
                ('WH-PAYER-TEST','2027-03-02',0,'current'),
                ('WH-PAYER-TEST','2027-03-02',0,'duplicate_submission'),
                ('WH-PAYER-TEST','2027-03-03',NULL,NULL),
                ('WH-PAYER-OTHER','2027-03-03',1,'current');
        """)
        question = ('For WH-PAYER-TEST claims with service starts in March 2027, give counts by received claim version '
                    'status and separately how many in each status count in metrics. Include missing version statuses if any.')
        paraphrase = ('Among received WH-PAYER-TEST claims with service starts in March 2027, give received claim counts '
                      'and counts included in metrics for each recorded version status.')
        for wording in (question, paraphrase):
            result = source.claim_versions_in_metrics(wording,db)
            self.assertEqual(result['answer']['evidence_tables'][0]['rows'],
                [['Missing version status',1,0],['current',2,1],['duplicate_submission',1,0]])


if __name__=='__main__':
    unittest.main()
