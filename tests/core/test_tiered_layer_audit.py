"""The built-in layer audited against the records it is built from: two blind counts by year, a review of any difference,
and a defect named to every Agere LLM path but never to the LLM-alone arm. No model calls."""
import json, os, sqlite3, tempfile, unittest
from pathlib import Path
from unittest import mock

from clinical_core.agere.tiered import layer_audit as LA, models as M, store


def replies(*items):
    queue = [json.dumps(r) for r in items]
    return mock.patch.object(M, '_claude', side_effect=lambda model, system, user, timeout=180: (queue.pop(0), {'model': model, 'usd': 0.05, 'tokens': 9})), queue


class LayerAudit(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        path = Path(self.dir.name) / 's.sqlite3'
        db = sqlite3.connect(path)
        db.executescript("""CREATE TABLE meta(key, value); INSERT INTO meta VALUES('as_of','2030-01-01'),('version','t/1'),('source_digest','d');
            CREATE TABLE visit(encounter_id, patient_id, type, end_date);
            INSERT INTO visit VALUES('e1','p1','inpatient','2028-01-06'),('e2','p1','inpatient','2028-03-01'),('e3','p2','inpatient','2028-05-01'),('e4','p3','inpatient','2029-02-01');
            CREATE TABLE groups_src(group_id, patient_id, end_date); INSERT INTO groups_src VALUES('g1','p1','2028-03-01'),('g2','p2','2028-05-01'),('g3','p3','2029-02-01');
            CREATE TABLE grouped(group_id, patient_id, has_inpatient, end_date);   -- merges p1's two stays into one
            INSERT INTO grouped VALUES('g1','p1',1,'2028-03-01'),('g2','p2',1,'2028-05-01'),('g3','p3',1,'2029-02-01');""")
        db.commit(); db.close()
        self.env = mock.patch.dict(os.environ, {'AGERE_TIERED_DB': str(path), 'AGERE_TIERED_LAYER_AUDIT_USE': 'on'}); self.env.start()
        self.tables = mock.patch.object(store, 'TABLES', ('visit', 'grouped')); self.tables.start()
        self.audit = mock.patch.object(LA, 'AUDIT', Path(self.dir.name) / 'audit.json'); self.audit.start()
        store.clear_caches()

    def tearDown(self):
        self.audit.stop(); self.tables.stop(); self.env.stop(); self.dir.cleanup(); store.clear_caches()

    CHECK = {'check': {'what': 'inpatient stays by discharge year', 'table_sql': "SELECT substr(end_date,1,4) AS year, COUNT(*) AS n FROM grouped WHERE has_inpatient = 1 GROUP BY 1",
                       'source_sql': "SELECT substr(end_date,1,4) AS year, COUNT(*) AS n FROM visit WHERE type = 'inpatient' GROUP BY 1"}}

    def test_a_table_that_loses_records_is_found_reviewed_and_named_to_agere_only(self):
        claude, queue = replies({'sql': 'SELECT COUNT(*) AS n FROM grouped'}, self.CHECK,
                                {'sql': "SELECT patient_id, COUNT(*) AS n FROM visit GROUP BY 1"},
                                {'defect': 'grouped merges separate inpatient stays of one patient into one row.', 'use_instead': 'count visit rows with type inpatient'})
        with claude:
            got = LA.run(['grouped'])
        e = got['tables']['grouped']
        self.assertEqual(queue, []); self.assertEqual(e['status'], 'defect'); self.assertEqual(e['differs'], {'2028': [2, 3]})
        note = LA.note(); self.assertIn('grouped', note); self.assertIn('count visit rows', note)
        self.assertIn('LAYER CHECK', store.data_view_text())
        with mock.patch.dict(os.environ, {'AGERE_TIERED_LAYER_AUDIT_USE': 'off'}):
            self.assertNotIn('LAYER CHECK', store.data_view_text())   # the LLM-alone arm is run with this off
        with mock.patch.object(store, 'schema_version', return_value='another warehouse'):
            self.assertEqual(LA.note(), '')                          # another warehouse's audit never applies

    def test_a_count_from_the_same_grouping_proves_nothing_and_every_kind_is_checked(self):
        copy={'what':'groups','table_sql':"SELECT substr(end_date,1,4) AS year, COUNT(*) AS n FROM grouped GROUP BY 1",
              'source_sql':"SELECT substr(end_date,1,4) AS year, COUNT(*) AS n FROM groups_src GROUP BY 1"}
        claude,_=replies({'checks':[copy,self.CHECK['check']]},{'defect':'merges stays','use_instead':'count visit rows'})
        with claude:
            e=LA.audit_table('grouped',store.connect())
        self.assertEqual([c['status'] for c in e['checks']],['check_wrong','defect']);self.assertEqual(e['status'],'defect')
        self.assertIn('same grouping',e['checks'][0]['why'])

    def test_counts_that_agree_or_a_difference_by_design_flag_nothing(self):
        own = {'check': {**self.CHECK['check'], 'source_sql': "SELECT substr(end_date,1,4) AS year, COUNT(*) AS n FROM grouped GROUP BY 1"}}
        claude, _ = replies(own)
        with claude:
            self.assertEqual(LA.audit_table('grouped', store.connect())['status'], 'check_wrong')   # the source count may not use the audited table
        claude, _ = replies(self.CHECK, {'by_design': 'grouped deliberately merges readmissions within a day'})
        with claude:
            self.assertEqual(LA.audit_table('grouped', store.connect())['status'], 'by_design')
        self.assertEqual(LA.differs({'2028': 100}, {'2028': 101}), {})   # within 1%
        claude, _ = replies({'skip': 'a reference list'})
        with claude:
            self.assertEqual(LA.audit_table('visit', store.connect())['status'], 'skipped')
        self.assertEqual(LA.note(), '')


if __name__ == '__main__':
    unittest.main()
