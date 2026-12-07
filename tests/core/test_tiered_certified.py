"""Certified definitions compiled once into checked views: two blind compiles, compared by period and case; a review settles a
difference; only a checked view is installed, and the LLM-alone arm never gets Agere's compiled views. No model calls."""
import json, os, sqlite3, tempfile, unittest
from pathlib import Path
from unittest import mock

from clinical_core.agere.tiered import certified as C, customer, models as M, store

RIGHT = ("SELECT visit_number AS case_id, patient_id, discharge_date AS period_date, 1 AS in_denominator, "
         "CASE WHEN readmitted = 1 THEN 1 ELSE 0 END AS in_numerator FROM stay WHERE patient_class = 'I'")
WRONG = RIGHT.replace("WHERE patient_class = 'I'", "WHERE patient_class IN ('I', 'O')")   # counts observation stays too
DEFN = {'id': 'readmission_rate', 'name': '30-day readmission rate', 'applies_when': 'readmi', 'text': 'Inpatient stays only (patient class I).'}


def replies(*items):
    queue = [json.dumps(r) for r in items]
    def claude(model, system, user, timeout=180):
        return queue.pop(0), {'model': model, 'usd': 0.05, 'tokens': 100}
    return mock.patch.object(M, '_claude', side_effect=claude), queue


class Certified(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        path = Path(self.dir.name) / 's.sqlite3'
        db = sqlite3.connect(path)
        db.executescript("""CREATE TABLE meta(key, value); INSERT INTO meta VALUES('as_of','2030-01-01'),('version','t'),('source_digest','d');
            CREATE TABLE stay(visit_number, patient_id, patient_class, discharge_date, readmitted);
            INSERT INTO stay VALUES('v1','p1','I','2028-02-01',1),('v2','p2','I','2028-03-01',0),('v3','p3','O','2028-04-01',0),('v4','p1','I','2029-01-05',0);""")
        db.commit(); db.close()
        self.env = mock.patch.dict(os.environ, {'AGERE_TIERED_DB': str(path), 'AGERE_TIERED_CUSTOMER_DIR': str(Path(self.dir.name) / 'customer')}); self.env.start()
        self.tables = mock.patch.object(store, 'TABLES', ('stay',)); self.tables.start()
        store.clear_caches()
        self.db = store.connect()

    def tearDown(self):
        self.db.close(); self.tables.stop(); self.env.stop(); self.dir.cleanup(); store.clear_caches()

    def test_two_blind_compiles_that_agree_on_every_period_and_case_are_installed(self):
        claude, queue = replies({'sql': 'SELECT patient_class, COUNT(*) AS n FROM stay GROUP BY 1'}, {'view': {'sql': RIGHT}}, {'view': {'sql': RIGHT}})
        with claude:
            got = C.compile_definition(DEFN, [DEFN], self.db)
        self.assertEqual(queue, [])
        self.assertTrue(got['verified'].startswith('two independent compiles agree'))
        self.assertEqual(got['periods'], {'2028': (2, 1), '2029': (1, 0)})
        self.assertEqual(got['name'], 'cust_readmission_rate')

    def test_a_difference_goes_to_review_and_only_the_chosen_compile_is_used(self):
        claude, queue = replies({'view': {'sql': WRONG}}, {'view': {'sql': RIGHT}},
                                {'sql': "SELECT patient_class, COUNT(*) AS n FROM stay GROUP BY 1"}, {'right': 'B', 'why': 'A counts the observation stay v3'})
        with claude:
            got = C.compile_definition(DEFN, [DEFN], self.db)
        self.assertEqual(queue, [])
        self.assertEqual(got['sql'], RIGHT); self.assertIn('review chose compile B', got['verified'])
        self.assertEqual(got['comparison']['periods']['2028'], [(3, 1), (2, 1)])
        claude, _ = replies({'view': {'sql': WRONG}}, {'view': {'sql': RIGHT}}, {'right': 'neither', 'why': 'unclear'})
        with claude:
            got = C.compile_definition(DEFN, [DEFN], self.db)
        self.assertIsNone(got['verified']); self.assertIsNone(got['sql'])   # never installed

    def test_a_view_off_the_contract_is_repaired_once_with_the_reason(self):
        bad = "SELECT visit_number AS id, patient_id FROM stay"
        claude, queue = replies({'view': {'sql': bad}}, {'view': {'sql': RIGHT}}, {'view': {'sql': RIGHT}})
        with claude:
            got = C.compile_definition(DEFN, [DEFN], self.db)
        self.assertTrue(got['verified']); self.assertEqual(queue, [])
        with self.assertRaises(store.RecipeError):
            C._cases("SELECT visit_number AS case_id, patient_id, discharge_date AS period_date, 1 AS in_denominator, 0 AS in_numerator FROM stay UNION ALL "
                     "SELECT 'v1', 'p1', '2028-02-01', 1, 1", self.db)   # one row per case

    def test_agreement_alone_never_installs_a_view_it_must_reproduce_the_customers_reported_figures(self):
        entry={'sql':RIGHT}
        self.assertEqual(C.reconcile(entry,{'2028':0.5},self.db),(True,'matches 1 reported figure(s)'))
        ok,detail=C.reconcile({'sql':WRONG},{'2028':0.5},self.db);self.assertFalse(ok);self.assertIn('view 0.3333',detail)
        self.assertFalse(C.reconcile(entry,None,self.db)[0])
        folder=Path(os.environ['AGERE_TIERED_CUSTOMER_DIR']);folder.mkdir()
        (folder/'defs.json').write_text(json.dumps({'schema':customer.SCHEMA,'definitions':[DEFN]}))
        (folder/'defs.compiled.json').write_text(json.dumps({'views':{'readmission_rate':{'name':'cust_readmission_rate','sql':RIGHT,'verified':'agree','reconciled':False}}}))
        self.assertEqual(customer.view_names(),[])   # a candidate
        with mock.patch.dict(os.environ,{'AGERE_TIERED_CERTIFIED_VIEWS':'candidates'}):self.assertEqual(customer.view_names(),['cust_readmission_rate'])

    def test_a_view_that_misses_the_reported_figures_is_repaired_and_installs_only_once_it_matches(self):
        folder=Path(self.dir.name)/'onb';folder.mkdir()
        f=folder/'defs.json';f.write_text(json.dumps({'schema':customer.SCHEMA,'definitions':[DEFN]}))
        # both compiles count the observation stay: they agree with each other, and miss the customer's reported 2028 figure
        (folder/'defs.reported.json').write_text(json.dumps({'reported':{'readmission_rate':{'2028':0.5}}}))
        claude,queue=replies({'view':{'sql':WRONG}},{'view':{'sql':WRONG}},{'sql':'SELECT patient_class, COUNT(*) AS n FROM stay GROUP BY 1'},{'view':{'sql':RIGHT}})
        with claude:
            got=C.compile_file(f)
        v=got['views']['readmission_rate']
        self.assertEqual(queue,[]);self.assertTrue(v['reconciled']);self.assertEqual(v['sql'],RIGHT);self.assertIn('repaired against reported figures',v['verified'])
        claude,_=replies({'view':{'sql':WRONG}},{'view':{'sql':WRONG}},{'view':{'sql':WRONG}},{'view':{'sql':WRONG}})
        C.compiled_path(f).unlink()
        with claude:
            got=C.compile_file(f)
        self.assertFalse(got['views']['readmission_rate']['reconciled'])   # never installed on agreement alone

    def test_only_checked_views_are_installed_and_the_llm_alone_arm_never_gets_them(self):
        folder = Path(os.environ['AGERE_TIERED_CUSTOMER_DIR']); folder.mkdir()
        (folder / 'defs.json').write_text(json.dumps({'schema': customer.SCHEMA, 'definitions': [DEFN, {**DEFN, 'id': 'other', 'name': 'Other'}]}))
        (folder / 'defs.compiled.json').write_text(json.dumps({'schema': 'agere-customer-compiled/1', 'views': {
            'readmission_rate': {'name': 'cust_readmission_rate', 'sql': RIGHT, 'columns': C.COLUMNS_NOTE, 'verified': 'two independent compiles agree', 'reconciled': True},
            'other': {'name': 'cust_other', 'sql': WRONG, 'verified': None}}}))
        self.assertEqual(customer.view_names(), ['cust_readmission_rate'])
        self.assertIn('Read it from cust_readmission_rate', dict(customer.relevant('What was our readmission rate?'))['30-day readmission rate'])
        db = store.connect()
        self.assertEqual(db.execute('SELECT SUM(in_numerator), SUM(in_denominator) FROM cust_readmission_rate WHERE period_date LIKE "2028%"').fetchone(), (1, 2))
        db.close()
        with mock.patch.dict(os.environ, {'AGERE_TIERED_CERTIFIED_VIEWS': 'off'}):
            self.assertEqual(customer.view_names(), [])
        from clinical_core.agere.tiered import notes_proof as NP
        with self.assertRaises(SystemExit):
            NP.run(['app', 'emr_assistant'])


if __name__ == '__main__':
    unittest.main()
