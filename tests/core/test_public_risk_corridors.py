import unittest

from clinical_core.agere.clinical import programs
from clinical_core.agere.tiered import risk_corridors


def question(option,year,gross,direction='savings'):
    return (f'For ACO REACH {option} in {year}, apply the risk corridors to gross {direction} of ${gross} '
            'against an adjusted benchmark of $100,000,000. Cite exact source table.')


class PublicRiskCorridors(unittest.TestCase):
    def test_program_catalog_keeps_exact_years(self):
        self.assertFalse(programs.validate_all())
        for year,expected in ((2025,2000000000),(2026,1500000000)):
            result=risk_corridors.answer(question('Global',year,'20,000,000'))['answer']
            self.assertEqual(result['facts']['aco_share_before_other_settlement_adjustments_cents'],expected)
            cite,=result['sources']
            self.assertEqual(cite['applies_to'],f'PY{year}')
            self.assertEqual(cite['section'],'Section 3.3.1, Table 12')

    def test_downside_is_signed_and_uses_marginal_bands(self):
        result=risk_corridors.answer(question('Global',2026,'55,000,000','losses'))['answer']
        self.assertEqual(result['facts']['aco_share_before_other_settlement_adjustments_cents'],-2675000000)
        self.assertFalse(result['facts']['actual_payment_established'])
        self.assertEqual([r['share_percent'] for r in result['table']],[100,50,25,10])

    def test_extra_settlement_terms_defer_to_the_general_planner(self):
        request=question('Professional',2026,'20,000,000')+' After sequestration.'
        self.assertIsNone(risk_corridors.answer(request))
