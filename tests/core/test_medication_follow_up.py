"""Medication follow-up preserves the two clocks and distinct evidence types."""
import json
import sqlite3
import unittest
from unittest.mock import patch

from clinical_core.agere.tiered import medication_follow_up as med


class MedicationFollowUp(unittest.TestCase):
    def test_fills_and_use_are_distinct_scopes(self):
        query = ('For patient P-123, review medication follow-up for metformin as of 2038-04-15. '
                 'For fills dated 2038-04-01 through 2038-04-11, report paid fills after reversals '
                 'and what the chart documents about use or barriers. Cite exact records.')
        people, bindings = med.bind(query)
        self.assertEqual(people, ['P-123'])
        self.assertEqual(bindings, dict(drug='metformin', cutoff='2038-04-15', start='2038-04-01', end='2038-04-11'))
        self.assertEqual(med.bind('What do we know? ' + query), (people, bindings))
        self.assertIsNone(med.bind(query.replace('Cite exact records.','Compute average length of stay.')))
        self.assertIsNone(med.bind(query.replace('2038-04-11','2038-04-16')))
        use = ('As of 2038-04-15, what does the chart say about whether patient P-123 '
               'started taking metformin? Cite the exact medication follow-up note.')
        self.assertEqual(med.bind(use), (['P-123'],dict(drug='metformin', cutoff='2038-04-15')))

    def test_late_reversal_changes_only_the_later_cutoff(self):
        db=sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        for table in ('record','retired_source_record'):
            db.execute(f'CREATE TABLE {table}(patient_id, record_id, stream, event_date, available_date, payload)')
        transactions=[
            ('paid','10','paid', None),
            ('reversed','17','reversed','paid'),
        ]
        for rid, available, state, reversed_id in transactions:
            payload=dict(drug_name='metformin',rx_claim_id='claim-1',claim_status=state,reverses_record_id=reversed_id)
            db.execute('INSERT INTO record VALUES (?,?,?,?,?,?)',
                       ('P-123',rid,'payer_pharmacy_claims','2038-04-09',f'2038-04-{available}',json.dumps(payload)))
        march=dict(drug='metformin',start='2038-04-01',end='2038-04-11')
        with patch.dict('os.environ', {'AGERE_BOTTLED':'off'}):
            first=med._read_patient(db,'P-123',dict(march,cutoff='2038-04-12'),[],True)
            later=med._read_patient(db,'P-123',dict(march,cutoff='2038-04-20'),[],True)
        self.assertEqual(first['active_paid_fills'],1)
        self.assertEqual(later['active_paid_fills'],0)
        self.assertEqual({r['record_id'] for r in later['claims']},{'paid','reversed'})
