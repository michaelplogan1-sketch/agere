"""Scope, coverage, and composed evidence checks for the normal Ask planner."""
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from clinical_core.agere.tiered import source_composition as composition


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
        self.enterContext(patch.object(composition.store, 'mapping', return_value=None))
        self.enterContext(patch.object(composition.store, 'as_of', return_value=CUTOFF))

    def answer(self, question=LAB_HEADERS, db=None):
        with patch.object(composition.store, 'connect', return_value=db or warehouse()):
            return composition.answer(question)

    def test_corrected_lab_and_claim_headers_are_independent_scoped_operations(self):
        question = LAB_HEADERS.replace('what were the', 'report the')
        with patch.object(composition.system_one, 'judge_fields') as judge:
            result = self.answer(question)
            judge.assert_not_called()
        answer = result['answer']
        self.assertEqual(answer['status'], 'answered')
        self.assertEqual(answer['sources'], ['lab-1', 'lab-2', 'claim-1'])
        self.assertIn('Corrected eGFR was 78', answer['headline'])
        self.assertIn('1 received payer medical claim headers', answer['headline'])
        self.assertEqual([r['operation'] for r in result['planner_receipt']['capabilities']],
                         ['corrected_observation', 'claim_headers_in_window'])

    def test_referral_and_claims_remain_independent_at_availability_cutoffs(self):
        request = (
            'For patient SYN-P1, was referral ref-1 completed? Count the received claim headers for service dates '
            'from 2030-05-01 through 2030-05-07. Use records available by CUTOFF. Cite the original records separately.')
        rows = (
            ('ref-1','SYN-P1','referrals','2030-05-01',dict(specialty='dermatology',status='sent')),
            ('scheduled','SYN-P1','referral_status_updates','2030-05-03',
             dict(referral_record_id='ref-1',status='scheduled',appointment_date='2030-05-07')),
            ('completed','SYN-P1','referral_status_updates','2030-05-12',
             dict(referral_record_id='ref-1',status='completed',completed_encounter_date='2030-05-07')),
            ('wrong-patient','SYN-P2','referral_status_updates','2030-05-04',
             dict(referral_record_id='ref-1',status='completed',completed_encounter_date='2030-05-03')),
        )
        for cutoff, finding, expected_ids, count in (
            ('2030-05-08','no documented completed visit',['ref-1','scheduled'],0),
            ('2030-05-15','completed visit on 2030-05-07',['ref-1','completed'],0),
            (CUTOFF,'completed visit on 2030-05-07',['ref-1','completed','claim-1'],1),
        ):
            with self.subTest(cutoff=cutoff):
                db = warehouse()
                db.executemany('INSERT INTO record VALUES (?,?,?,?,?,?)', [
                    (rid,patient,stream,available,available,json.dumps(payload))
                    for rid,patient,stream,available,payload in rows
                ])
                with patch.object(composition.system_one,'judge_fields') as judge:
                    answer = self.answer(request.replace('CUTOFF',cutoff),db)['answer']
                    judge.assert_not_called()
                self.assertEqual(answer['status'],'answered')
                self.assertEqual(answer['sources'],expected_ids)
                self.assertIn(finding,answer['headline'])
                self.assertIn(f'{count} received payer medical claim headers',answer['headline'])
                self.assertIn('does not establish a direct link',answer['headline'])
                if cutoff=='2030-05-08':
                    self.assertIn('appointment recorded for 2030-05-07',answer['headline'])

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
            result = self.answer(question, db=db)
            self.assertEqual(result['answer']['status'], 'partial')
            self.assertEqual(result['answer']['sources'], [])
            judge.assert_not_called()

    def test_added_exclusion_and_unbound_date_decline(self):
        for suffix in (' Exclude paid claims.', ' Include all of 2030-04-01.', ' Does this predict another claim?'):
            question = LAB_HEADERS + suffix
            self.assertIsNone(composition.plan(question, CUTOFF))
            result = self.answer(question)
            self.assertEqual(result['answer']['status'], 'partial')
            self.assertEqual(result['answer']['evidence_tables'], [])
            bound = result['planner_receipt']['source_bindings']
            self.assertEqual((bound['patient'], bound['start'], bound['end'], bound['cutoff']),
                             ('SYN-P1', '2030-05-01', '2030-05-07', CUTOFF))

    def test_only_confirmed_typed_verdict_can_accept_ambiguous_coverage(self):
        question = LAB_HEADERS.replace('recorded claim status', 'recorded adjudication status')
        self.assertTrue(composition.plan(question, CUTOFF)[-1])
        with patch.object(composition.system_one, 'judge_fields') as judge:
            judge.return_value = {'steps': [], 'judgments': {'claim_status_meaning': {'label': 'recorded_status'}}}
            withheld = self.answer(question)
            self.assertEqual(withheld['answer']['status'], 'partial')
            self.assertEqual(withheld['answer']['evidence_tables'], [])
            judge.return_value['judgments']['claim_status_meaning']['decided_by'] = 'jev'
            self.assertEqual(self.answer(question)['answer']['status'], 'answered')
            self.assertIn('unknown', judge.call_args.args[1]['claim_status_meaning']['criteria'])
            self.assertIn('corrected observations', judge.call_args.args[2][0]['text'])

    def test_compatible_standalone_ask_uses_exact_source_composition(self):
        from clinical_core.agere.tiered import app

        with (patch.dict(os.environ, {'AGERE_TIERED_CORE': 'on', 'AGERE_SYNTHETIC_SOURCE_COMPOSITION': 'on'}),
              patch.object(composition.store, 'connect', return_value=warehouse()),
              patch.object(app, '_climb') as generic):
            answer = app.try_answer(SimpleNamespace(), LAB_HEADERS.replace('what were the', 'report the'))
        self.assertEqual(answer['planner_receipt']['final_tier'], 'source_composition')
        self.assertEqual(answer['answer']['sources'], ['lab-1', 'lab-2', 'claim-1'])
        generic.assert_not_called()

    def test_private_source_cannot_enter_composition(self):
        with (patch.dict(os.environ, {'AGERE_SYNTHETIC_SOURCE_COMPOSITION': 'on'}),
              patch.object(composition.phi_route, 'phi_flagged', return_value=True),
              patch.object(composition.store, 'connect') as connect):
            self.assertFalse(composition.opted_in_candidate(LAB_HEADERS))
            self.assertIsNone(composition.answer(LAB_HEADERS))
            connect.assert_not_called()


class NativeWorkspaceLabHistoryTest(unittest.TestCase):
    def test_workspace_ask_reads_retired_lab_payload_and_current_claim(self):
        from clinical_core.agere import workspace_api
        from clinical_core.agere.onboarding.workspace import Workspace
        from clinical_core.agere.tiered import app as tiered_app

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            fhir = root / 'delivery' / 'fhir_bulk' / 'Clinic' / '2030-05'
            fhir.mkdir(parents=True)
            patient = {'resourceType': 'Patient', 'id': 'test-patient', 'active': True, 'birthDate': '1961-03-11',
                       'gender': 'female', 'name': [{'given': ['Example'], 'family': 'Fixture'}]}
            (fhir / 'Patient.ndjson').write_text(json.dumps(patient) + '\n')
            observation = {'resourceType': 'Observation', 'id': 'test-egfr',
                           'subject': {'reference': 'Patient/test-patient'}, 'effectiveDateTime': '2030-05-01T09:00:00Z',
                           'category': [{'coding': [{'system': 'http://terminology.hl7.org/CodeSystem/observation-category',
                                                     'code': 'laboratory'}]}],
                           'code': {'text': 'eGFR', 'coding': [{'system': 'http://loinc.org', 'code': '33914-3',
                                                             'display': 'eGFR'}]},
                           'identifier': [{'system': 'urn:clinic:accession', 'value': 'test-egfr'}]}
            observations = []
            for number, value, status in [(1, 82, 'final'), (2, 78, 'corrected')]:
                issued = f'2030-05-0{number}T12:00:00Z'
                observations.append({**observation, 'status': status, 'issued': issued,
                                     'meta': {'versionId': str(number), 'lastUpdated': issued},
                                     'valueQuantity': {'value': value, 'unit': 'mL/min/1.73m2',
                                                       'system': 'http://unitsofmeasure.org', 'code': 'mL/min/{1.73_m2}'}})
            (fhir / 'Observation.ndjson').write_text(''.join(json.dumps(row) + '\n' for row in observations))
            with patch.dict(os.environ, {'AGERE_GPT_WAREHOUSE_CONFIG': '', 'AGERE_SEMANTIC_DUCKDB': 'off',
                                         'AGERE_LEDGER_PATH': str(root / 'budget.sqlite3')}):
                workspace = Workspace.create('Lab history', str(root / 'delivery'), root=root, as_of='2030-05-31')
                self.assertEqual(workspace.run()['status'], 'ready')
                with sqlite3.connect(workspace.semantic_path) as db:
                    person, correction = db.execute("SELECT patient_id, record_id FROM record WHERE stream='labs'").fetchone()
                    original, = db.execute("SELECT record_id FROM retired_source_record WHERE stream='labs'").fetchone()
                    db.execute('''INSERT INTO record(record_id,patient_id,stream,event_date,available_date,payload)
                                  VALUES ('claim-1',?,'payer_medical_claims','2030-05-04','2030-05-09',?)''',
                               (person, json.dumps({'service_from': '2030-05-04', 'claim_status': 'paid'})))
                question = (LAB_HEADERS.replace('SYN-P1', person).replace('lab-2', correction)
                            .replace('what were the', 'report the').replace(CUTOFF, '2030-05-31'))
                with patch.object(tiered_app, 'try_answer', side_effect=AssertionError('general planner called')):
                    status, reply = workspace_api.handle('POST', '/api/workspaces/lab-history/ask',
                                                         {'question': question}, root=root)
            self.assertEqual(status, 200, reply)
            self.assertEqual(reply['status'], 'answered', (reply['headline'], reply['missing']))
            self.assertIn('Original eGFR was 82', reply['headline'])
            self.assertIn('Corrected eGFR was 78', reply['headline'])
            self.assertEqual(reply['result']['answer']['sources'], [original, correction, 'claim-1'])
            self.assertEqual(reply['new_paid_api_calls'], 0)


if __name__ == '__main__':
    unittest.main()
