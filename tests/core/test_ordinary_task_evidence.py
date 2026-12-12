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
    def test_walk_test_keeps_each_condition_and_both_sources_for_the_delta(self):
        question=('For the ambulatory oxygen assessment, what was the saturation at rest versus walking on room air, '
                  'and how much did the walking reading change with oxygen?')
        note={'record_id':'walk-assessment','text':
            'Resting oxygen saturation was 97% on room air. Walking saturation fell to 87% on room air. '
            'Walking saturation rose to 93% on supplemental oxygen.'}
        findings=chart_task_evidence.bounded_assessment(question,note,'home_oxygen_assessment')
        self.assertEqual(len(findings),4)
        self.assertIn('+6 percentage points',findings[-1]['finding'])
        self.assertEqual([item['quote'] for item in findings[-1]['sources']],
            ['Walking saturation fell to 87% on room air.','Walking saturation rose to 93% on supplemental oxygen.'])
        note['text']+=' On repeat the walking saturation was 89% on room air.'
        self.assertIsNone(chart_task_evidence.bounded_assessment(question,note,'home_oxygen_assessment'))

    def test_procedure_call_retains_no_hold_instruction_and_requested_input(self):
        question=('Did the anticoagulation team give a hold instruction for warfarin before endoscopy? '
                  'What information did the team ask for first? Cite the call.')
        quote='The anticoagulation team gave no hold instruction and requested the planned procedure date first.'
        note={'record_id':'call','text':quote}
        findings=chart_task_evidence.bounded_assessment(question,note,'procedure_hold_call')
        self.assertEqual(findings[0]['sources'][0]['quote'],quote)
        note['text']+=' The clinician later recommended a 24 hour hold.'
        self.assertIsNone(chart_task_evidence.bounded_assessment(question,note,'procedure_hold_call'))

    def test_preliminary_report_does_not_choose_between_matching_reports(self):
        q=('Does the preliminary chest X-ray give a final assessment? '
           'What did the radiologist want done next? Cite the report.')
        def rows(*results):
            return patch.object(chart_task_evidence.primary_findings,'read',return_value=results)
        recorded=('DiagnosticReport/chest-a','Chest X-ray','Follow-up views are recommended.','2031-02-03','preliminary')
        with (patch.object(chart_task_evidence.store,'connect',side_effect=lambda **_:sqlite3.connect(':memory:')),
              patch.object(chart_task_evidence.original_chart_record,'received_fhir_resource',return_value={}) as render):
            with rows(recorded,('DiagnosticReport/chest-b','Chest X-ray','Repeat imaging is recommended.','2031-02-04','preliminary')):
                self.assertIsNone(chart_task_evidence.diagnostic_report(q,'A',[]))
            with rows(recorded,('DiagnosticReport/other','Breast ultrasound','Review is recommended.','2031-02-04','preliminary')):
                self.assertEqual(chart_task_evidence.diagnostic_report(q,'A',[]),{})
                self.assertIn('DiagnosticReport/chest-a',render.call_args.args[0])
                self.assertEqual(chart_task_evidence.diagnostic_report(
                    'Did the preliminary chest X-ray include a final impression? Cite the original report.','A',[]),{})

    def test_remittance_uses_observed_close_and_original_adjustment_records(self):
        q = ('For ACCT-18, what was the payer-paid amount we could see at the February 28, 2031 close, '
             'and what was left after the March adjustment? Cite the two payment events.')
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript("""
                CREATE TABLE payer_adjudication(record_id,payer_claim_id,patient_id,claim_status,paid_date,
                                                available_date,paid_cents,sequence,service_from);
                INSERT INTO payer_adjudication VALUES
                    ('original','ACCT-18','A','paid','2031-02-17','2031-02-23',4567,1,'2031-02-01'),
                    ('adjustment','ACCT-18','A','reversed','2031-03-02','2031-03-03',-4567,2,'2031-02-01'),
                    ('late','ACCT-18','A','paid','2031-03-08','2031-04-10',992,3,'2031-02-01'),
                    ('other-service','ACCT-19','A','reversed','2031-03-05','2031-03-06',-557,1,'2031-01-18');
            """)
            def execute(question):
                name,sql,params,_,columns=warehouse_task_evidence.received_claim_operations(question,db,'2031-03-10')
                return warehouse_task_evidence.response(question,name,columns,db.execute(sql,params).fetchall(),params)
            result=execute(q)
            self.assertIn('leaving net payer-paid USD 0.00',result['answer']['headline'])
            self.assertEqual(result['answer']['sources'],['original','adjustment'])
            takeback=execute('Which claim had a negative payment posted in March against February service, '
                             'and what amount was taken back? Point me to the remittance row, not the February bill.')
            self.assertEqual(takeback['answer']['sources'],['adjustment'])
            self.assertIn('USD 45.67',takeback['answer']['headline'])

    def test_source_note_counts_preserve_negation_and_patient_grain(self):
        note=warehouse_task_evidence.note_outcomes
        calls=[('A','a1','The nurse called and left voicemail; the patient did not answer.',1),
               ('A','a2','The care manager completed a follow-up call after discharge.',1),
               ('B','b1','The nurse scheduled a call; no call was completed as of this note.',1),
               ('C',None,None,1)]
        lead,rows=note('post_discharge_call_completion_and_attempts',calls,{'days':7})
        self.assertIn('1 distinct patients had a documented completed call and 1 had only',lead)
        self.assertEqual([r[2] for r in rows],['a1','a2','b1'])
        self.assertIsNone(note('post_discharge_call_completion_and_attempts',[*calls,('D',None,None,0)],{'days':7}))
        self.assertIsNone(note('post_discharge_call_completion_and_attempts',
                               [('A','unknown','The nurse may have completed a follow-up call.',1)],{'days':7}))
        pantry=[('A','positive','The patient reported they picked up groceries at a food pantry.'),
                ('B','negative','The social worker sent a pantry referral. The patient did not pick up food.'),
                ('C','declined','The patient declined a food pantry referral.')]
        lead,rows=note('reported_pantry_outcomes',pantry,{})
        self.assertIn('1 declined a referral',lead)
        self.assertEqual([r[1] for r in rows],['Reported pickup','Referral sent without pickup','Declined referral'])
        self.assertIsNone(note('reported_pantry_outcomes',[*pantry,('A','ambiguous','Pantry pickup was discussed.')],{}))

    def test_received_code_counts_headers_at_the_named_snapshot(self):
        question=('How many distinct February-service claims carried E119 exactly as received? '
                  'As of the March 8 snapshot, how many of those ended paid and how many ended reversed?')
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript("""
                CREATE TABLE payer_claim(payer_id,payer_claim_id,record_id,service_from,last_available_date,
                                        final_status,principal_diagnosis_received,diagnosis_codes_received);
                INSERT INTO payer_claim VALUES
                    ('payer','A','original','2031-02-12','2031-02-15','paid','E119','["E119"]'),
                    ('payer','A','duplicate','2031-02-12','2031-02-20','paid','E119','["E119"]'),
                    ('payer','B','additional','2031-02-13','2031-02-16','reversed','I10','["I10","E119"]'),
                    ('payer','C','dot','2031-02-13','2031-02-16','reversed','E11.9','["E11.9"]'),
                    ('payer','D','late','2031-02-13','2031-03-10','reversed','E119','["E119"]');
            """)
            name,sql,params,_,columns=warehouse_task_evidence.received_claim_operations(question,db,'2031-03-08')
            answer=warehouse_task_evidence.response(question,name,columns,db.execute(sql,params).fetchall(),params)['answer']
            self.assertIn('2 distinct claims',answer['headline'])
            self.assertIn('1 ended paid and 1 ended reversed',answer['headline'])
            self.assertEqual(set(answer['sources']),{'original','duplicate','additional'})
            self.assertIsNone(warehouse_task_evidence.received_claim_operations(question,db,'2031-03-12'))

    def test_admissions_by_month_use_actual_admission_and_distinct_people(self):
        counts = 'How many completed inpatient admissions and unique admitted people in May 2032 and June 2032? Use admission dates.'
        overlap = ('How many unique patients had a completed inpatient admission in both May and June 2032, '
                   'and how many had a June inpatient admission at all? Use admission dates.')
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript("""
                CREATE TABLE visit(patient_id,type_concept,status,event_date,available_date);
                INSERT INTO visit VALUES
                    ('A','inpatient_admission','completed','2032-05-02','2032-05-03'),
                    ('A','inpatient_admission','completed','2032-06-02','2032-06-03'),
                    ('A','inpatient_admission','completed','2032-06-08','2032-06-09'),
                    ('B','inpatient_admission','scheduled','2032-06-06','2032-06-05'),
                    ('C','inpatient_admission','in_progress','2032-06-09','2032-06-10'),
                    ('D','inpatient_admission','completed','2032-06-09','2032-08-10');
            """)
            for question,expected in ((counts,[('2032-05',1,1),('2032-06',2,1)]),(overlap,[(1,2)])):
                q=question.lower()
                months=warehouse_task_evidence.two_months(q)
                args=dict(start=months[0][0],end=months[1][1],cutoff='2032-06-30')
                _,sql,params,_,_=warehouse_task_evidence.admission_months(q,args,months)
                self.assertEqual(db.execute(sql,params).fetchall(),expected)
                self.assertIsNone(warehouse_task_evidence.admission_months(q+' Count observation stays too.',args,months))

    def test_diabetes_worklist_requires_diagnosis_strict_threshold_and_available_result(self):
        q=('Our May 2032 follow-up list should include only patients with a documented type 2 diabetes diagnosis '
           'and A1c over 9 percent. How many people qualify and which original results should I pull?')
        args=dict(start='2032-05-01',end='2032-05-31',cutoff='2032-06-02')
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript("""
                CREATE TABLE condition(patient_id,is_diagnosis,icd10,event_date,available_date);
                CREATE TABLE measurement(patient_id,record_id,concept,value,value_canonical,unit,unit_canonical,
                                         event_date,available_date,result_current,excluded_reason);
                INSERT INTO condition VALUES ('A',1,'E11.9','2032-05-02','2032-05-03'),
                    ('B',1,'E11.9','2032-05-03','2032-05-03'),
                    ('C',0,'E11.9','2032-05-04','2032-05-05'),
                    ('D',1,'E11.9','2032-05-05','2032-06-06');
                INSERT INTO measurement VALUES
                    ('A','exact','hba1c',9.2,9.2,'%','%','2032-05-06','2032-05-06',1,NULL),
                    ('B','boundary','hba1c',9.0,9.0,'%','%','2032-05-06','2032-05-06',1,NULL),
                    ('C','not-diagnosed','hba1c',9.5,9.5,'%','%','2032-05-06','2032-05-06',1,NULL),
                    ('D','late','hba1c',9.8,9.8,'%','%','2032-05-06','2032-05-06',1,NULL);
            """)
            name,sql,params,_,_=warehouse_task_evidence.population(q.lower(),db,args)
            self.assertEqual(name,'diagnosed_diabetes_a1c_strict_threshold')
            self.assertEqual(db.execute(sql,params).fetchall(),[('A','exact',9.2,'%','2032-05-06')])

    def test_teaching_requires_both_original_outcomes(self):
        question='Which oxygen equipment technique did they demonstrate and what did they still need teaching on? Cite the education note.'
        lines=['The patient demonstrated placing the cannula.','They could not teach back when to contact the office.']
        with tempfile.TemporaryDirectory() as directory:
            chart=Path(directory)/'chart.sqlite3'
            with closing(sqlite3.connect(chart)) as db:
                db.execute('CREATE TABLE record(record_id,patient_id,stream,event_date,payload)')
                db.execute('INSERT INTO record VALUES (?,?,?,?,?)',('teaching','A','notes','2032-05-13',
                    json.dumps(dict(text=' '.join(lines),source_document_title='Home oxygen education note'))))
                db.commit()
            with patch.object(chart_task_evidence.exact_note,'deliver',return_value={'planner_receipt':{}}) as render:
                self.assertIsNotNone(chart_task_evidence.narrative(question,'A',chart,[]))
                findings=render.call_args.args[4]['findings']
                self.assertEqual([one['sources'][0]['quote'] for one in findings],lines)
                self.assertTrue(all(one['sources'][0]['record_id']=='teaching' for one in findings))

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
