import unittest

from clinical_core.agere.clinical.answer_check import checked_public, prepare_finding, quote_mismatches
from clinical_core.agere.clinical.answer_release import finalize


class AnswerCheckTest(unittest.TestCase):
    q = 'What was each patient’s systolic blood pressure?'
    table = {'sql':'select * from observation','columns':['patient_id','date','systolic'],
             'rows':[['P-1','2025-03-01',130],['P-1','2025-05-01',160],['P-2','2025-03-01',180]]}

    def finding(self,text,**kwargs):
        return prepare_finding(self.q, dict(text=text,tables=[1],**kwargs),[self.table])

    def test_borrowed_measurement_and_date(self):
        self.assertIsNotNone(self.finding('P-1 systolic was 180.'))
        self.assertIsNotNone(self.finding('On 2025-03-01 P-1 systolic was 160.'))
        self.assertIsNone(self.finding('On 2025-03-01 P-1 systolic was 130.'))

    def test_false_zero_and_nonunique_key(self):
        cell=dict(table=1,keys={'patient_id':'P-1'},values={'systolic':130})
        self.assertIsNotNone(self.finding('Result',cells=[cell]))
        cell['keys']['date']='2025-03-01'
        self.assertIsNone(self.finding('Result',cells=[cell]))
        cell['values']['systolic']=0
        self.assertIsNotNone(self.finding('Result',cells=[cell]))

    def test_changed_cached_view_and_supported_unknown(self):
        ctx={'original_question':self.q,'source':{'test':1}}
        result=finalize(self.q,{'answer':{'status':'answered','headline':'The record gives no reason.'}},ctx)
        self.assertEqual(result['release_decision']['shared_check']['state'],'delivered')
        self.assertEqual(checked_public(self.q,result,ctx,cached=True),result)
        changed={**result,'answer':{**result['answer'],'headline':'An adverse reaction was recorded.'}}
        self.assertEqual(checked_public(self.q,changed,ctx,cached=True)['answer']['status'],'partial')

    def test_personal_source_and_missing_view(self):
        ctx=dict(original_question=self.q,source={'chart_sha256':'expected'})
        personal=dict(answer='A value',source_sha256='other',rows=[{'systolic':160}])
        checked=checked_public(self.q,personal,ctx)
        self.assertFalse(checked.get('rows'))
        self.assertEqual(checked['release_decision']['shared_check']['state'],'source_mismatch')
        result=checked_public(self.q,{'answer':{'status':'answered','headline':'They are listed separately.'}})
        self.assertEqual(result['answer']['status'],'partial')

    def test_original_quotes_stay_in_one_field(self):
        self.assertEqual(quote_mismatches('“no adverse reactions”',[{'text':'No adverse reactions recorded'}]),[])
        self.assertTrue(quote_mismatches('“no adverse reactions”',[{'text':'No adverse'},{'text':'reactions'}]))
