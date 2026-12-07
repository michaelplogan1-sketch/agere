from contextlib import closing
import sqlite3
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest import TestCase

from clinical_core.agere.clinical import local_compiler, request_language, request_plan


PROFILE = {'streams': {'encounters': {'records': 5}}}
AS_OF = '2026-08-31'
CASES = (
    ('How many unique patients had a recorded emergency department visit from 2026-05-01 '
     'through 2026-07-31? Count people once.', 1),
    ('How many recorded emergency department visits were there between 2026-05-01 and 2026-07-31? '
     'Count encounter records.', 2),
    ('How many unique patients had a recorded encounter from 2026-05-01 to 2026-07-31?', 2),
    ('How many recorded encounters were there from 2026-05-01 to 2026-07-31?', 3),
)
EXTRA_REQUIREMENTS = (
    'How many patients had a recorded encounter from 2026-07-31 to 2026-05-01?',
    'How many patients had a recorded encounter from 2026-02-30 to 2026-07-31?',
    'How many patients had a recorded encounter from 2026-02-01 to 2026-09-01?',
    'How many patients had a recorded encounter from 2026-02-01 to 2026-07-31 excluding Medicare?',
    'How many patients had a recorded encounter from 2026-02-01 to 2026-07-31? Count encounter records.',
)


class ReceivedEncounterCountTests(TestCase):
    def test_native_and_typed_plans_preserve_event_type_date_and_grain(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)
            with closing(sqlite3.connect(path / 'semantic.sqlite3')) as db:
                db.executescript("""
                    CREATE TABLE encounter (patient_id TEXT, event_date TEXT, type_concept TEXT);
                    INSERT INTO encounter VALUES ('A','2026-05-01','emergency_visit'),
                        ('A','2026-07-31','emergency_visit'), ('B','2026-06-01','primary_care_visit'),
                        ('B','2026-08-01','emergency_visit'), ('C','2026-04-30','emergency_visit');
                    CREATE TABLE meta (key TEXT, value TEXT);
                    INSERT INTO meta VALUES ('as_of','2026-08-31');
                    CREATE TABLE death (patient_id TEXT, death_date TEXT);
                    INSERT INTO death VALUES ('A','2026-08-17');
                """)
                db.commit()
                catalog = request_plan.Catalog.load(path)
                for question, want in CASES:
                    with self.subTest(question=question):
                        graph, info = local_compiler.compile(question, PROFILE, AS_OF)
                        self.assertEqual(info['route'], 'local_compiler')
                        node = graph['nodes'][0]
                        self.assertEqual(node['operation'], 'sql')
                        self.assertEqual(db.execute(node['parameters']['query']).fetchone(), (want,))
                        plan = request_language.parse(catalog, question)
                        contract = request_plan.compile_request(catalog, question, plan)
                        self.assertEqual(db.execute(contract['query']).fetchone(), (want,))

    def test_count_specialist_defers_invalid_or_unmatched_semantics(self):
        for question in EXTRA_REQUIREMENTS:
            with self.subTest(question=question):
                self.assertIsNone(local_compiler.received_encounter_grain(question.lower(), AS_OF))
