import json
import sqlite3
from unittest import TestCase
from unittest.mock import patch

from clinical_core.agere.tiered import app, claim_receipts, original_chart_record as chart


class DirectSourceRoutingTest(TestCase):
    def records(self, entries):
        db = sqlite3.connect(':memory:')
        db.execute('CREATE TABLE record(record_id TEXT, patient_id TEXT, event_date TEXT, stream TEXT, payload TEXT)')
        db.executemany('INSERT INTO record VALUES (?,?,?, ?,?)',
                       [(rid,pid,'2028-04-18',stream,json.dumps(body)) for rid,pid,stream,body in entries])
        return db

    def test_read_named_administration_and_actual_reason_within_selected_chart(self):
        reference = 'MedicationAdministration/test-dose'
        body = {'source_fhir_reference':reference,'source_fhir_status':'stopped','medication_name':'Test medication',
                'source_fhir_event_time':'2028-04-18T07:33:00Z','source_fhir_status_reason':'Access unavailable'}
        entries = [('r1','selected','medication_administrations',body),
                   ('r2','other','medication_administrations',{**body,'source_fhir_status':'completed'})]
        with patch.object(chart.store,'connect',side_effect=lambda **_: self.records(entries)):
            result = chart.answer(f'What state and clock were documented for {reference}? What reason was filed?', 'selected', [])
            unverified = chart.answer(f'Give the status and recorded time for {reference}.', 'unrelated', [])
        self.assertEqual(result['answer']['sources'],['r1'])
        self.assertIn('Access unavailable',result['answer']['headline'])
        self.assertIn('07:33:00Z',result['answer']['headline'])
        self.assertEqual(result['new_paid_api_calls'],0)
        self.assertEqual(unverified['answer']['status'],'partial')
        self.assertEqual(unverified['answer']['sources'],[])

    def test_named_source_reader_does_not_treat_treatment_or_comparison_as_a_scalar(self):
        with patch.object(chart.store,'connect',side_effect=AssertionError('the scalar route must decline')):
            self.assertIsNone(chart.named_record('Give the next dose for MedicationAdministration/test-dose.', 'selected', []))
            self.assertIsNone(chart.named_record('Compare MedicationAdministration/test-dose with the previous dose.', 'selected', []))
            self.assertIsNone(chart.named_record('For Observation/test-lab, give the value and prescribe treatment.', 'selected', []))

    def test_observation_comparison_keeps_its_sources_and_requires_matching_units(self):
        one, two = 'Observation/baseline','Observation/repeat'
        entries = [('r1','p','labs',{'source_observation_id':one,'value':3.2,'unit':'mmol/L','loinc':'2823-3'}),
                   ('r2','p','labs',{'source_observation_id':two,'value':4.6,'unit':'mmol/L','loinc':'2823-3'})]
        q = f'Give the values and units in {one} and {two}. Is the second reading higher?'
        with patch.object(chart.store,'connect',side_effect=lambda **_: self.records(entries)):
            result = chart.answer(q,'p',[])
            entries[1][3]['unit'] = 'mg/dL'
            differing = chart.answer(q,'p',[])
        self.assertIn('increased by 1.4 mmol/L',result['answer']['headline'])
        self.assertEqual({s['source_id'] for s in result['record_citations']['sources']},{one,two})
        self.assertEqual(differing['answer']['status'],'partial')
        self.assertIn('matching units',differing['answer']['headline'])

    def test_claims_scope_only_asks_for_missing_clock_and_resumes_with_it(self):
        question = ('Count medical claims and distinct patients for WH-PAYER-FIXTURE for service dates '
                    '2028-01-04 through 2028-01-25 from the claims file.')
        with patch.object(app,'_interactive',return_value=True), patch.object(app.ledger_store,'Ledger'):
            result = claim_receipts.missing_scope(object(),question)
        self.assertEqual(result['answer']['status'],'clarify')
        self.assertIn('cutoff',result['answer']['headline'])
        self.assertNotIn('service start',result['answer']['headline'])
        self.assertEqual(result['new_paid_api_calls'],0)
        paused = result['clarification_checkpoint']['tiered']
        with patch.object(claim_receipts,'answer',return_value={'answer':{'status':'answered'},'planner_receipt':{}}) as run:
            finished = claim_receipts.resume_scope(question,paused,'File cutoff of 2028-02-14')
        self.assertIn('2028-01-04 through 2028-01-25',run.call_args.args[0])
        self.assertIn('as of 2028-02-14',run.call_args.args[0])
        self.assertEqual(finished['question'],question)

    def test_no_silent_third_clock_or_count_for_filtered_requests(self):
        q = ('Count medical claims and distinct patients for WH-PAYER-FIXTURE for service dates '
             '2028-01-04 through 2028-01-25 from the claims file.')
        self.assertIsNone(claim_receipts.missing_scope(object(),q+' Exclude outpatient visits.'))
        ready = q.removesuffix(' from the claims file.')+' as of 2028-02-12.'
        self.assertIsNone(claim_receipts.missing_scope(object(),ready))
        self.assertIsNone(claim_receipts.source_limit('Compare claims and list every member with no visits for WH-PAYER-FIXTURE.'))

    def test_no_evidence_of_care_is_not_a_zero_count(self):
        result = claim_receipts.source_limit('Does the absence of claims in the WH-PAYER-FIXTURE feed prove that no visits occurred?')
        self.assertEqual(result['new_paid_api_calls'],0)
        self.assertIn('cannot establish',result['answer']['headline'])
        self.assertIn('independently documented encounters',result['answer']['headline'])
