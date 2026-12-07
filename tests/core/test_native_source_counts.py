from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from clinical_core.agere.tiered import bottles, native_counts, store


class NativeSourceCounts(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)/'source.sqlite3'
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE meta(key,value);
            INSERT INTO meta VALUES ('as_of','2029-12-31'),('version','test-mapping');
            CREATE TABLE patient(patient_id);
            INSERT INTO patient VALUES ('a'),('b'),('c');
            CREATE TABLE problem_list_entry(patient_id,icd10,label,clinical_status);
            INSERT INTO problem_list_entry VALUES ('a','N18.31','Chronic kidney disease stage 3a','active'),
                ('b','N18.31','Chronic kidney disease stage 3a','resolved'),
                ('a','I10','Essential hypertension','active');
            CREATE TABLE measurement(record_id,patient_id,loinc,result_status,result_current,unit,value,value_censor,excluded_reason,event_date);
            INSERT INTO measurement VALUES ('1','a','4548-4','final',1,'%',8.3,NULL,NULL,'2029-06-01'),
                ('2','a','4548-4','final',1,'%',9.0,NULL,NULL,'2029-06-02'),
                ('3','b','4548-4','corrected',1,'%',10.0,NULL,NULL,'2029-06-03'),
                ('4','b','4548-4','final',1,'%',10.0,'<',NULL,'2029-06-04'),
                ('5','c','4548-4','final',1,'%',9.0,NULL,NULL,'2029-07-01');
            CREATE TABLE prescription(record_id,patient_id,drug_name,ordered_date);
            INSERT INTO prescription VALUES ('1','a','Lisinopril','2028-02-02'),('2','a','Lisinopril','2028-04-02'),
                ('3','b','Lisinopril','2029-04-02'),('4','c','Lisinopril','2029-05-02');
            CREATE TABLE encounter(record_id,patient_id,type,status,event_date);
            INSERT INTO encounter VALUES ('v1','a','emergency','completed','2029-06-01'),
                ('v2','b','emergency','cancelled','2029-06-02');
        """)
        self.db.commit()
        scoped = patch.object(store,'as_of',return_value='2029-12-31')
        scoped.start()
        self.addCleanup(scoped.stop)

    def rows(self, question):
        plan = native_counts.compile_count(question,self.db)
        self.assertIsNotNone(plan,question)
        return self.db.execute(plan.sql,plan.params).fetchall()

    def test_final_lab_threshold_preserves_grain_date_units_and_status(self):
        text = 'How many distinct patients had a final A1c result of at least 8.3% in June 2029?'
        self.assertEqual(self.rows(text),[(1,)])
        self.assertEqual(self.rows(text.replace('distinct patients had a','').replace('result of','results were')),[(2,)])
        self.assertIsNone(native_counts.compile_count(text.replace('%','mg/dL'),self.db))
        self.assertIsNone(native_counts.compile_count(text.replace('2029','2030'),self.db))
        self.assertIsNone(native_counts.compile_count(text.replace('at least 8.3%','at least 8.3% or below 4.5%'),self.db))

    def test_exact_problem_list_cohort_binds_before_event_count(self):
        self.assertEqual(self.rows('Count distinct patients with both N18.31 and I10 on their problem list.'),[(1,)])
        self.assertEqual(self.rows('Among patients with N18.31 on their problem list, how many distinct patients had a completed ED visit in June 2029?'),[(1,)])
        self.assertIsNone(native_counts.compile_count('How many patients without I10 on their problem list had a completed ED visit in June 2029?',self.db))

    def test_prescription_authorship_does_not_substitute_for_audit_time(self):
        self.assertEqual(self.rows('How many lisinopril order records were dated in 2028?'),[(2,)])
        self.assertEqual(self.rows('How many distinct patients had a lisinopril prescription dated in 2028?'),[(1,)])
        self.assertIsNone(native_counts.compile_count('How many lisinopril order records were entered in 2028?',self.db))
        self.assertIsNone(native_counts.compile_count('How many patients with I10 on their problem list had an active lisinopril prescription in 2028?',self.db))

    def test_ranked_order_months_apply_the_requested_tie_break(self):
        self.db.executemany('INSERT INTO prescription VALUES (?,?,?,?)',[
            ('5','b','Lisinopril','2028-02-09'),('6','a','Lisinopril','2028-09-19'),
            ('7','b','Lisinopril','2028-09-20'),('8','c','Lisinopril','2028-06-03')])
        text=('Which two calendar months of 2028 had the most lisinopril orders? Give both monthly counts. '
              'Use the authored order date and break ties by earliest month.')
        self.assertEqual(self.rows(text),[('2028-02',2),('2028-09',2)])
        self.assertIsNone(native_counts.compile_count(text.replace('earliest','latest'),self.db))
        self.assertIsNone(native_counts.compile_count(text.replace('authored','entered'),self.db))

    def test_promoted_native_bottle_rebinds_year_with_provenance_and_rechecks_source(self):
        question = 'How many distinct patients had a lisinopril prescription dated in 2028?'
        plan = native_counts.compile_count(question,self.db)
        self.assertIsNotNone(plan)
        recipe={'sql':plan.sql,'params':{'year':{'type':'year','value':'2028'},
                 'drug':{'type':'text','value':'lisinopril'}},'rebind':plan.rebind}
        proof={'question':question,'model':'native_counts','native_source':str(self.path.resolve())}
        bottle=bottles.Bottles(self.path.with_name('bottles.sqlite3'))
        self.addCleanup(bottle.db.close)
        with patch.object(store,'path',return_value=self.path), patch.object(store,'schema_version',return_value='fixture'), patch.object(
            store,'data_version',return_value=None), patch.object(store,'connect',side_effect=lambda:sqlite3.connect(self.path)):
            identifier,reason=bottle.add(question,recipe,{'ok':True},proof)
            self.assertIsNone(reason)
            self.assertIsNone(bottle.match(question))
            row=bottle.details(identifier)
            self.assertTrue(bottle.record_review(identifier,row['review_key'],{'verdict':'confirmed','model':'fixture-reviewer'},
                                                 {'sql':"SELECT count(DISTINCT patient_id) FROM prescription WHERE ordered_date LIKE '2028-%'"}))
            self.assertEqual(bottle.set_status(identifier,'promoted'),'promoted')
            found,bindings=bottle.match(question.replace('2028','2029'))
            self.assertEqual(bindings,{'year':'2029','drug':'lisinopril'})
            self.assertEqual(self.db.execute(found['sql'],bindings).fetchall(),[(2,)])
            self.assertIsNone(bottle.match(question.replace('lisinopril','furosemide')))
            self.assertIsNone(bottle.match(question.replace('2028','2030')))
            with patch.object(store,'path',return_value=self.path.with_name('other.sqlite3')):
                self.assertIsNone(bottle.match(question))
