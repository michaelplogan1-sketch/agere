import json
import sqlite3
import tempfile
from pathlib import Path
from unittest import TestCase, mock

from clinical_core.agere.tiered import app, exact_warehouse, read, received_transactions, store


class ExactWarehouse(TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript('''
            CREATE TABLE stay (patient_id, organization_id, type, discharge_date, discharge_known);
            CREATE TABLE death (patient_id);
            CREATE TABLE clinical_note (record_id, patient_id, note_type, event_date, available_date);
            CREATE TABLE record (record_id, patient_id, available_date, payload);
            CREATE TABLE appointment (appointment_id, scheduled_date, kept, final_status);
        ''')
        clock = mock.patch.object(exact_warehouse.store, 'as_of', return_value='2030-06-01')
        clock.start()
        self.addCleanup(clock.stop)

    def test_discharge_ranking_counts_stays_and_keeps_ties(self):
        self.db.executemany("INSERT INTO stay VALUES(?,?,'inpatient',?,1)", [
            ('P-ONE1','H-1','2030-01-01'), ('P-ONE1','H-1','2030-02-02'),
            ('P-TWO2','H-2','2030-01-10'), ('P-THREE3','H-3','2030-03-31'),
            ('P-FOUR4','H-4','2030-04-01'),
        ])
        self.db.execute("INSERT INTO stay VALUES ('P-FOUR4','H-4','observation','2030-02-01',1)")
        self.db.execute("INSERT INTO stay VALUES ('P-FOUR4','H-4','inpatient','2030-02-01',0)")
        self.db.execute("INSERT INTO death VALUES ('P-THREE3')")
        q = ('Which two facilities had the most known inpatient discharges? Return organization IDs and count stays by discharge date. '
             'Include deceased patients. Use January 1 through March 31, 2030, inclusive.')
        a = exact_warehouse.discharge_ranking(q, self.db)
        self.assertEqual(a['answer']['evidence_tables'][0]['rows'], [[1,'H-1',2],[2,'H-2',1],[2,'H-3',1]])
        self.assertEqual(a['new_paid_api_calls'], 0)
        self.assertIsNone(exact_warehouse.discharge_ranking(q + ' Only for asthma patients.', self.db))
        self.assertIsNone(exact_warehouse.discharge_ranking(q.replace('through','before'), self.db))

    def test_appointment_counts_use_distinct_ids_and_final_status(self):
        self.db.executemany('INSERT INTO appointment VALUES (?,?,?,?)', [
            ('A','2030-05-20',1,'booked'), ('A','2030-05-20',1,'fulfilled'),
            ('B','2030-05-21',0,'no_show'), ('C','2030-05-21',0,'cancelled'), ('D','2030-04-03',1,'attended'),
        ])
        q = ('How many kept appointments and missed appointments were recorded in May 2030? '
             'Count appointment IDs. Treat only a final no-show as a missed appointment.')
        a = exact_warehouse.appointment_outcomes(q, self.db)
        self.assertEqual(a['answer']['evidence_tables'][0]['rows'], [[1,1]])
        self.assertEqual(a['new_paid_api_calls'], 0)

    def test_dated_note_keeps_reported_use_and_both_unconfirmed_events(self):
        self.db.execute("INSERT INTO clinical_note VALUES ('ORIGINAL','P-ONE1','prescription_followthrough','2030-04-04','2030-04-05')")
        text = 'metformin 500 mg: reports use on 9/14 days, 2 tablets remaining.\nAttendance and a new prescription remain unconfirmed.'
        self.db.execute('INSERT INTO record VALUES (?,?,?,?)', ('ORIGINAL','P-ONE1','2030-04-05',json.dumps({'text':text})))
        q = ('For P-ONE1, how often did the patient report taking metformin in the April 4, 2030 prescription follow-through note? '
             'Did the same note confirm attendance at the scheduled review or a new prescription? Quote the relevant note text.')
        a = exact_warehouse.pharmacy_note(q, self.db)
        self.assertIn('9 of 14 days', a['answer']['headline'])
        self.assertEqual(a['answer']['evidence_tables'][0]['rows'][1],
                         ['Attendance and new prescription','Attendance and a new prescription remain unconfirmed.','ORIGINAL'])
        self.assertIsNone(exact_warehouse.pharmacy_note(q.replace('metformin','insulin'), self.db))
        self.db.execute("INSERT INTO clinical_note VALUES ('DUP','P-ONE1','prescription_followthrough','2030-04-04','2030-04-05')")
        self.db.execute('INSERT INTO record VALUES (?,?,?,?)', ('DUP','P-ONE1','2030-04-05',json.dumps({'text':text})))
        self.assertIsNone(exact_warehouse.pharmacy_note(q, self.db))

    def test_dated_note_preserves_use_when_attendance_and_prescription_differ(self):
        self.db.execute("INSERT INTO clinical_note VALUES ('ORIGINAL','P-ONE1','prescription_followthrough','2030-04-04','2030-04-05')")
        question = ('For P-ONE1, how often did the patient report taking metformin in the April 4, 2030 prescription follow-through note? '
                    'Did the same note confirm attendance at the scheduled review or a new prescription? Quote the relevant note text.')
        use = 'metformin 500 mg: reports use on 9/14 days.'
        for prescription, expected in (
            ('A new prescription was not confirmed.', 'answered'),
            ('A new prescription may be issued if needed.', 'partial'),
        ):
            with self.subTest(prescription=prescription):
                self.db.execute('DELETE FROM record')
                text = f'{use}\nAttendance was confirmed.\n{prescription}'
                self.db.execute('INSERT INTO record VALUES (?,?,?,?)',
                                ('ORIGINAL','P-ONE1','2030-04-05',json.dumps({'text':text})))
                answer = exact_warehouse.pharmacy_note(question, self.db)['answer']
                self.assertEqual(answer['status'], expected)
                rows = answer['evidence_tables'][0]['rows']
                self.assertEqual(rows[:2],
                                 [['Reported use', use, 'ORIGINAL'],
                                  ['Attendance', 'Attendance was confirmed.', 'ORIGINAL']])
                if expected == 'partial':
                    self.assertEqual(len(rows), 2)
                    self.assertIn('new prescription', ' '.join(answer['missing']).lower())
                else:
                    self.assertEqual(rows[2], ['New prescription', prescription, 'ORIGINAL'])

    def test_monthly_pharmacy_ask_and_saved_group_replay(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'semantic.sqlite3'
            with sqlite3.connect(path) as db:
                db.executescript("""
                    CREATE TABLE meta(key,value);
                    INSERT INTO meta VALUES ('as_of','2030-06-01');
                    CREATE TABLE pharmacy_claim_event(patient_id,record_id,event_date,status,payer_paid_delta_cents);
                    INSERT INTO pharmacy_claim_event VALUES
                        ('P-ONE1','RX1','2030-01-09','paid',1255),
                        ('P-ONE1','RX2','2030-02-01','reversed',-1255),
                        ('P-ONE1','RX3','2030-02-02','rejected',0),
                        ('P-ONE1','RX4','2030-04-01','recouped',-1),
                        ('P-ONE1','RX5','2030-04-02','paid',NULL),
                        ('P-TWO2','RX6','2030-02-02','paid',9999),
                        ('P-ONE1','AFTER','2030-04-03','paid',5555);
                """)
            question = ('From 2030-01-01 through 2030-04-02, show net pharmacy payer spend in dollars and '
                        'the number of pharmacy claim transactions by month, using transaction event date and including reversals.')
            for extra in (' Only for patients taking metformin.', ' Also split by payer.', ' Exclude rejected transactions.'):
                self.assertIsNone(received_transactions.compile_received((question + extra).casefold()))
            with mock.patch.dict('os.environ', {'AGERE_TIERED_CORE':'on'}), store.bind_stack(Path(folder)), \
                    mock.patch.object(app, '_climb', return_value=None), \
                    mock.patch('clinical_core.agere.tiered.split.candidate', return_value=False), \
                    mock.patch('clinical_core.agere.tiered.models._claude', side_effect=AssertionError('provider call')):
                whole = app.try_answer(None, question)
                self.assertIsNotNone(whole)
                self.assertEqual(whole['answer']['evidence_tables'][0]['rows'][1], ['2030-02', 87.44, 3])
                scoped = app.try_in_cohort(None, 'For these patients, ' + question, {'patient_ids':['P-ONE1']}, 'saved')
                self.assertIsNotNone(scoped)
                rows = scoped['answer']['evidence_tables'][0]['rows']
                self.assertEqual(rows, [['2030-01',12.55,1], ['2030-02',-12.55,2],
                                        ['2030-03',0.0,0], ['2030-04',None,2]])
                self.assertEqual(scoped['answer']['status'], 'partial')
                self.assertEqual(scoped['cohort_transform']['input_patient_ids'], ['P-ONE1'])
                recipe = scoped['planner_receipt']['recipe']
                with sqlite3.connect(path) as db:
                    self.assertEqual([list(r) for r in db.execute(recipe['sql'],recipe['params'])], rows)
                empty = app.try_in_cohort(None, 'For these patients, '+question, {'patient_ids':[]}, 'empty')
                self.assertEqual(empty['cohort_transform']['input_patient_ids'], [])
                self.assertTrue(all(row[1:] == [0.0,0] for row in empty['answer']['evidence_tables'][0]['rows']))

    def test_negative_statement_screen_cannot_discard_explicit_status_extraction(self):
        doc = {'record_id':'N1','text':'Attendance remains unconfirmed.'}
        extracted = {'label':'yes','value':'unconfirmed','quote':doc['text'],'by':'llm','usd':0}
        with mock.patch.object(read, '_system_one', side_effect=AssertionError('positive-assertion screen')):
            with mock.patch.object(read, '_extract', return_value=extracted):
                value = read.extract('The note confirms attendance.', 'Whether attendance was confirmed.',
                                     doc, readers=('system1','llm'))
        self.assertEqual(value['quote'], doc['text'])

    def test_numbered_discharge_summary_quotes_the_original_followup(self):
        self.db.execute("INSERT INTO clinical_note VALUES ('ORIGINAL','P-ONE1','discharge_summary','2030-04-04','2030-04-05')")
        q = ('In the April 4, 2030 discharge summary for patient P-ONE1, what routine follow-up was requested, '
             'with whom, under what condition, and how soon? Quote the supporting sentence verbatim.')
        quote = 'Usual practice reassessment if symptoms persist; a visit is requested within 7–14 days.'
        for text in [
            f'1. Care: Resume usual care.\n2. Follow up: {quote}\n3. Medications: No changes.',
            f'CARE\nResume usual care.\n\nFOLLOW UP\n{quote}\n\nMEDICATIONS\nNo changes.',
        ]:
            with self.subTest(text=text):
                self.db.execute('DELETE FROM record')
                self.db.execute('INSERT INTO record VALUES (?,?,?,?)',
                                ('ORIGINAL','P-ONE1','2030-04-05',json.dumps({'text':text})))
                a = exact_warehouse.discharge_summary_followup(q, self.db)
                self.assertEqual(a['answer']['evidence_tables'][0]['rows'], [['ORIGINAL',quote]])
                self.assertIn('usual practice within 7–14 days if symptoms persist', a['answer']['headline'])
                self.assertEqual(a['new_paid_api_calls'], 0)

    def test_empty_extract_keeps_missing_finding_in_a_composite(self):
        outcome = {'columns':['record_id','value'],'rows':[],'final_tier':'analyst','steps':[],
                   'recipe':{'read':{'mode':'extract','statement':'The note confirms attendance.',
                                     'value':'Whether the note confirms attendance'}},
                   'validation':{'checks':[]},'documents':[],'seconds':0,'escalations':[]}
        with mock.patch('clinical_core.agere.tiered.store.portable', return_value='SELECT 1'):
            part = app._render_outcome('Did the note confirm attendance?', None, outcome)
        merged = app._combine('What did the note say?', ['Did the note confirm attendance?'], [part],
                              {'usd':0,'seconds':0,'tokens':0,'method':'known_by_code'})
        self.assertEqual(merged['answer']['status'], 'partial')
        self.assertEqual(merged['graph']['unmet_requirements'], ['Whether the note confirms attendance'])
