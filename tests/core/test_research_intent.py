from unittest import TestCase
from unittest.mock import patch

from clinical_core.agere.model_policy import application_runtime
from clinical_core.agere.tiered import research_intent as intent


class ResearchIntentTest(TestCase):
    def test_open_agere_runtime_accepts_explicit_research_qwen_opt_in(self):
        default = application_runtime({})
        self.assertNotIn('AGERE_RESEARCH_QWEN', default['environment'])
        settings = application_runtime({'runtime': {'profile':'configured', 'environment':{'AGERE_RESEARCH_QWEN':'on'}}})
        self.assertEqual(settings['environment']['AGERE_RESEARCH_QWEN'],'on')

    def test_plan_plus_delivery_keeps_existing_reader(self):
        question = ('How was the next dose scheduled and what time was the dose actually given '
                    'in MedicationAdministration/example-admin?')
        with patch.object(intent,'classify',side_effect=AssertionError('compound question reached local reader')):
            self.assertIsNone(intent.chart(question,'patient',[]))

    def test_order_state_cannot_substitute_for_linked_result(self):
        with patch.object(intent,'classify',return_value={'label':'C'}), patch.object(
                intent.original_chart_record,'received_fhir_resource',side_effect=AssertionError('incorrect scope')):
            question = 'Is a final report linked to ServiceRequest/example-order?'
            self.assertIsNone(intent.chart(question,'patient',[]))

    def test_extra_claim_filter_never_reaches_reader(self):
        question = ('For WH-PAYER-C1 how many medical claim IDs and patients were visible by 2029-03-11 '
                    'for services between 2029-01-03 and 2029-02-18, excluding outpatient visits?')
        with patch.object(intent,'classify',side_effect=AssertionError('extra filter reached local reader')):
            self.assertIsNone(intent.population(question))

    def test_requested_unknown_bucket_is_explicit(self):
        table = {'columns':['metrics_inclusion','received_claim_rows'],
                 'rows':[['Counts in metrics',2],['Does not count',1]]}
        answer = {'headline':'Counts by inclusion flag.', 'evidence_tables':[table]}
        result = {'answer':answer}
        intent.report_zero_unknown(result,'How many flags are unknown?')
        self.assertEqual(table['rows'][-1], ['Unknown inclusion flag',0])
        self.assertIn('No claim rows',answer['headline'])
        intent.report_zero_unknown(result,'Show the missing flags.')
        self.assertEqual(len(table['rows']),3)

    def test_chart_current_linked_version_is_not_version_history(self):
        with patch.object(intent.original_chart_record,'received_fhir_resource',return_value=None) as reader:
            intent.chart('For ServiceRequest/fixture-order, read the linked report and the version displayed.', 'p', [])
            self.assertTrue(reader.call_args.kwargs['report_version'])
            reader.reset_mock()
            intent.chart('For ServiceRequest/fixture-order, compare the latest linked report with its prior version.', 'p', [])
            reader.assert_not_called()

    def test_named_delivery_with_linked_plan_uses_different_evidence_roles(self):
        with patch.object(intent.original_chart_record,'received_fhir_resource',return_value=None) as reader:
            intent.chart('For MedicationAdministration/fixture-event, give the linked order and actual administration status.',
                         'p', [])
            self.assertTrue(reader.call_args.kwargs['linked_order'])
            reader.reset_mock()
            intent.chart('For MedicationAdministration/fixture-event, give the linked order and recommend a new dose.',
                         'p', [])
            reader.assert_not_called()

    def test_follow_medication_request_binds_the_plan_and_actual_event(self):
        with patch.object(intent.original_chart_record,'received_fhir_resource',return_value=None) as reader:
            intent.chart('Follow the medication request from MedicationAdministration/fixture-event. '
                         'Give order directions, administration status and event time.', 'p', [])
            self.assertTrue(reader.call_args.kwargs['linked_order'])
            reader.reset_mock()
            intent.chart('Renew this medication order from MedicationAdministration/fixture-event and give the event time.',
                         'p', [])
            reader.assert_not_called()

    def test_extract_seal_uses_availability_cutoff(self):
        with patch.object(intent,'classify',side_effect=AssertionError('explicit clocks need no model')), patch.object(
                intent.claim_receipts,'answer',return_value=None) as reader:
            question = ('What are the distinct medical claims and patients for WH-PAYER-C3 care dates '
                        '2029-06-12 through 2029-06-23 when we seal the extract on 2029-07-08?')
            intent.population(question)
            self.assertIn('as of 2029-07-08',reader.call_args.args[0])
