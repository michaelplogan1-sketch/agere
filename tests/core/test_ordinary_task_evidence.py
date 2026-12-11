"""Owner-scoped plain-language operations and reusable native recipes."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from clinical_core.agere.tiered import bottles, chart_task_evidence, structured_workflows, warehouse_task_evidence


class OrdinaryTaskEvidenceTest(unittest.TestCase):
    def test_native_template_supports_two_slots_with_equal_dates(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'claims.sqlite3'
            sql = 'SELECT :start AS start, :end AS end, :cutoff AS cutoff'
            params = dict(start='2033-01-01',end='2033-01-31',cutoff='2033-01-31')
            template = 'received ledger start {start} end {end} cutoff {cutoff}'
            canonical = template.format_map(params)
            provenance = dict(question=canonical, model='native_sql', native_workflow='signed_ledger/1',
                              native_workflow_source=str(path.resolve()))
            book = bottles.Bottles(Path(directory)/'bottles.sqlite3')
            with (patch.object(bottles.store,'path',return_value=path),
                  patch.object(bottles.store,'schema_version',return_value='fixture'),
                  patch.object(bottles.store,'data_version',return_value='fixture'),
                  closing(book.db)):
                recipe = dict(sql=sql,params={key:dict(type='text',value=value) for key,value in params.items()},
                              question_template=template,rebind=tuple(params))
                key,reason = book.add(canonical,recipe,{'ok':True},provenance,status='validated_native')
                self.assertIsNotNone(key,reason)
                next_window = dict(start='2033-02-01',end='2033-02-28',cutoff='2033-02-28')
                plan = structured_workflows.Workflow('signed_ledger/1',sql,next_window)
                matched,bound = book.match(template.format_map(next_window),statuses=('validated_native',),
                                           native_workflow=plan)
                self.assertEqual(matched['id'],key)
                self.assertEqual(bound,next_window)
                with patch.object(bottles.store,'path',return_value=path.with_name('other.sqlite3')):
                    self.assertIsNone(book.match(template.format_map(next_window),statuses=('validated_native',),
                                                 native_workflow=plan))

    def test_follow_up_is_a_completed_visit_in_the_requested_window(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript("""
                CREATE TABLE stay(patient_id,admit_date,discharge_date,organization_id,type,discharge_known);
                INSERT INTO stay VALUES ('A','2032-05-01','2032-05-04','X','inpatient',1),
                    ('B','2032-05-01','2032-05-04','X','inpatient',1);
                CREATE TABLE visit(patient_id,type_concept,status,available_date,event_date);
                INSERT INTO visit VALUES ('A','primary_care_visit','completed','2032-05-11','2032-05-11'),
                    ('B','primary_care_visit','completed','2032-06-01','2032-05-08'),
                    ('B','primary_care_visit','booked','2032-05-08','2032-05-08');
            """)
            window = dict(start='2032-05-01',end='2032-05-31',cutoff='2032-05-31')
            question = 'how many inpatient discharges had a completed primary care visit within seven calendar days after discharge?'
            _,sql,params,_,_ = warehouse_task_evidence.discharge(question,window)
            self.assertEqual(db.execute(sql,params).fetchall(),[(2,1)])
            self.assertIsNone(warehouse_task_evidence.discharge(question+' give the admitting diagnosis too',window))

    def test_compound_claim_requires_the_same_members_lab_and_original_header(self):
        window = dict(start='2032-05-01',end='2032-05-31',cutoff='2032-05-31')
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript("""
                CREATE TABLE payer_claim(record_id,payer_claim_id,final_status,principal_diagnosis_received,
                    patient_id,last_available_date,service_from,first_available_date);
                INSERT INTO payer_claim VALUES ('header','XYZ-44','paid','I10','A','2032-05-30','2032-05-03','2032-05-30');
                CREATE TABLE measurement(patient_id,record_id,concept,value REAL,unit,event_date,
                    available_date,result_current,excluded_reason);
                INSERT INTO measurement VALUES ('B','other-lab','hba1c',7.1,'%','2032-05-20','2032-05-21',1,NULL),
                    ('A','correct-lab','hba1c',8.2,'%','2032-05-20','2032-05-21',1,NULL),
                    ('A','superseded','hba1c',9.1,'%','2032-05-20','2032-05-21',0,NULL),
                    ('A','future','hba1c',6.6,'%','2032-05-28','2032-06-21',1,NULL);
            """)
            question = 'Was claim XYZ-44 paid and what was the member’s A1c? Show me the claim header and lab result.'
            _,sql,params,_,_ = warehouse_task_evidence.single_claim(question.replace('’',"'"),db,window)
            self.assertEqual(db.execute(sql,params).fetchall(),
                             [('header','XYZ-44','paid','correct-lab',8.2,'%','2032-05-20')])

    def test_a_note_model_cannot_drop_the_booked_visit(self):
        with tempfile.TemporaryDirectory() as directory:
            chart = Path(directory)/'chart.sqlite3'
            lines = ['Nephrology accepted the referral.','The office booked May 17 at 10:30.',
                     'No completed nephrology visit is documented.']
            with closing(sqlite3.connect(chart)) as db:
                db.execute('CREATE TABLE record(record_id,patient_id,stream,event_date,payload)')
                db.execute('INSERT INTO record VALUES (?,?,?,?,?)',('note1','A','notes','2032-05-13',
                    json.dumps(dict(text=' '.join(lines),source_document_title='Referral follow-up note'))))
                db.commit()
            q = 'Before I call nephrology, did the patient already go or is it booked? Where is that documented?'
            with (patch.dict('os.environ',{'AGERE_TIERED_LOCAL':'off'}),
                  patch('clinical_core.agere.tiered.medgemma_evidence.checked',return_value=[(lines[2],'note1',lines[2])]),
                  patch.object(chart_task_evidence.exact_note,'deliver',
                               return_value={'planner_receipt':{}}) as render):
                self.assertIsNotNone(chart_task_evidence.narrative(q,'A',chart,[]))
                rendered = render.call_args.args[4]['findings']
                self.assertEqual([item['sources'][0]['quote'] for item in rendered],lines)
                self.assertIn('Cite the original note.',render.call_args.args[0])
                self.assertIsNone(chart_task_evidence.narrative(q+' Cite DocumentReference/another-original.','A',chart,[]))

    def test_two_administrations_on_same_day_cannot_resolve_from_time_label_alone(self):
        q = 'Was the morning metformin dose held?'
        rows = [('MedicationAdministration/1','metformin','2031-01-01T09:00:00Z'),
                ('MedicationAdministration/2','metformin','2031-01-01T21:00:00Z')]
        self.assertIsNone(chart_task_evidence._drug_from_rows(q,rows))
