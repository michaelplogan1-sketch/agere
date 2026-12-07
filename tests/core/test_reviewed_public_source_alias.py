from contextlib import closing
import sqlite3
from unittest import TestCase

from clinical_core.agere.tiered import registered_documents


class NamedPublicEditions(TestCase):
    def test_a_reviewed_edition_title_can_match_without_a_program_alias(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript("""
                CREATE TABLE received_contract_clause (
                    record_id TEXT, program TEXT, version TEXT, section TEXT,
                    effective_from TEXT, effective_through TEXT, original_url TEXT, received_clause TEXT);
                CREATE TABLE reviewed_public_source_alias (alias TEXT, record_id TEXT);
                CREATE TABLE record (record_id TEXT, available_date TEXT);
                CREATE TABLE meta (key TEXT,value TEXT);
                INSERT INTO meta VALUES ('as_of','2027-01-01');
                INSERT INTO received_contract_clause VALUES
                    ('P-2026','Fixture Program','Fixture CY 2026 Billing MLN1234','Page 4, respite services',
                     '2026-01-01','2026-12-31','https://example.gov/billing','Billing excerpt.'),
                    ('P-OVERVIEW','Fixture Program','Fixture public model overview','Respite services payment',
                     '2025-01-01','2027-12-31','https://example.gov/overview','Overview excerpt.');
                INSERT INTO record VALUES ('P-2026','2026-01-01'), ('P-OVERVIEW','2025-01-01');
                INSERT INTO reviewed_public_source_alias VALUES ('fixture program','P-2026'), ('fixture program','P-OVERVIEW');
            """)
            question = ('In Fixture CY 2026 Billing MLN1234, what is stated on Page 4, respite services? '
                        'Cite the exact public document.')
            self.assertEqual(registered_documents._reviewed_authority_scope(question, db), ['P-2026'])
            self.assertEqual([r['record_id'] for r in registered_documents._public_records(question, db)], ['P-2026'])

    def test_scope_distinguishes_editions_and_keeps_both_requested_programs(self):
        rows = [
            ('P-OVERVIEW', 'Fixture Program', 'Fixture public model overview',
             'Respite services payment', '', ''),
            ('P-BILLING', 'Fixture Program', 'Fixture PY 2026 Billing MLN1234',
             'Page 4, respite services', '', ''),
            ('Q-MODEL', 'Second Model', '2026–2030 Second model overview',
             'Episode construction', '', ''),
        ]
        narrow = registered_documents._named_public_rows
        overview = 'In the registered Fixture public model overview, what is the respite services payment?'
        self.assertEqual(narrow(overview, rows[:2], set()), rows[:1])
        both = ('What does Page 4, respite services state in Fixture PY 2026 Billing MLN1234? '
                'What does Episode construction state in the 2026–2030 Second model overview? Cite both exact public documents.')
        self.assertEqual(narrow(both, rows, set()), rows[1:])
        same_program = ('Compare the Fixture public model overview with Fixture PY 2026 Billing MLN1234. '
                        'Cite both exact public documents.')
        self.assertEqual(narrow(same_program, rows[:2], set()), rows[:2])
        self.assertEqual(narrow(overview + ' Include P-BILLING.', rows[:2], {'P-BILLING'}), rows[:2])


class ReviewedPublicSourceAliasTests(TestCase):
    def test_named_cdc_svi_abbreviation_binds_the_registered_source(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript("""
                CREATE TABLE received_contract_clause(record_id,version,effective_from,effective_through);
                INSERT INTO received_contract_clause VALUES ('SVI-01','Databook','2024-01-01','2099-12-31');
                CREATE TABLE reviewed_public_source_alias(alias,record_id);
                INSERT INTO reviewed_public_source_alias VALUES ('cdc social vulnerability index','SVI-01');
            """)
            self.assertEqual(registered_documents._reviewed_authority_scope(
                'Can I compare the CDC ATSDR SVI percentile across years? Cite the documentation.',db),['SVI-01'])
            self.assertIsNone(registered_documents._reviewed_authority_scope('Was SVI entered in my chart?',db))

    def test_named_guideline_resolves_requested_published_edition(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript("""
                CREATE TABLE received_contract_clause(record_id,program,version,section,original_url,
                    received_clause,issued_on,effective_from,effective_through);
                CREATE TABLE record(record_id,available_date);
                CREATE TABLE meta(key,value);
                INSERT INTO meta VALUES ('as_of','2027-01-01');
                INSERT INTO record VALUES ('PUBLIC-2026-01','2026-01-01'),('PUBLIC-2027-01','2026-11-20');
                INSERT INTO received_contract_clause VALUES
                    ('PUBLIC-2026-01','Fixture chronic disease guide','2026 Edition','First',
                     'https://example.org/2026','Text from the 2026 edition.','2026-01-01','2026-01-01','2026-12-31'),
                    ('PUBLIC-2027-01','Fixture chronic disease guide','2027 Edition','First',
                     'https://example.org/2027','Text from the 2027 edition.','2026-11-20','2027-01-01','2027-12-31');
                CREATE TABLE reviewed_public_source_alias(alias,record_id);
                INSERT INTO reviewed_public_source_alias VALUES
                    ('fixture chronic disease guide','PUBLIC-2026-01'),('fixture chronic disease guide','PUBLIC-2027-01');
            """)
            ask='What is stated in the 2026 Fixture Chronic Disease Guide public guideline? Cite the exact source.'
            self.assertEqual(registered_documents._reviewed_authority_scope(ask,db),['PUBLIC-2026-01'])
            self.assertEqual(registered_documents._public_records(ask,db)[0]['record_id'],'PUBLIC-2026-01')
            self.assertEqual(registered_documents._public_records(ask.replace('2026','2025'),db),[])
            self.assertEqual(registered_documents._public_records(
                ask+' Our summary mentions 2026, but cite the exact 2028 guideline.',db),[])
            compare='Compare the requested 2026 rule with the general Fixture Chronic Disease Guide. Cite both exact public documents.'
            self.assertEqual(registered_documents._reviewed_authority_scope(compare,db),['PUBLIC-2026-01','PUBLIC-2027-01'])
            self.assertIsNone(registered_documents._reviewed_authority_scope('Unknown authority',db))
