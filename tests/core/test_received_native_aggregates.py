from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from clinical_core.agere.tiered import exact_warehouse,structured_source,structured_workflows


class ReceivedNativeAggregates(unittest.TestCase):
    def test_native_rollups_keep_event_and_patient_denominators_separate(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript("""CREATE TABLE utilization_event(patient_id,kind,event_date);
                CREATE TABLE fill(fill_id,patient_id,class_key,fill_date);
                CREATE TABLE drug_class_vocabulary(drug_class,class_group);
                INSERT INTO drug_class_vocabulary VALUES ('statin','lipid');
                INSERT INTO utilization_event VALUES ('p1','ed_visit','2029-02-01'),
                    ('p1','ed_visit','2029-02-02'),('p2','ed_visit','2029-02-03'),
                    ('p2','inpatient','2029-02-04'),('p3','ed_visit','2029-03-01');
                INSERT INTO fill VALUES ('f1','p1','statin','2029-02-01'),('f2','p1','statin','2029-02-12'),
                    ('f3','p2','statin','2029-02-13'),('f4','p3','mra','2029-02-01');""")
            prompts = (
                'How many ED visits and unique patients were recorded in February 2029?',
                'How many statin fills and how many distinct patients with a statin fill were recorded in February 2029?',
                'In February 2029, how many statin fills and how many unique patients with a statin fill did we observe? Count dispensing records.',
            )
            for ask in prompts:
                with self.subTest(ask=ask):
                    route = structured_workflows.compile_question(ask)
                    self.assertEqual(db.execute(route.sql,route.params).fetchone(),(3,2))
                    self.assertIsNone(structured_workflows.compile_question(ask+' Include only Medicaid.'))

    def test_net_paid_dollars_are_not_received_version_dollars(self):
        ask = ('For WH-PAYER-5, give the count of claims, total allowed dollars and total net payer paid '
               'dollars for services from 2029-02-01 through 2029-02-28.')
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript("""CREATE TABLE claim(claim_id,payer,service_date,allowed_cents,net_payer_paid_cents);
                INSERT INTO claim VALUES ('x','WH-PAYER-5','2029-02-01',12500,10000),
                    ('y','WH-PAYER-5','2029-02-04',11000,-500),('z','OTHER','2029-02-01',5000,3000),
                    ('out','WH-PAYER-5','2029-03-01',6000,4000);""")
            route = structured_workflows.compile_question(ask)
            self.assertEqual(db.execute(route.sql,route.params).fetchone(),(2,235.0,95.0))
        self.assertIsNone(structured_workflows.compile_question(ask+' Include received claim versions.'))

    def test_ed_followup_opens_the_selected_population_and_counts_people_once(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript("""CREATE TABLE utilization_event (patient_id,kind,event_date);
                INSERT INTO utilization_event VALUES ('p1','ed_visit','2029-01-01'),
                    ('p1','ed_visit','2029-12-31'),('p2','ed_visit','2028-12-31'),
                    ('p2','office','2029-01-01');""")
            with patch.object(structured_source.warehouse_gpt,'registered_scope',return_value=True), \
                    patch.object(structured_source.store,'as_of',return_value='2030-01-01'), \
                    patch.object(structured_source.store,'connect',return_value=db) as connect:
                result=structured_source.group_ed_patients('How many of them had an ED visit in 2029?',['p1','p2'])
                connect.assert_called_once_with(cohort=['p1','p2'])
                self.assertEqual(result['answer']['patient_ids'],['p1'])
                self.assertEqual(result['answer']['count'],1)
    def test_claim_lifecycle_preserves_cash_and_paid_semantics(self):
        ask='Among claims with service dates in 2030-Q3 and received principal diagnosis A41.9, how many claim IDs had a payer cash date and how many had a reversal date? Give the total principal-diagnosis claim count.'
        self.assertEqual(structured_source.scope(ask),(('claim',),()))
        with TemporaryDirectory() as directory, closing(sqlite3.connect(Path(directory)/'fixture.sqlite3')) as db:
            db.executescript("""CREATE TABLE claim (service_date TEXT, principal_diagnosis TEXT,
                first_payer_cash_date TEXT, first_reversal_date TEXT, first_paid_date TEXT);
                INSERT INTO claim VALUES ('2030-08-01','A41.9',NULL,NULL,'2030-08-12'),
                 ('2030-09-30','A419','2030-11-01','2030-12-01',NULL),
                 ('2030-10-01','A419','2030-12-01',NULL,NULL),('2030-09-01','I50.32','2030-10-10',NULL,NULL);""")
            workflow=structured_workflows.compile_question(ask)
            self.assertEqual(db.execute(workflow.sql,workflow.params).fetchall(),[(2,1,1)])
        self.assertIsNone(structured_workflows.compile_question(ask+' Include only Medicaid claims.'))

    def test_prefix_cohort_retains_problem_list_patients(self):
        ask='Among patients with a chart diagnosis whose code begins I48, how many had an apixaban or rivaroxaban dispensing in 2030? Give the total chart diagnosis cohort.'
        with TemporaryDirectory() as directory, closing(sqlite3.connect(Path(directory)/'fixture.sqlite3')) as db:
            db.executescript("""CREATE TABLE condition (patient_id TEXT, icd10 TEXT, is_diagnosis INTEGER);
                CREATE TABLE fill (patient_id TEXT, drug_name TEXT, fill_date TEXT);
                INSERT INTO condition VALUES ('recorded','I48.1',1),('problem','I48.20',NULL),('outside','I49.1',1);
                INSERT INTO fill VALUES ('problem','apixaban','2030-01-01'),('outside','rivaroxaban','2030-02-01');""")
            workflow=structured_workflows.compile_question(ask)
            self.assertEqual(db.execute(workflow.sql,workflow.params).fetchall(),[(2,1)])
        self.assertIsNone(structured_workflows.compile_question(ask+' Limit this to confirmed encounter diagnoses.'))

    def test_hba1c_threshold_counts_each_patient_once_and_keeps_denominator(self):
        ask = ('For observed current usable HbA1c results with event dates in 2030, how many distinct '
               'patients had a measurement and how many ever had a value at or above 8.0 percent?')
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript("""CREATE TABLE measurement(patient_id,concept,unit,event_date,result_current,excluded_reason,value);
                INSERT INTO measurement VALUES ('a','a1c','%','2030-01-01',1,NULL,8),
                     ('a','hba1c','percent','2030-01-02',1,NULL,8.7),
                     ('b','hba1c','%','2030-01-03',1,NULL,7),
                     ('c','hba1c','%','2030-01-03',0,NULL,11),
                     ('d','hba1c','%','2030-01-03',1,'entered-in-error',12),
                     ('e','hba1c','mmol/mol','2030-01-04',1,NULL,50),
                     ('f','a1c','%','2029-12-31',1,NULL,10);""")
            workflow = structured_workflows.compile_question(ask)
            self.assertEqual(db.execute(workflow.sql,workflow.params).fetchone(),(2,1))
        self.assertIsNone(structured_workflows.compile_question(ask+' Compare to their latest result.'))

    def test_ed_return_spans_use_known_discharge_date_and_one_count_per_index(self):
        ask = ('Among principal A41.9 inpatient visit groups starting in 2030 with a known discharge date, how many '
               'did and did not have an ED visit group for the same patient starting two through four days after discharge? '
               'Give the eligible index group count.')
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript("""CREATE TABLE visit_group
                (visit_group_id,patient_id,principal_icd10,start_date,end_date,discharge_known,has_inpatient,has_ed);
                INSERT INTO visit_group VALUES
                    ('index-a','a','A41.9','2030-03-01','2030-03-05',1,1,1),
                    ('index-b','b','A419','2030-03-01','2030-03-05',1,1,0),
                    ('index-c','c','A419','2030-03-01','2030-03-05',0,1,0),
                    ('early','a',NULL,'2030-03-06','2030-03-06',1,0,1),
                    ('valid-1','a',NULL,'2030-03-07','2030-03-07',1,0,1),
                    ('valid-2','a',NULL,'2030-03-09','2030-03-09',1,0,1),
                    ('late','b',NULL,'2030-03-10','2030-03-10',1,0,1);""")
            workflow = structured_workflows.compile_question(ask)
            self.assertEqual(db.execute(workflow.sql,workflow.params).fetchone(),(2,1,1))
        self.assertIsNone(structured_workflows.compile_question(ask+' Only count ED returns that were completed.'))
        longer=structured_workflows.compile_question(ask.replace('two through four','three through twenty-one'))
        self.assertEqual((longer.params['first'],longer.params['last']),('+3 days','+21 days'))
        self.assertEqual(exact_warehouse.rank_size('Which facility had the most known inpatient discharges in 2030? Include ties.'),1)
