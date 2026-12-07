from contextlib import closing
import sqlite3
from unittest import TestCase
from unittest.mock import patch

from clinical_core.agere.tiered import registered_documents


class RegisteredPublicPrograms(TestCase):
    def test_selects_whole_named_families_under_catalog_load_and_hides_future_rows(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript('''CREATE TABLE record (record_id TEXT PRIMARY KEY, available_date TEXT);
                CREATE TABLE received_contract_clause (record_id TEXT PRIMARY KEY, program TEXT, version TEXT,
                  section TEXT, original_url TEXT, received_clause TEXT, issued_on TEXT);''')

            def register(record_id, program, *, issued='2026-01-02', received='2026-01-02'):
                db.execute('INSERT INTO record VALUES (?,?)',(record_id,received))
                db.execute('INSERT INTO received_contract_clause VALUES (?,?,?,?,?,?,?)',
                    (record_id,program,'Reviewed public version','Section 2','https://www.cms.gov/source',
                     'Scope-bound source text.',issued))

            for i in range(18):
                register(f'DOC-{i}', f'Different Public Program {i}')
            register('CMS-1','Medicare Shared Savings Program')
            register('CMS-2','Medicare Shared Savings Program')
            register('CMS-3','ACO REACH')
            register('CMS-4','Medicare Shared Savings Program',received='2027-01-01')
            register('CMS-5','ACO REACH',issued='2027-01-01')
            register('CMS-6','ACO REACH',received=None)
            with patch.object(registered_documents.store,'as_of',return_value='2026-12-31'):
                select=registered_documents._public_records
                self.assertEqual([r['record_id'] for r in select('What did the MSSP rule say? Cite the source.',db)],
                                 ['CMS-1','CMS-2'])
                self.assertEqual([r['record_id'] for r in select('Compare MSSP to ACO REACH. Cite.',db)],
                                 ['CMS-1','CMS-2','CMS-3'])
                self.assertEqual([r['record_id'] for r in select('Compare DOC-17 to ACO REACH. Cite.',db)],
                                 ['CMS-3','DOC-17'])
                self.assertEqual(select('What did the CMS rule say? Cite.',db),[])

    def test_old_clause_catalog_without_issued_on_uses_the_original_receipt_clock(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript("""CREATE TABLE record (record_id TEXT, available_date TEXT);
                CREATE TABLE received_contract_clause (record_id TEXT, program TEXT, version TEXT,
                    section TEXT, original_url TEXT, received_clause TEXT);
                INSERT INTO record VALUES ('R-2024','2024-01-01');
                INSERT INTO received_contract_clause VALUES
                    ('R-2024','ACO REACH','2024','Table A','https://www.cms.gov/source','An original clause.');""")
            with patch.object(registered_documents.store,'as_of',return_value='2026-12-31'):
                selected=registered_documents._public_records('Quote ACO REACH. Cite the record.',db)
        self.assertEqual([row['record_id'] for row in selected], ['R-2024'])

    def test_public_selection_returns_exact_source_text_only_for_supplied_integer_keys(self):
        spans=registered_documents._public_spans([{'record_id':'CMS-1','text':'First payment is $1.25. A different term.'}])
        select=registered_documents._selected_public_spans
        self.assertEqual(select('{"spans":[1],"complete":true}',spans),
                         [('First payment is $1.25.','CMS-1','First payment is $1.25.')])
        self.assertIsNone(select('{"spans":[true],"complete":true}',spans))
        self.assertIsNone(select('{"spans":[3],"complete":true}',spans))
        self.assertIsNone(select('{"spans":[1],"complete":false}',spans))
