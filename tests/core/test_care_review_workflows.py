import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from clinical_core.agere.tiered.care_review_intake import SCHEMA
from clinical_core.agere.tiered.structured_workflows import compile_question
from clinical_core.agere.tiered.versioned_evidence_import import install


def verify_care_reviews(tmp_path):
    path = tmp_path / 'source.sqlite3'
    with sqlite3.connect(path) as db:
        db.executescript("""CREATE TABLE meta(key TEXT,value TEXT);
            INSERT INTO meta VALUES ('as_of','2035-07-31');
            CREATE TABLE record(record_id TEXT,patient_id TEXT,organization_id TEXT,event_date TEXT,
                               available_date TEXT,stream TEXT,payload TEXT);""")
        examples = (
            ('old', 'p1', 1, 'deferred', '2035-07-02'),
            ('first', 'p1', 2, 'confirmed', '2035-07-03'),
            ('tied', 'p1', 2, 'not documented', '2035-07-04'),
            ('future', 'p1', 3, 'confirmed', '2035-08-01'),
            ('other-person', 'p2', 1, 'deferred', '2035-07-02'),
        )
        for key, patient, revision, status, available in examples:
            source = {'interdisciplinary_review': {'review_id': 'R-TIE', 'topic': 'FALL-PRECAUTION',
                       'discipline': 'nursing', 'revision': revision, 'status': status,
                       'finding_code': 'PRECAUTION-ACTIVE' if status == 'confirmed' else None}}
            db.execute("INSERT INTO record VALUES (?,?,'SITE-EXAMPLE','2035-07-02',?,'notes',?)",
                       (key, patient, available, json.dumps(source)))
    receipt = {'schema': SCHEMA, 'review_receipt': 'synthetic review', 'scope_record_ids': [row[0] for row in examples]}
    assert install(path, receipt) == install(path, receipt)
    scope = 'For nursing FALL-PRECAUTION reviews at SITE-EXAMPLE from 2035-07-01 through 2035-07-06, '
    detail = compile_question(scope + 'list the latest received version per review with status, finding code, '
                              'and exact record IDs. Keep all records tied for latest.')
    counts = compile_question(scope + 'count reviews by latest received status including zero groups. '
                              'Show confirmed, deferred, not documented, and multiple latest records.')
    with sqlite3.connect(path) as db:
        assert [row[-1] for row in db.execute(detail.sql, detail.params)] == ['first', 'other-person', 'tied']
        assert list(db.execute(counts.sql, counts.params)) == [('confirmed', 0), ('deferred', 1),
                                                             ('multiple latest records', 1), ('not documented', 0)]
        assert list(db.execute(counts.sql, dict(counts.params, site='SITE-UNRECEIVED'))) == []
    return path


class CareReviewTests(unittest.TestCase):
    def test_versions_ties_patient_grain_and_source_binding(self):
        with TemporaryDirectory() as directory:
            path = verify_care_reviews(Path(directory))
            with self.assertRaisesRegex(ValueError, 'projected from original'):
                install(path, {'schema': 'reviewed-evidence/1', 'review_receipt': 'synthetic review',
                               'tables': {'received_care_review': []}})

    def test_bounded_phrasing_rebinds_and_rejects_added_filters(self):
        query = ('Show the status, finding code and exact original record IDs for nursing FALL-PRECAUTION reviews '
                 'at site SITE-ANOTHER between 2035-07-03 and 2035-07-07 using the most recent received version per review. '
                 'Preserve tied latest records.')
        plan = compile_question(query)
        self.assertEqual(plan.name, 'received_care_review_records')
        self.assertEqual(plan.params['site'], 'SITE-ANOTHER')
        self.assertEqual(plan.params['start'], '2035-07-03')
        self.assertIsNone(compile_question(query + ' Exclude reviews from the pediatric unit.'))

    def test_requested_separate_tie_group_resolves_to_status_counts(self):
        question = ('How many physical therapy TRANSFER-ASSISTANCE reviews at SITE-OTHER were confirmed, deferred, or not '
                    'documented on review event dates between 2035-07-21 and 2035-07-26? Use the latest received version per '
                    'review. Show zero groups and count reviews with tied latest records in a separate group.')
        self.assertEqual(compile_question(question).name, 'received_care_review_status_counts')
