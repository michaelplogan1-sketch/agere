from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from clinical_core.agere.tiered.prediction_evidence import OP, answer


class PredictionEvidenceAsk(unittest.TestCase):
    def test_current_source_without_report_shows_dependency(self):
        with TemporaryDirectory() as directory:
            result = answer('Can Agere predict appointment attendance from the current warehouse?', Path(directory))
        self.assertEqual(result['planner_receipt']['final_tier'], OP)
        self.assertEqual(result['answer']['status'], 'partial')
        self.assertEqual(result['planner_receipt']['evidence_checklist']['items'][0]['status'], 'missing')
        self.assertEqual(result['new_paid_api_calls'], 0)

    def test_unbound_patient_or_subgroup_question_stays_in_normal_router(self):
        for question in ('Will my next appointment be a no-show?',
                         'Can Agere predict appointment no-shows for Medicare Advantage patients?'):
            self.assertIsNone(answer(question, Path('.')))
