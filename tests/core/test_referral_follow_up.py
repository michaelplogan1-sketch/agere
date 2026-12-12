from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from clinical_core.agere.clinical import ask_context
from clinical_core.agere.onboarding import workspace_stack
from clinical_core.agere.tiered import bottles, referral_follow_up, store


class NativeReferralFollowUpTest(unittest.TestCase):
    def test_cutoff_and_subject_bind_the_exact_original_chart_and_claims(self):
        patient='AGP-000000000001'
        other='AGP-000000000002'
        root='ServiceRequest/renal'
        scope='2029-05-02 through 2029-05-10'
        question=f'For patient {patient}, was the nephrology referral completed by CUTOFF? Count the medical claim headers for service dates {scope}. Cite the original records.'
        with TemporaryDirectory() as temporary:
            path=Path(temporary)/'semantic.sqlite3'
            with closing(sqlite3.connect(path)) as db,db:
                db.executescript('''
                    CREATE TABLE meta(key,value);
                    INSERT INTO meta VALUES ('as_of','2029-05-31');
                    CREATE TABLE patient(patient_id);
                    CREATE TABLE record(record_id,patient_id,stream,event_date,available_date,payload);
                    CREATE TABLE retired_source_record AS SELECT * FROM record WHERE 0;
                ''')
                db.executemany('INSERT INTO patient VALUES (?)',[(patient,),(other,)])
                def insert(table,rid,owner,stream,day,arrival,payload):
                    db.execute(f'INSERT INTO {table} VALUES (?,?,?,?,?,?)',(rid,owner,stream,day,arrival,json.dumps(payload)))
                order={'source_system':'fhir:test','source_fhir_reference':root,'source_fhir_status':'active',
                       'source_fhir_is_referral':True,'name':'Nephrology consult'}
                encounter={'source_system':'fhir:test','source_fhir_reference':'Encounter/renal',
                           'source_fhir_status':'finished','source_fhir_links':{'basedOn':[root]}}
                claim={'service_from':'2029-05-09','claim_status':'paid'}
                insert('record','order',patient,'service_requests','2029-05-03','2029-05-03',order)
                insert('retired_source_record','visit',patient,'encounters','2029-05-09','2029-05-13',encounter)
                insert('record','correction',patient,'encounters','2029-05-09','2029-05-15',
                       {**encounter,'source_fhir_status':'entered-in-error'})
                insert('record','other-visit',other,'encounters','2029-05-09','2029-05-09',encounter)
                insert('record','claim',patient,'payer_medical_claims','2029-05-10','2029-05-10',claim)
                insert('record','late-claim',patient,'payer_medical_claims','2029-05-10','2029-05-21',claim)
                insert('record','other-claim',other,'payer_medical_claims','2029-05-10','2029-05-10',claim)
            def ask(day):
                text=question.replace('CUTOFF',day)
                token=store.DB_OVERRIDE.set(path)
                try:
                    with (bottles.bind(Path(temporary)/'bottles.sqlite3'),
                          ask_context.request(None,text,source={'source_digest':'test'})):
                        return referral_follow_up.answer(text)
                finally:
                    store.DB_OVERRIDE.reset(token)
            early=ask('2029-05-12')
            self.assertIn('No completed visit',early['answer']['headline'])
            self.assertEqual(early['answer']['sources'],['order','claim'])
            complete=ask('2029-05-14')
            self.assertIn('completed referral visit on 2029-05-09',complete['answer']['headline'])
            self.assertEqual(complete['answer']['sources'],['order','visit','claim'])
            updated=ask('2029-05-16')
            self.assertIn('marked entered-in-error',updated['answer']['headline'])
            self.assertEqual(updated['answer']['sources'],['order','correction','claim'])
            visible=workspace_stack.envelope(updated)
            self.assertEqual(visible['final_tier'],'native_referral_follow_up')
            self.assertEqual([row['record_id'] for row in visible['record_citations']['sources']],updated['answer']['sources'])
            self.assertEqual(visible['new_paid_api_calls'],0)
