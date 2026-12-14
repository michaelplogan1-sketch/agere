"""Patient, FHIR identifiers and cutoff are independently validated."""
import unittest
from bench.post_discharge_sources import prompt
from clinical_core.agere.tiered import post_discharge_evidence


class PostDischargeEvidence(unittest.TestCase):
    def test_rejects_other_patient_dates_and_added_unsupported_work(self):
        question=prompt({'names':{k:'example-'+k for k in ('stay','order','observation','referral','note')}},
                        'patient','2042-03-26','AGP-123456789abc')
        result=post_discharge_evidence.bind(question)
        self.assertEqual(result['stay'],'example-stay')
        self.assertEqual(result['cutoff'],'2042-03-26')
        self.assertIsNone(post_discharge_evidence.bind(question+' Compare with patient AGP-abcdef123456.'))
        self.assertIsNone(post_discharge_evidence.bind(question+' What medication dose should be prescribed?'))
        self.assertIsNone(post_discharge_evidence.bind(question+' As of 2042-03-27.'))
        self.assertIsNone(post_discharge_evidence.bind(question.replace('2042-03-26','2042-02-31')))
