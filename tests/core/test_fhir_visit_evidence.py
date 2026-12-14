import base64
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from clinical_core.agere.onboarding.workspace import Workspace
from clinical_core.agere.tiered import fhir_visit_evidence, store


class FhirVisitEvidenceTests(unittest.TestCase):
    @patch.dict('os.environ', {'AGERE_TIERED_LOCAL': 'off', 'AGERE_MEDGEMMA_CLINICAL_READING': 'off'})
    def test_endoscopy_question_selects_original_plan_with_abbreviations(self):
        passage='EGD and colonoscopy, same session, in the hospital endoscopy unit.'
        note=fhir_visit_evidence.ed.Record('plan','notes','2038-05-03',{
            'source_document_id':'DocumentReference/gi-plan','source_document_title':'GI consultation',
            'text':f'History\nThe patient requested a morning slot.\n\nPlan\n{passage}',
        })
        question='Which endoscopies were planned together and where?'
        self.assertTrue(fhir_visit_evidence.CLINICAL_READ.search(question))
        self.assertIn(passage,fhir_visit_evidence.extract_note(question,note,[]))

    @patch.dict('os.environ', {'AGERE_TIERED_LOCAL': 'off', 'AGERE_MEDGEMMA_CLINICAL_READING': 'off'})
    def test_scopes_dated_note_ct_and_paired_observations_without_ids(self):
        day = '2038-05-03'
        patient = {'reference': 'Patient/visit-fixture'}
        visit = {'reference': 'Encounter/visit-current'}

        def resource(kind, identifier, **details):
            return {'resourceType': kind, 'id': identifier, 'subject': patient, **details}

        def encounter(identifier, date):
            return resource('Encounter', identifier, status='finished', period={'start': f'{date}T10:00:00Z'},
                            **{'class': {'code': 'AMB'}})

        def signed_note(identifier, visit_ref, date, body):
            return resource('DocumentReference', identifier, status='current', date=f'{date}T16:00:00Z',
                            context={'encounter': [visit_ref]}, description='Specialty visit note',
                            content=[{'attachment': {'contentType': 'text/plain',
                                                     'data': base64.b64encode(body.encode()).decode()}}])

        def lab(identifier, code, label, value, unit, reference, date):
            return resource('Observation', identifier, status='final', encounter=reference,
                            issued=f'{date}T17:00:00Z', effectiveDateTime=f'{date}T15:00:00Z',
                            category=[{'coding': [{'code': 'laboratory'}]}],
                            code={'text': label, 'coding': [{'system': 'http://loinc.org', 'code': code}]},
                            valueQuantity={'value': value, 'unit': unit})

        old = {'reference': 'Encounter/visit-old'}
        old_day = '2037-04-12'
        entries = [
            {'resourceType': 'Patient', 'id': 'visit-fixture', 'name': [{'text': 'Synthetic Specialty Patient'}],
             'active': True, 'birthDate': '1975-01-01'},
            encounter('visit-current', day), encounter('visit-old', old_day),
            signed_note('current-note', visit, day,
                        'Review\nThe April 2037 images showed left hip joint-space loss, matching the exam.'),
            signed_note('other-note', old, old_day, 'Review\nBoth hips had mild cartilage changes.'),
            lab('lab-platelets', '777-3', 'Platelets', 102, '10*3/uL', visit, day),
            lab('lab-inr', '6301-6', 'INR', 1.1, '', visit, day),
            lab('other-inr', '6301-6', 'INR', 1.9, '', old, old_day),
            resource('DiagnosticReport', 'dated-ct', status='final', encounter=visit, issued=f'{day}T18:00:00Z',
                     code={'text': 'CT hip'}, conclusion='Left hip joint-space loss without acute fracture.'),
        ]

        with TemporaryDirectory() as directory:
            root = Path(directory)
            export = root/'export'
            export.mkdir()
            (export/'bundle.json').write_text(json.dumps({'resourceType': 'Bundle', 'type': 'collection',
                                                         'entry': [{'resource': row} for row in entries]}))
            workspace = Workspace.create('FHIR specialty test', str(export), root=root/'workspaces', as_of=day)
            self.assertTrue(workspace.run(through='canonical')['verification'])
            override = store.DB_OVERRIDE.set(workspace.semantic_path)
            try:
                cases = (
                    ('According to the May 3, 2038 specialty note, what did the April 2037 images show?',
                     ('left hip joint-space loss',), {'DocumentReference/current-note'}),
                    ('What were the platelet count and INR in the May 3, 2038 work-up?',
                     ('Platelets measured 102', 'INR measured 1.1'), {'Observation/lab-platelets', 'Observation/lab-inr'}),
                    ('What did the May 3, 2038 hip CT report?',
                     ('without acute fracture',), {'DiagnosticReport/dated-ct'}),
                )
                for question, expected, sources in cases:
                    with self.subTest(question=question):
                        response = fhir_visit_evidence.answer(question)
                        self.assertIsNotNone(response)
                        self.assertEqual(response['answer']['status'], 'answered')
                        self.assertEqual(response['new_paid_api_calls'], 0)
                        self.assertEqual({row['source_id'] for row in response['record_citations']['sources']}, sources)
                        for phrase in expected:
                            self.assertIn(phrase, response['answer']['headline'])
                partial = fhir_visit_evidence.answer('What were the platelet count and INR in the April 12, 2037 work-up?')
                self.assertEqual(partial['answer']['status'], 'partial')
                self.assertEqual(partial['new_paid_api_calls'], 0)
                self.assertIn('did not establish a final platelet result', partial['answer']['headline'])
            finally:
                store.DB_OVERRIDE.reset(override)
