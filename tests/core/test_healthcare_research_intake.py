import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from clinical_core.agere.clinical import healthcare_learning, learning, local_compiler, vbc_knowledge
from clinical_core.agere.tiered import knowledge


class HealthcareResearchIntake(TestCase):
    def test_approved_clinical_catalog_is_available(self):
        self.assertTrue(knowledge.concepts())
        self.assertEqual({row['id'] for row in knowledge.served()},
                         {row['id'] for row in knowledge.concepts()})
        for concept in knowledge.served():
            self.assertEqual(knowledge.review_of(concept)['hash'], knowledge.content_hash(concept))

    def test_bulk_teaching_is_idempotent_and_separate_from_user_feedback(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)
            first = healthcare_learning.teach(path)
            self.assertGreater(first['entries'], 40)
            self.assertEqual(first['inserted'], first['fact_bottles'])
            self.assertEqual(healthcare_learning.teach(path)['inserted'], 0)
            with sqlite3.connect(path / 'learning.sqlite3') as db:
                self.assertEqual(db.execute('SELECT count(*) FROM corrections').fetchone()[0], 0)
            question = 'Explain Gravity SDOH referral and follow-through.'
            self.assertEqual({row['origin'] for row in healthcare_learning.context(path, question)}, {'research_catalog'})
            learning.record_correction(path, question, 'Check whether service receipt was documented.')
            self.assertEqual(healthcare_learning.context(path, question), [])
            self.assertTrue(healthcare_learning.context(path, 'Explain portable cohort validation using CohortDiagnostics.'))

    def test_research_context_uses_roles_and_keeps_data_questions_out_of_explanation_route(self):
        question = 'Explain DA Vinci DTR and prior authorization documentation.'
        response = healthcare_learning.knowledge_context(question)
        entry = next(row for row in response['facts'] if row['id'] == 'research-prior-auth-interoperability')
        self.assertTrue(all(source['role'] == 'public_specification' for source in entry['citations']))
        self.assertTrue(healthcare_learning.reader_context(question))
        self.assertIsNone(local_compiler._knowledge_question('How many of our patients had documented Gravity SDOH referral completion?'))
        self.assertEqual(healthcare_learning.matching('Explain the 2025 CMS165v14 measurement.'), [])

    def test_research_replay_rebinds_structured_facts_without_adding_unbound_display_claims(self):
        query = {'query': 'What denial reason must an impacted payer provide under CMS-0057-F in 2026?'}
        before = vbc_knowledge.execute(query)
        with TemporaryDirectory() as folder:
            path = Path(folder)
            healthcare_learning.teach(path)
            after = vbc_knowledge.execute(query, learning_path=path)
        self.assertTrue(after['answered'])
        self.assertEqual(before['answer'], after['answer'])
        self.assertTrue(after['hits'][0]['facts']['denial_reason_required'])
        self.assertEqual(after['learning']['verified_rules'][0]['origin'], 'research_catalog')

    def test_named_public_reference_survives_a_contextual_question(self):
        question = ('For a chart design review, according to CMS Blue Button claim version and financial lineage, '
                    'which dates and record keys should an implementer keep? Include the official sources.')
        self.assertTrue(local_compiler._knowledge_question(question))
        answer = vbc_knowledge.execute({'query': question})
        self.assertTrue(answer['answered'])
        self.assertEqual(answer['hits'][0]['id'], 'research-claim-version-lineage')
        self.assertIn('https://bluebutton.cms.gov/api-documentation/implementation-guides/',
                      [source['url'] for source in answer['sources']])

    def test_citation_requests_do_not_divert_local_counts_or_personal_scores(self):
        for question in ('How many patients in our panel meet the Gravity SDOH referral criteria? Cite the source.',
                         'What was my PROMIS score? Cite the source.',
                         'For patient SYN-6B15DE74-001, report the latest PROMIS score. Cite the source.'):
            self.assertIsNone(local_compiler._knowledge_question(question))
