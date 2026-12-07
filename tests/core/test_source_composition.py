"""Scope, coverage, and composed evidence checks for the normal Ask planner."""
import json
import os
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from clinical_core.agere.tiered import app, source_composition as composition


CUTOFF = '2030-05-27'
LAB_HEADERS = (
    'For patient SYN-P1, what were the original and corrected eGFR values and units for correction record lab-2? '
    'Separately count received payer medical claim headers for service dates 2030-05-01 through 2030-05-07 '
    'available by 2030-05-27. List each recorded claim status and cite the exact source records.'
)


def warehouse():
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE record (record_id,patient_id,stream,event_date,available_date,payload)')

    def put(identity, person, stream, available, payload):
        db.execute('INSERT INTO record VALUES (?,?,?,?,?,?)',
                   (identity, person, stream, '2030-05-01', available, json.dumps(payload)))

    original = dict(name='eGFR', value=82, unit='mL/min/1.73m2', result_status='final')
    correction = dict(original, value=78, result_status='corrected', replaces_result_record_id='lab-1')
    put('lab-1', 'SYN-P1', 'labs', '2030-05-01', original)
    put('lab-2', 'SYN-P1', 'labs', '2030-05-02', correction)
    claim = dict(service_from='2030-05-04', claim_status='paid')
    put('claim-1', 'SYN-P1', 'payer_medical_claims', CUTOFF, claim)
    put('claim-later', 'SYN-P1', 'payer_medical_claims', '2030-05-28', claim)
    put('claim-other-person', 'SYN-P2', 'payer_medical_claims', CUTOFF, claim)
    put('claim-other-period', 'SYN-P1', 'payer_medical_claims', CUTOFF, dict(claim, service_from='2030-05-08'))
    return db


class SourceCompositionTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {'AGERE_SYNTHETIC_SOURCE_COMPOSITION': 'on'}))
        self.enterContext(patch.object(composition.store, 'mapping', return_value=None))
        self.enterContext(patch.object(composition.store, 'as_of', return_value=CUTOFF))

    def answer(self, question=LAB_HEADERS, db=None):
        with patch.object(composition.store, 'connect', return_value=db or warehouse()):
            return composition.answer(question)

    def test_corrected_lab_and_claim_headers_are_independent_scoped_operations(self):
        result = self.answer()
        answer = result['answer']
        self.assertEqual(answer['status'], 'answered')
        self.assertEqual(answer['sources'], ['lab-1', 'lab-2', 'claim-1'])
        self.assertIn('Corrected eGFR was 78', answer['headline'])
        self.assertIn('1 received payer medical claim headers', answer['headline'])
        self.assertEqual([r['operation'] for r in result['planner_receipt']['capabilities']],
                         ['corrected_observation', 'claim_headers_in_window'])

    def test_missing_claim_stream_keeps_verified_observations(self):
        db = warehouse()
        db.execute("DELETE FROM record WHERE stream='payer_medical_claims'")
        answer = self.answer(db=db)['answer']
        self.assertEqual(answer['status'], 'partial')
        self.assertEqual(answer['sources'], ['lab-1', 'lab-2'])
        self.assertIn('Source stream unavailable', answer['missing'][0])

    def test_corrected_version_cannot_follow_another_patients_observation(self):
        db = warehouse()
        db.execute("UPDATE record SET patient_id='SYN-P2' WHERE record_id='lab-1'")
        question = LAB_HEADERS.replace('recorded claim status', 'recorded adjudication status')
        with patch.object(composition.system_one, 'judge_fields') as judge:
            self.assertIsNone(self.answer(question, db=db))
            judge.assert_not_called()

    def test_added_exclusion_and_unbound_date_decline(self):
        for suffix in (' Exclude paid claims.', ' Include all of 2030-04-01.', ' Does this predict another claim?'):
            self.assertIsNone(composition.plan(LAB_HEADERS + suffix, CUTOFF))

    def test_only_confirmed_typed_verdict_can_accept_ambiguous_coverage(self):
        question = LAB_HEADERS.replace('recorded claim status', 'recorded adjudication status')
        self.assertTrue(composition.plan(question, CUTOFF)[-1])
        with patch.object(composition.system_one, 'judge_fields') as judge:
            judge.return_value = {'steps': [], 'judgments': {'claim_status_meaning': {'label': 'recorded_status'}}}
            self.assertIsNone(self.answer(question))
            judge.return_value['judgments']['claim_status_meaning']['decided_by'] = 'jev'
            self.assertEqual(self.answer(question)['answer']['status'], 'answered')
            self.assertIn('unknown', judge.call_args.args[1]['claim_status_meaning']['criteria'])
            self.assertIn('corrected observations', judge.call_args.args[2][0]['text'])

    def test_normal_ask_uses_composed_plan_before_the_generic_router(self):
        with patch.dict(os.environ, {'AGERE_TIERED_CORE': 'on'}), \
                patch.object(composition.store, 'connect', return_value=warehouse()), \
                patch.object(app, '_climb') as generic:
            answer = app.try_answer(SimpleNamespace(), LAB_HEADERS)
        self.assertEqual(answer['planner_receipt']['final_tier'], 'source_composition')
        self.assertIn('claim-1', answer['answer']['sources'])
        generic.assert_not_called()

    def test_private_source_keeps_existing_route(self):
        with patch.object(composition.phi_route, 'phi_flagged', return_value=True), \
                patch.object(composition.store, 'connect') as connect:
            self.assertIsNone(composition.answer(LAB_HEADERS))
            connect.assert_not_called()


if __name__ == '__main__':
    unittest.main()
