import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from clinical_core.agere.tiered.versioned_evidence_import import install, install_all


class OperationalSourceIntake(unittest.TestCase):
    def fixture(self):
        root=tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        path=Path(root.name)/'semantic.sqlite3'
        review={'bed_inventory':{'facility_id':'FAC-1','unit_id':'UNIT-1','version':'v1','complete':True,
                 'as_of':'2036-01-01T00:00:00Z','available_at':'2036-01-01T00:00:00Z','bed_ids':['BED-1'],'feed':'received'}}
        with sqlite3.connect(path) as db:
            db.execute('CREATE TABLE record(record_id TEXT PRIMARY KEY,patient_id TEXT,stream TEXT,payload TEXT)')
            db.execute('INSERT INTO record VALUES (?,?,?,?)',('SRC-1','FAC-1','notes',json.dumps(review)))
        return path

    def test_batch_rolls_back_if_a_later_scope_cannot_be_verified(self):
        path=self.fixture()
        good=dict(schema='observed-operational-intake/1',review_receipt='Original roster',scope_record_ids=['SRC-1'])
        bad={**good,'review_receipt':'Missing source','scope_record_ids':['MISSING']}
        with self.assertRaisesRegex(ValueError,'receipt missing'):
            install_all(path,[good,bad])
        with sqlite3.connect(path) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_schema WHERE name='received_bed_inventory'").fetchone())
        first=install_all(path,[good])
        self.assertEqual(first,[install(path,good)])
        self.assertEqual(first[0]['registered']['received_bed_inventory'],1)
