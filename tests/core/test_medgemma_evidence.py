import unittest
from unittest.mock import patch

from clinical_core.agere.tiered import medgemma_evidence, registered_documents


class MedGemmaEvidence(unittest.TestCase):
    records = [{
        'record_id': 'note-1',
        'text': 'Orders and administration reviewed\n'
                'Current encounter orders: Ceftriaxone (active). '
                'MAR events available: Ceftriaxone at 17:05 UTC.',
    }, {'record_id': 'note-2', 'text': 'The earlier order was discontinued.'}]

    def test_span_ids_keep_original_relationship_and_source(self):
        spans = medgemma_evidence._spans(self.records)
        result = medgemma_evidence._findings({'spans': [3, 2, 2], 'complete': True}, spans)
        self.assertEqual([item[1] for item in result], ['note-1', 'note-1'])
        self.assertEqual([item[2] for item in result], [
            'Current encounter orders: Ceftriaxone (active).',
            'MAR events available: Ceftriaxone at 17:05 UTC.',
        ])
        self.assertIsNone(medgemma_evidence._findings({'spans': [2, 99], 'complete': True}, spans))
        self.assertIsNone(medgemma_evidence._findings({'spans': [True], 'complete': True}, spans))
        self.assertIsNone(medgemma_evidence._findings({'spans': [2], 'complete': False}, spans))

    def test_empty_outline_labels_are_not_evidence(self):
        original = '1. First action completed. 2. Follow-up scheduled.'
        spans = medgemma_evidence._spans([{'record_id': 'note-1', 'text': original}])
        self.assertEqual([span['text'] for span in spans.values()],
                         ['First action completed.', 'Follow-up scheduled.'])

    def test_clinical_titles_preserve_the_referred_clinician_and_role(self):
        source = 'Asked primary care physician Dr. Rivera to review the result. Physical therapy is scheduled.'
        chosen = medgemma_evidence._spans([{'record_id': 'note-1', 'text': source}])
        self.assertEqual([span['text'] for span in chosen.values()],
                         ['Asked primary care physician Dr. Rivera to review the result.', 'Physical therapy is scheduled.'])

    def test_exact_quote_still_requires_independent_coverage(self):
        quote = 'Current encounter orders: Ceftriaxone (active).'
        proposal = [(quote, 'note-1', quote)]
        trace = []
        with patch.object(medgemma_evidence, 'read', return_value=(proposal, {'status': 'proposed'})), patch.object(
                registered_documents, '_verified_claims', return_value=False):
            answer = medgemma_evidence.checked(
                'Which order was active and when was it administered?', self.records, '2026-11-24', trace)
        self.assertIsNone(answer)
        self.assertEqual(trace, [{'status': 'proposed', 'accepted': False}])

    def test_reviewed_guideline_context_is_separate_from_local_model_evidence(self):
        record = {'record_id': 'note-1', 'text': 'The note contains a single eGFR result.'}
        question = 'Does this single abnormal eGFR establish CKD chronicity?'
        with patch.dict('os.environ', AGERE_MEDGEMMA_CLINICAL_READING='on'), patch.object(
                medgemma_evidence.medgemma_model, 'configured', return_value=object()), patch.object(
                medgemma_evidence.medgemma_model, 'complete', return_value={'spans': [1], 'complete': True}) as model:
            findings, _ = medgemma_evidence.read(question, [record])
        instructions, packet = model.call_args.args[1:3]
        self.assertIn('KDIGO 2024', packet['interpretation_context'])
        self.assertIn('never with the context', instructions)
        self.assertEqual(findings, [(record['text'], record['record_id'], record['text'])])

    def test_abstaining_context_retries_original_packet_within_the_reader_budget(self):
        record = {'record_id': 'note-1', 'text': 'The partner confirmed the visit was completed.'}
        decisions = [{'spans': [], 'complete': False}, {'spans': [1], 'complete': True}]
        with patch.dict('os.environ', AGERE_MEDGEMMA_CLINICAL_READING='on'), patch.object(
                medgemma_evidence.medgemma_model, 'configured', return_value=object()), patch.object(
                medgemma_evidence.medgemma_model, 'complete', side_effect=decisions) as model:
            findings, step = medgemma_evidence.read('What does Gravity SDOH say about this completed visit?', [record])
        self.assertEqual(findings, [(record['text'], record['record_id'], record['text'])])
        first, second = model.call_args_list
        self.assertIn('interpretation_context', first.args[2])
        self.assertNotIn('interpretation_context', second.args[2])
        self.assertLess(second.kwargs['timeout'], first.kwargs['timeout'])
        self.assertEqual(step['local_attempts'], 2)

    def test_long_named_note_uses_only_original_ranked_spans_and_reviews_full_note(self):
        quote = 'The patient preferred a morning appointment.'
        text = '\n'.join([f'Source sentence {i}.' for i in range(90)] + [quote])
        records = [{'record_id': 'note-1', 'text': text}]
        steps = []
        with patch.dict('os.environ', AGERE_MEDGEMMA_CLINICAL_READING='on'), patch.object(
                medgemma_evidence.medgemma_model, 'configured', return_value=object()), patch.object(
                medgemma_evidence.medgemma_model, 'complete', return_value={'spans': [91], 'complete': True}) as model, patch.object(
                registered_documents, '_verified_claims', return_value=True) as review:
            findings = medgemma_evidence.checked(
                'What timing did the patient prefer?', records, '2026-11-24', steps,
                ranked_passages=[quote, 'Synthetic passage absent from the record.'])
        self.assertEqual(findings, [(quote, 'note-1', quote)])
        self.assertEqual(model.call_args.args[2]['spans'], [{'id': 91, 'record': 'note-1', 'text': quote}])
        self.assertEqual(review.call_args.args[1], records)
        self.assertTrue(steps[0]['ranked_packet'])

    def test_ranked_passages_keep_long_notes_bounded_even_at_low_sentence_count(self):
        evidence = 'The patient prefers a home visit.'
        text = '\n'.join(['History: ' + ('chart entry ' * 22) + '.' for _ in range(15)] + [evidence])
        records = [{'record_id': 'note-1', 'text': text}]
        with patch.dict('os.environ', AGERE_MEDGEMMA_CLINICAL_READING='on'), patch.object(
                medgemma_evidence.medgemma_model, 'configured', return_value=object()), patch.object(
                medgemma_evidence.medgemma_model, 'complete', return_value={'spans': [16], 'complete': True}) as model:
            _, step = medgemma_evidence.read('What type of visit was preferred?', records, ranked_passages=[evidence])
        self.assertTrue(step['ranked_packet'])
        self.assertEqual(model.call_args.args[2]['spans'], [{'id': 16, 'record': 'note-1', 'text': evidence}])
