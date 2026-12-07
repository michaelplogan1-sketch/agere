import unittest

from clinical_core.agere.tiered import received_capacity, received_settlement
from clinical_core.agere.clinical import analysis_graph, literal_check


class OperationalRouting(unittest.TestCase):
    def test_natural_requests_keep_entity_and_exact_clock(self):
        self.assertEqual(received_capacity.request(
            'How many beds were occupied, staffed, and ready in HOSP-1 unit ICU-1 at 2037-08-24T00:01:00Z?'),
            {'facility':'HOSP-1','unit':'ICU-1','instant':'2037-08-24T00:01:00Z'})
        self.assertEqual(received_settlement.request(
            'How much was earned or owed versus actually paid for MSSP-A1001 in 2024 as of 2026-12-05?'),
            {'entity':'MSSP-A1001','year':2024,'cutoff':'2026-12-05'})

    def test_unsupported_qualifier_is_left_for_the_general_planner(self):
        self.assertIsNone(received_capacity.request(
            'How many beds were occupied, staffed, and ready in HOSP-1 unit ICU-1 at 2037-08-24T00:01:00Z excluding transfers?'))
        self.assertIsNone(received_settlement.request(
            'How much was earned or owed versus actually paid for MSSP-A1001 in 2024 as of 2026-12-05 after sequestration?'))

    def test_ambiguous_unknown_clocks_never_bind(self):
        self.assertIsNone(received_capacity.request(
            'How many beds were occupied, staffed, and ready in HOSP-1 unit ICU-1 at 2037-02-30T00:01:00Z?'))

    def test_deadline_is_not_a_grouping_dimension(self):
        question='How many events were visible by the cutoff 2030-03-31?'
        sql="SELECT count(*) FROM bed_status_event WHERE available_date<='2030-03-31'"
        self.assertEqual(analysis_graph.requested_shape(question),'count')
        self.assertFalse(literal_check.missing(question,sql))
        grouped='How many events by unit were visible by the cutoff 2030-03-31?'
        self.assertEqual(analysis_graph.requested_shape(grouped),'table')
        self.assertTrue(any('grouping' in gap for gap in literal_check.missing(grouped,sql)))
