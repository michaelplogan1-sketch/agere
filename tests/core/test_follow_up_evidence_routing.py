"""Evidence roles and cutoffs must survive natural wording and answer release."""
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from clinical_core.agere.clinical import ask_context, evidence_contract, follow_up_intent


PATIENT='AGP-123456789abc'
MED=(f'For patient {PATIENT}, how many paid fills for metformin remain once reversals are applied? '
     'Use dispensing dates 2041-03-05 to 2041-03-15 and only records on file by 2041-03-19. '
     'What does the phone note document about taking metformin? Give the exact source records.')
REF=(f'Did the referral to endocrinology finish for patient {PATIENT} as of 2041-03-19? '
     'Tally medical claim headers for services dated 2041-03-05 to 2041-03-15. Cite the original records.')


class FollowUpEvidenceRouting(unittest.TestCase):
    def test_paraphrase_changes_no_scope_and_cutoff_changes_only_one_binding(self):
        result=follow_up_intent.medication(MED)
        self.assertIsNotNone(result)
        self.assertEqual(result[1],{'drug':'metformin','cutoff':'2041-03-19','start':'2041-03-05','end':'2041-03-15'})
        self.assertEqual(follow_up_intent.medication(MED.replace('how many', 'count')),result)
        self.assertEqual(follow_up_intent.medication(MED.replace('2041-03-19','2041-03-22')),
                         (result[0],{**result[1],'cutoff':'2041-03-22'}))
        self.assertEqual(follow_up_intent.referral(REF.replace('finish','get completed'))['specialty'],'endocrinology')

    def test_do_not_grab_requests_with_unbound_constraints(self):
        for added in (' Also compute average paid amount.',
                      ' Include only commercial members.',
                      ' Compare to all other patients.',
                      ' Count another medication, lisinopril.'):
            self.assertIsNone(follow_up_intent.medication(MED+added),added)
            self.assertIsNone(follow_up_intent.referral(REF+added),added)
        self.assertIsNone(follow_up_intent.medication(MED.replace('taking metformin','taking losartan')))
        self.assertIsNone(follow_up_intent.medication(MED.replace('the phone note','the payer feed')))
        self.assertIsNone(follow_up_intent.medication(MED+' As of 2041-03-21.'))
        self.assertIsNone(follow_up_intent.referral(REF.replace('2041-03-15','2041-03-20')))

    def test_release_keeps_verified_source_when_another_finding_is_missing(self):
        with TemporaryDirectory() as directory:
            path=Path(directory)/'test.sqlite3'
            reference='AGR-23456789abcdef0123456789'
            with closing(sqlite3.connect(path)) as db,db:
                db.execute('CREATE TABLE record(record_id,patient_id,available_date)')
                db.execute('INSERT INTO record VALUES (?,?,?)',(reference,PATIENT,'2041-03-15'))
            with ask_context.request(None,MED) as context:
                ask_context.evidence_checklist('medication',{'cutoff':'2041-03-19'},[
                    {'id':'paid_fills','request':'Paid fills','status':'resolved','evidence_ids':[reference]},
                ],required=['paid_fills','chart_use'])
                result={'answer':{'status':'answered','headline':'One paid fill.','sources':[reference]}}
                checked=evidence_contract.protect(result,context,database=path)
                self.assertEqual(checked['answer']['status'],'partial')
                self.assertEqual(checked['answer']['sources'],[reference])
                self.assertEqual(checked['evidence_contract']['request']['availability_cutoffs'],['2041-03-19'])
                self.assertEqual(checked['evidence_contract']['open_requirements'],['Required source finding missing: chart_use.'])
