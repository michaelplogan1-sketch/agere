import sqlite3
from contextlib import closing
from unittest import TestCase
from unittest.mock import patch

from clinical_core.agere.clinical import healthcare_learning
from clinical_core.agere.tiered import claim_receipts, knowledge, original_chart_record


class OperationalResearchTest(TestCase):
    def test_ordinary_workflow_prompts_get_only_applicable_public_guidance(self):
        chart = 'Was the fentanyl dose completed?'
        population = 'Compare received medical claims by availability cutoff.'
        self.assertIn('original administration status', knowledge.reader_note(chart))
        self.assertIn('reporting cutoff', knowledge.block(population))
        self.assertNotIn('research archive', knowledge.block(population))
        self.assertIn('research-cclf-runout', healthcare_learning.recipe_dependencies(population))
        self.assertEqual(healthcare_learning.workflow_context('What is the average potassium?', 'population'), [])

    def test_qualification_uses_first_availability_and_keeps_distinct_patients(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript("""
                CREATE TABLE payer_claim(payer_claim_id TEXT, patient_id TEXT, payer_id TEXT,
                                         service_from TEXT, first_available_date TEXT);
                INSERT INTO payer_claim VALUES
                ('a','p1','WH-PAYER-A','2030-04-25','2030-05-04'),
                ('b','p1','WH-PAYER-A','2030-04-26','2030-05-06'),
                ('c','p2','WH-PAYER-A','2030-04-28',NULL),
                ('d','p3','WH-PAYER-A','2030-05-01','2030-05-08'),
                ('e','p4','WH-PAYER-B','2030-04-28','2030-05-01');
            """)
            question = ('Count medical claims and distinct patients for WH-PAYER-A for service dates '
                        '2030-04-01 through 2030-04-30 as of 2030-05-01 and 2030-05-08.')
            with patch.object(claim_receipts.store,'connect',return_value=db), patch.object(
                    claim_receipts.store,'as_of',return_value='2030-05-09'):
                result = claim_receipts.answer(question)
            self.assertEqual(result['answer']['evidence_tables'][0]['rows'],
                             [['2030-05-01', 0, 0, 2, 1], ['2030-05-08', 2, 1, 0, 1]])
            self.assertEqual(result['answer']['sources'], [])
            self.assertEqual(result['answer']['interpretation_references'][0]['id'], 'research-cclf-runout')

    def test_qualifiers_and_other_populations_do_not_fall_into_the_payer_scope(self):
        question = ('Count medical claims and distinct patients for WH-PAYER-A for service dates '
                    '2030-04-01 through 2030-04-30 as of 2030-05-01 for the previously saved cohort.')
        with patch.object(claim_receipts.store,'connect',side_effect=AssertionError('unbound scope')):
            self.assertIsNone(claim_receipts.answer(question))

    def test_resp_culture_alias_still_requires_the_named_order_and_its_original_label(self):
        question = 'Does ServiceRequest/culture-1 establish a final respiratory culture result? Cite the original order.'

        def connect(**kwargs):
            db = sqlite3.connect(':memory:')
            db.execute('CREATE TABLE record(record_id TEXT, patient_id TEXT, event_date TEXT, stream TEXT, payload TEXT)')
            db.execute("""INSERT INTO record VALUES ('order-1','p1','2026-11-24','orders',
                       json_object('source_fhir_reference','ServiceRequest/culture-1',
                                   'source_fhir_status','active','name',?))""", (label,))
            return db

        label = 'Endotracheal aspirate aerobic culture'
        with patch.object(original_chart_record.store,'connect',side_effect=connect):
            result = original_chart_record.received_fhir_resource(question,'p1',[])
            self.assertIn('A final result is not confirmed.',result['answer']['headline'])
            self.assertEqual({item['source_id'] for item in result['record_citations']['sources']},
                             {'ServiceRequest/culture-1'})
            self.assertEqual(result['answer']['interpretation_references'][0]['id'],
                             'research-fhir-service-request-result')
            label = 'Urine culture'
            self.assertIsNone(original_chart_record.received_fhir_resource(question,'p1',[]))
