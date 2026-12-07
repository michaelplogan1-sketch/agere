import sqlite3
import unittest

from clinical_core.agere.tiered import clinical_packets, note_selection


class TestReturnWindowRouting(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE visit_group(patient_id, has_inpatient, discharge_known, start_date, end_date, principal_icd10)')
        self.db.executemany('INSERT INTO visit_group VALUES (?,?,?,?,?,?)', [
            ('a',1,1,'2024-12-20','2024-12-24','I50.2'),
            ('a',1,1,'2024-12-26','2024-12-28','R07'),
            ('a',1,1,'2025-01-04','2025-01-05','E11'),
            ('a',1,1,'2025-01-06','2025-01-07','R07'),
            ('b',1,1,'2023-12-28','2024-01-01','I50.1'),
            ('b',0,1,'2024-01-03','2024-01-03','R07'),
            ('c',1,0,'2024-02-03','2024-02-10','I50.1'),
        ])
        self.q = ('How many principal I50 inpatient discharges in 2024 had an inpatient return '
                  'in days 1–7 and days 8–14? Give the denominator.')

    def test_cross_year_returns_and_multiple_admissions(self):
        result, = clinical_packets.return_window_counts(self.q, self.db)
        self.assertEqual(list(result['rows'][0]),[2,1,1])
        self.assertEqual(result['columns'],['eligible_index_discharges','returns_days_1_to_7','returns_days_8_to_14'])

    def test_ordinary_diagnosis_phrasing_selects_all_returns(self):
        from clinical_core.agere.tiered import scoped_analytics
        question = self.q.replace('principal I50', 'with a principal diagnosis of I50 or J44')
        question += ' One discharge may appear in both intervals.'
        self.assertEqual(scoped_analytics.calendar_period(question), ('2024-01-01','2024-12-31'))
        self.assertEqual(scoped_analytics.calendar_period(question.replace('in 2024','in May 2024')), ('2024-05-01','2024-05-31'))
        result, = scoped_analytics.prepare(question, self.db)
        self.assertEqual(list(result['rows'][0]), [2, 1, 1])
        self.assertTrue(result['scope_check_required'])
        self.assertIn('Each discharge can count in every window', result['aggregate_description'])

    def test_only_offers_a_full_year_projection(self):
        for limited in ('in October 2024','as of 2024-10-01','in fiscal 2024'):
            self.assertEqual(clinical_packets.return_window_counts(self.q.replace('in 2024',limited),self.db),[])

    def test_empty_data_returns_zeros(self):
        result, = clinical_packets.return_window_counts(self.q.replace('I50','N18'),self.db)
        self.assertEqual(list(result['rows'][0]),[0,0,0])

    def test_bulk_read_needs_unresolved_original_clause(self):
        question = self.q + ' Which survivors lacked transportation?'
        self.assertFalse(note_selection.has_unresolved_note_clause(question,'how many',''))
        self.assertFalse(note_selection.has_unresolved_note_clause(question,'symptoms persisted','symptoms persisted'))
        self.assertTrue(note_selection.has_unresolved_note_clause(question,'lacked transportation','lacked transportation'))
        q = self.q + ' What did the notes say about delayed care?'
        self.assertTrue(note_selection.has_unresolved_note_clause(q,'What did the notes say about delayed care',''))

    def test_equivalent_document_selection_reuses_only_same_finding(self):
        rows = {'columns':['record_id'],'rows':[['a'],['b']]}
        read = {'table':1,'mode':'count','statement':'missed follow-up'}
        self.assertEqual(note_selection.read_key(read,rows),note_selection.read_key(dict(read,table=3),rows))
        self.assertNotEqual(note_selection.read_key(read,rows),note_selection.read_key(dict(read,statement='stopped medication'),rows))
        self.assertNotEqual(note_selection.read_key(read,rows),note_selection.read_key(read,dict(rows,rows=[['a']])))
