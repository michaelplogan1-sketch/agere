import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from clinical_core.agere.clinical import healthcare_learning, local_compiler, research_archive, vbc_knowledge
from clinical_core.agere.model_policy import application_runtime


class ResearchArchiveTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.source = Path(temp.name) / 'research-note.md'
        self.archive = Path(temp.name) / 'archive.json'
        env = patch.dict('os.environ', {'AGERE_RESEARCH_ARCHIVE': str(self.archive)})
        env.start()
        self.addCleanup(env.stop)

    def write_archive(self, result):
        self.source.write_text('# Guarded decision reuse\n\n' + result)
        self.archive.write_text(json.dumps({
            'schema': research_archive.VERSION, 'captured_on': '2026-12-07',
            'documents': [research_archive.document('November research/Decision reuse.md', self.source)],
        }))

    def test_archive_request_retrieves_the_excerpt_and_tracks_archive_changes(self):
        self.write_archive('Replay a guarded decision only when the source schema and measure version agree.')
        q = 'What did our research say about guarded decision reuse?'
        plan, _ = local_compiler._knowledge_question(q)
        params = plan['nodes'][0]['parameters']
        self.assertEqual(params['topic'], research_archive.TOPIC)
        answer = vbc_knowledge.execute(params)
        self.assertTrue(answer['answered'])
        self.assertIn('measure version', answer['answer'])
        self.assertEqual(answer['new_paid_api_calls'], 0)
        self.assertEqual(answer['sources'][0]['title'], 'November research/Decision reuse.md · Guarded decision reuse')
        first = vbc_knowledge.dependency(None, params)
        self.write_archive('Revalidate guarded decision reuse after a new ontology release.')
        self.assertNotEqual(first, vbc_knowledge.dependency(None, params))
        self.assertIn('new ontology release', vbc_knowledge.execute(params)['answer'])

    def test_patient_counts_are_not_archive_queries(self):
        q = 'How many of our patients completed follow-up according to the Agere research archive?'
        self.assertIsNone(local_compiler._knowledge_question(q))

    def test_archive_can_be_configured_by_the_local_launcher(self):
        settings = application_runtime({'runtime': {'environment': {'AGERE_RESEARCH_ARCHIVE': str(self.archive)}}})
        self.assertEqual(settings['environment']['AGERE_RESEARCH_ARCHIVE'], str(self.archive))

    def test_new_fact_is_bound_to_fhir_r4_and_declines_a_named_r5_edition(self):
        question = 'According to HL7 FHIR R4, what does a fulfilled Appointment tell us about the Encounter?'
        applicable = healthcare_learning.public_research(question)
        self.assertEqual([entry['id'] for entry in applicable], ['research-fhir-appointment-encounter'])
        future = question.replace('R4', 'R5')
        self.assertTrue(healthcare_learning.unresolved_public_edition(future))
        plan, _ = local_compiler._knowledge_question(future)
        answer = vbc_knowledge.execute(plan['nodes'][0]['parameters'])
        self.assertFalse(answer['answered'])
        self.assertEqual(answer['sources'], [])
