import unittest

from clinical_core.agere.clinical.dose import dispense_amount
from clinical_core.agere.tiered import cohort_evidence, indexed_note_review, medication_cohort, note_selection


class CohortEvidenceTests(unittest.TestCase):
    def test_count_alone_cannot_certify_matrix(self):
        rows=[{'person':'a','item':'x'}, {'person':'a','item':'x'}]
        coverage=cohort_evidence.matrix_coverage(['a'],['x','y'],rows,'person','item')
        self.assertFalse(coverage['complete'])
        self.assertEqual(coverage['missing'],[('a','y')])

    def test_dispense_math_requires_units_or_supported_directions(self):
        self.assertEqual(dispense_amount('drug 5 mg tablet',None,None,60,None,30)[0],10)
        self.assertIsNone(dispense_amount('drug 5 mg/mL',None,None,60,None,30)[0])
        self.assertIsNone(dispense_amount('drug 5 mg tablet','5 mg','if needed daily',60,'mg',30)[0])

    def test_unreadable_row_stays_selected_without_becoming_a_negative(self):
        summary={'_relation':{'rows':[['n1','no',None,None],['n2',None,None,None]]},'unresolved_checks':[]}
        self.assertEqual(note_selection.review_coverage(summary),['n1'])
        self.assertEqual(summary['decision_coverage'],{'expected':2,'delivered':1,'complete':False})
        self.assertEqual(len(summary['_relation']['rows']),2)

    def test_cross_pillar_quote_is_rejected(self):
        doc={'text':'Stopped lisinopril due to cough.'}
        review=indexed_note_review._bind([['beta_blocker','gap_reason',0,0]],medication_cohort,
            doc,indexed_note_review.sentences(doc['text']))
        self.assertIsNone(review)
