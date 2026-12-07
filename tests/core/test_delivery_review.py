import json
import time
import unittest
from unittest.mock import patch

from clinical_core.agere.tiered import delivery_review, evidence_delivery, governed, takeover


class DeliveryReviewTest(unittest.TestCase):
    def test_review_checks_original_wording_and_resolves_executed_dependencies(self):
        question = 'How many unique members had an encounter?'
        rows = [
            {'sql': 'SELECT patient_id FROM encounter', 'columns': ['patient_id'], 'rows': [[1], [1], [2]]},
            {'sql': 'SELECT count(*) FROM ask_result_1', 'columns': ['patients'], 'rows': [[3]]},
        ]
        reviewed = [{'tables': [2], 'text': '3 members'}]
        steps = []
        reviewer = delivery_review.Reviewer(question, time.monotonic() + 40, steps, takeover.observation_packet,
                                            evidence_delivery.source_names, model='separate-reviewer')
        verdict = {'decision': 'repair', 'issues': [
            {'finding': 1, 'request':'unique members', 'reason':'The count uses encounters rather than distinct members.'}]}

        def response(model, system, user, **options):
            payload = json.loads(user)
            self.assertEqual(model, 'separate-reviewer')
            self.assertEqual(payload['original_question'], question)
            self.assertEqual([v['table'] for v in payload['executed']], [1, 2])
            self.assertEqual(payload['executed'][0]['sql'], rows[0]['sql'])
            return json.dumps(verdict), {'model': model, 'usd': 0.001, 'tokens':23}

        with patch.object(delivery_review.models, '_claude', side_effect=response) as transport:
            self.assertEqual(reviewer(reviewed, rows, {}), verdict)
            self.assertEqual(reviewer(reviewed, rows, {}), verdict)
            self.assertEqual(transport.call_count, 1)
        self.assertEqual(steps[0]['component'], 'independent_delivery_review')
        self.assertIsNone(delivery_review.validate(question, 1, {'decision':'repair','issues':[
            {'finding':1, 'request':'total cost', 'reason':'This was not requested.'}]}))

    def test_explicit_date_boundaries_require_full_period_on_one_source_field(self):
        question = 'How many fills from 2028-04-09 through 2028-05-11?'
        template = 'SELECT count(*) FROM fill WHERE '
        query = lambda predicate, params=None: [(template+predicate, params or {})]
        for where in (
                "fill_date BETWEEN '2028-04-09' AND '2028-05-11'",
                "fill_date >= '2028-04-09' AND fill_date < '2028-05-12'"):
            self.assertIsNone(governed.explicit_window_issue(question, query(where)))
        self.assertIsNone(governed.explicit_window_issue(question, query(
            'fill_date BETWEEN :start AND :end', {'start':'2028-04-09', 'end':'2028-05-11'})))
        for where in (
                "fill_date >= '2028-04-09'",
                "fill_date >= '2028-04-09' AND fill_date < '2028-05-11'",
                "fill_date > '2028-04-09' AND fill_date <= '2028-05-11'",
                "fill_date >= '2028-04-09' AND received_date <= '2028-05-11'"):
            self.assertIn('both requested date boundaries', governed.explicit_window_issue(question, query(where)))
