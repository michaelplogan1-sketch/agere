import unittest

from clinical_core.agere.clinical.population_scope import missing_scope
from clinical_core.agere.tiered.note_selection import writer_passages


class SourceHandoff(unittest.TestCase):
    def test_named_time_bound_roster_can_proceed(self):
        question = ("For our network heart failure program, among members enrolled to EXAMPLE-PLAN "
                    "in each quarter's final month in 2028, how many had a hospital visit?")
        self.assertIsNone(missing_scope(question))
        self.assertIsNotNone(missing_scope("How many patients with heart failure are in our network?"))

    def test_short_original_survives_an_earlier_quote(self):
        note = "Assessment recorded. " * 80 + "Follow up with the treating team."
        docs = {"a": {"date": "2030-01-01", "spans": ["Assessment recorded.", note],
                      "original": note, "original_complete": True}}
        shown = writer_passages("Quote the assessment and follow up plan", docs)
        self.assertEqual(shown["a"]["spans"], [note])
        self.assertTrue(shown["a"]["full_original_shown"])

    def test_partial_sources_stay_partial_and_bounded(self):
        docs = {"a": {"date": "2030-02-01", "original": "a" * 2400, "spans": ["reader words"],
                      "original_complete": False},
                "b": {"date": "2030-03-01", "original": "one short note", "spans": [],
                      "original_complete": True}}
        packet = writer_passages("What did the reader find?", docs, budget=300)
        self.assertIn("reader words", packet["a"]["spans"])
        self.assertFalse(packet["a"]["full_original_shown"])
        self.assertTrue(packet["b"]["full_original_shown"])
        self.assertLessEqual(sum(len(s) for d in packet.values() for s in d["spans"]), 300)
