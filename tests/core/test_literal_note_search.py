import json
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

from clinical_core.agere.tiered import primary_findings


class LiteralNoteSearchTests(unittest.TestCase):
    def test_scan_keeps_all_rows_and_shows_unreadable_notes_separately(self):
        ask = ('How many received clinical notes dated in 2028 contain the exact phrase “Assessment and plan” '
               'and how many distinct patients match? Use a case-sensitive search.')
        matching = {'text':'Before. Assessment and plan. After.'}
        different_case = {'text':'assessment and plan.'}
        rows = [(f'r{i}',f'p{i%75}','2028-07-01','notes',json.dumps(matching)) for i in range(170)]
        rows.extend([('empty','p1','2028-06-01','notes','{}'),
                     ('lower','p2','2028-09-01','notes',json.dumps(different_case)),
                     ('early','p3','2027-12-31','notes',json.dumps(matching)),
                     ('scan','p4','2028-01-01','scanned_documents',json.dumps(matching))])
        with closing(sqlite3.connect(':memory:')) as db, patch.object(primary_findings.store,'as_of',return_value='2030-01-01'):
            db.execute('CREATE TABLE record (record_id,patient_id,event_date,stream,payload)')
            db.executemany('INSERT INTO record VALUES (?,?,?,?,?)',rows)
            answer = primary_findings.literal_note_counts(ask,db)['answer']
            self.assertEqual(answer['status'],'partial')
            self.assertEqual(answer['evidence_tables'][0]['rows'],[[172,171,170,75]])
            self.assertEqual(len(answer['evidence_tables'][1]['rows']),5)
            self.assertTrue(all('Assessment and plan' in row[2] for row in answer['evidence_tables'][1]['rows']))
            self.assertIsNone(primary_findings.literal_note_counts(ask+' Only count patients with diabetes.',db))
            contained = ('How many received notes dated from 2028-05-03 through 2028-08-05 contained the '
                         'case-sensitive phrase “Assessment and plan”, and how many distinct patients matched?')
            answer = primary_findings.literal_note_counts(contained,db)['answer']
            self.assertEqual(answer['evidence_tables'][0]['rows'],[[171,170,170,75]])

            bounded = ('Count warehouse notes with the exact case-sensitive wording “assessment and plan” '
                       'for event dates between 2028-08-21 and 2028-09-04. '
                       'Also give the count of people those notes cover.')
            result = primary_findings.literal_note_counts(bounded, db)['answer']
            self.assertEqual(result['status'], 'answered')
            self.assertEqual(result['evidence_tables'][0]['rows'], [[1, 1, 1, 1]])
            self.assertEqual(result['evidence_tables'][1]['rows'][0][:2], ['lower', '2028-09-01'])
            empty = primary_findings.literal_note_counts(bounded.replace('2028-09-04', '2028-08-30'), db)['answer']
            self.assertEqual(empty['evidence_tables'][0]['rows'], [[0, 0, 0, 0]])
