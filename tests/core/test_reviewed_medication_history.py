"""Source-clock and payment-link regressions for longitudinal medication histories."""
import unittest

from clinical_core.agere.tiered import clinical_intake


class MedicationHistory(unittest.TestCase):
    def test_recoupment_preserves_the_original_payment_event(self):
        spec={'codes':{'123'},'medication_codes':{'123':'drug'},'ehr':{'eid'},'claims':{'plan'},'version':'v1'}
        payment=dict(ndc='123',claim_status='paid',transaction_date='2036-01-02',source_system='plan',payer_id='P')
        recoup=dict(ndc='123',claim_status='recouped',transaction_date='2036-01-04',source_system='plan',payer_id='P',
                    supersedes_record_id='paid')
        coverage=dict(source_system='eid',medication_timeline_review={'policy_version':'v1','coverage_by_medication_code':{'123':True}})
        records=[
            clinical_intake.Original('review','a','notes','2036-01-30','2036-01-30',coverage),
            clinical_intake.Original('paid','a','payer_pharmacy_claims','2036-01-01','2036-01-02',payment),
            clinical_intake.Original('recoup','a','payer_pharmacy_claims','2036-01-01','2036-01-05',recoup),
        ]
        values=list(clinical_intake._medication_timeline('medication',records,spec,('2036-01-01','2036-01-30'),'a'))
        index,events=values[0]
        self.assertEqual(index['coverage_complete'],1)
        self.assertEqual([event['state'] for event in events],['paid_claim','claim_recouped'])
        self.assertEqual(events[1]['medication_detail']['related_record_id'],'paid')

    def test_conflicting_link_never_resolves_to_one_of_two_payments(self):
        fields={'reverses_record_id':'paymentA','supersedes_record_id':'paymentB'}
        self.assertIsNone(clinical_intake.medication_payment_link('payer_pharmacy_claims',fields))
        self.assertEqual(clinical_intake.medication_payment_link('pharmacy_claims',fields),'paymentA')
        self.assertEqual(clinical_intake.medication_payment_link(
            'pharmacy_claim_transactions',{'original_transaction_record_id':'paymentC'}),'paymentC')
