import unittest
from clinical_core.agere.tiered import bp_note_worklist as review


class BloodPressureDecisionTests(unittest.TestCase):
    def test_target_is_the_problem_being_treated(self):
        text = '1. CKD: continue ACE/ARB. 2. Diabetes: increase insulin.'
        checked = review.check(text,'continue','continue ACE/ARB',fallback=True)
        self.assertEqual(checked['decision'],'unclear')

    def test_verifies_positive_against_correct_problem(self):
        text = '1. HTN: BP above goal. Increase antihypertensive dose. 2. CHF: continue current regimen.'
        item = review.check(text,'unclear',None,fallback=True)
        self.assertEqual(item['decision'],'intensify')
        self.assertIn(item['quote'],text)

    def test_preserves_uncertainty_and_deferred_change(self):
        text = '1. HTN: Increase antihypertensive dose. 2. Stop lisinopril due to side effects.'
        self.assertIsNone(review.check(text,'intensify',None,fallback=False))
        self.assertEqual(review.check(text,'intensify',None,fallback=True)['decision'],'unclear')
        held = '1. HTN: defer increasing BP medication until results are back.'
        self.assertEqual(review.check(held,'defer',None,fallback=False)['decision'],'defer')

    def test_changed_source_cannot_support_a_cached_quote(self):
        self.assertFalse(review.valid_cached('HTN: Continue current regimen.',
            {'decision':'intensify','quote':'HTN: Increase antihypertensive dose.'}))
