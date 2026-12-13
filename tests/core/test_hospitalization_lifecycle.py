"""Keep separate clocks and signed institutional adjudications in scope."""
import unittest

from clinical_core.agere.tiered import hospitalization_lifecycle as lifecycle


class HospitalizationLifecycle(unittest.TestCase):
    def test_turn_binds_only_one_explicit_stay_patient_claim_and_cutoff(self):
        question=('For inpatient episode Encounter/ward-stay and patient P-123, show the adjudication history '
                  'for claim WHN-CLM-aa12 and net signed payer-paid dollars as of 2041-04-18. Cite exact records.')
        expected=dict(patient='P-123',encounter='ward-stay',claim='WHN-CLM-AA12',view='billing',cutoff='2041-04-18')
        self.assertEqual(lifecycle.bind(question),expected)
        self.assertIsNone(lifecycle.bind(question+' Also predict mortality.'))
        self.assertIsNone(lifecycle.bind(question+' Compare to patient P-321.'))
        self.assertIsNone(lifecycle.bind(question+' As of 2041-04-19.'))
        self.assertIsNone(lifecycle.bind(question.replace('2041-04-18','2041-04-31')))

    def test_denial_and_recoupment_remain_distinct_from_payment(self):
        episode={'body':{'start_time':'2041-04-08','end_time':'2041-04-12'}}
        def entry(rid,claim,state,amount,day):
            return {'id':rid,'stream':'payer_medical_claims','available':day,'event':day,
                    'body':{'payer_claim_id':claim,'claim_status':state,'payer_id':'test',
                            'service_from':'2041-04-08','service_to':'2041-04-12','paid_amount':amount}}
        denied=entry('denied','WHN-CLM-aa12','denied',0,'2041-04-14')
        paid=entry('paid','WHN-CLM-aa12-R','paid',8100,'2041-04-21')
        recouped=entry('recoup','WHN-CLM-aa12-R','recouped',-2300,'2041-04-27')
        params={'claim':'WHN-CLM-AA12'}
        current,_,refs,missing=lifecycle._financial([denied,paid,recouped],episode,params)
        self.assertEqual(current,580000)
        self.assertEqual([ref['record_id'] for ref in refs],['denied','paid','recoup'])
        self.assertEqual(missing,[])
        self.assertEqual(lifecycle._financial([denied,paid],episode,params)[0],810000)
        recouped['body']['paid_amount']=2300
        self.assertIsNone(lifecycle._financial([denied,paid,recouped],episode,params)[0])
