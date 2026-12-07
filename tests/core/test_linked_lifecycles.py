from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from clinical_core.agere.tiered import linked_lifecycle_review, store, structured_workflows


class SourceBoundLifecycle(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name)/'fixture.sqlite3'
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE meta(key,value);
            INSERT INTO meta VALUES('as_of','2030-03-01');
            CREATE TABLE record(record_id PRIMARY KEY,patient_id,stream,event_date,available_date,payload);
            CREATE TABLE prescription_fill(order_record_id,fill_record_id,fill_date);
        """)
        self.flags = patch.dict(os.environ, AGERE_TIERED_RECORD_LOOKUP='on')
        self.flags.start()
        self.addCleanup(self.flags.stop)
        self.binding = store.DB_OVERRIDE.set(self.path)
        self.addCleanup(store.DB_OVERRIDE.reset,self.binding)

    @staticmethod
    def ident(i):
        return f'WHL-R-{i:022x}'

    def row(self, i, stream, payload, *, day='2030-01-01', available='2030-01-02', patient='P-01'):
        self.db.execute('INSERT INTO record VALUES (?,?,?,?,?,?)',
                        (self.ident(i),patient,stream,day,available,json.dumps(payload)))
        self.db.commit()

    def evaluate(self, i, text, through='2030-01-20'):
        question = f'Trace {text} for record {self.ident(i)} available through {through}. Include exact record IDs.'
        plan = structured_workflows.compile_question(question)
        self.assertIsNotNone(plan)
        with closing(store.connect()) as db:
            columns, rows = store.run(plan.sql,plan.params,db)
        independent = linked_lifecycle_review.expected(self.db,plan.name,plan.params['anchor'],through)
        self.assertEqual(linked_lifecycle_review.canonical(rows),linked_lifecycle_review.canonical(independent))
        return [dict(zip(columns,row)) for row in linked_lifecycle_review.canonical(rows)]

    def test_referral_booking_report_and_confirmation_remain_distinct(self):
        self.row(1,'referrals',{'status':'requested'})
        self.row(2,'referral_status_updates',{'referral_record_id':self.ident(1),'status':'appointment_reported_booked',
                 'status_source':'patient_or_parent_report','service_performed_confirmed':False})
        self.row(3,'referral_status_updates',{'referral_record_id':self.ident(1),'status':'completed',
                 'service_performed_confirmed':True},patient='P-02')
        self.row(4,'referral_status_updates',{'referral_record_id':self.ident(1),'status':'completed',
                 'service_performed_confirmed':True},day='2030-01-18',available='2030-01-21')
        first = self.evaluate(1,'referral status updates and service confirmation')
        self.assertEqual([r['record_id'] for r in first],[self.ident(1),self.ident(2)])
        self.assertEqual(first[1]['documented_detail']['service_performed_confirmed'],0)
        later = self.evaluate(1,'referral status updates and service confirmation','2030-01-31')
        self.assertEqual(later[-1]['record_id'],self.ident(4))

    def test_laboratory_correction_keeps_both_original_versions_and_knowledge_cutoff(self):
        self.row(1,'laboratory_orders',{'status':'ordered','requested_tests_local':['potassium']})
        self.row(2,'laboratory_specimens',{'laboratory_order_record_id':self.ident(1),'status':'received'})
        self.row(3,'labs',{'laboratory_order_record_id':self.ident(1),'result_status':'final','name':'Potassium',
                 'unit':'mmol/L','value':5.1})
        self.row(4,'labs',{'laboratory_order_record_id':self.ident(1),'result_status':'corrected','name':'Potassium',
                 'unit':'mmol/L','value':4.1,'replaces_result_record_id':self.ident(3)},available='2030-02-01')
        self.row(5,'labs',{'result_status':'final','name':'Potassium','value':5.8})
        early = self.evaluate(1,'laboratory order specimen and result versions')
        self.assertEqual({r['record_id'] for r in early},{self.ident(i) for i in (1,2,3)})
        later = self.evaluate(1,'laboratory order specimen and result versions','2030-02-10')
        self.assertEqual(later[-1]['documented_detail']['replaces_result_record_id'],self.ident(3))

    def test_referral_business_id_needs_unique_same_patient_order(self):
        self.row(1,'referrals',{'referral_id':'SYN-REF-01','status':'sent'})
        self.row(2,'referral_status_updates',{'referral_id':'SYN-REF-01','status':'completed',
                                             'completed_encounter_date':'2030-01-08'})
        self.row(3,'referrals',{'referral_id':'SYN-REF-01','status':'sent'},patient='P-02')
        self.row(4,'referral_status_updates',{'referral_id':'SYN-REF-01','referral_record_id':self.ident(9),
                                             'status':'declined'})
        q = 'referral status updates and service confirmation'
        first = self.evaluate(1,q)
        self.assertEqual({r['record_id'] for r in first},{self.ident(1),self.ident(2)})
        self.assertIsNone(first[1]['documented_detail']['service_performed_confirmed'])
        self.row(5,'referrals',{'referral_id':'SYN-REF-01','status':'sent'},available='2030-01-30')
        refused = self.evaluate(1,q,'2030-02-01')
        self.assertEqual([r['record_id'] for r in refused],[self.ident(1)])

    def test_renewal_requires_new_order_evidence_before_linked_pharmacy_record(self):
        self.row(1,'received_prescription_requests',{'status':'received'})
        self.row(2,'prescription_restart_interviews',{'request_record_id':self.ident(1),'days_used_reported':0})
        self.row(3,'prescription_followthrough_reviews',{'request_record_id':self.ident(1),'new_prescription_issued':False,
                 'new_order_record_id':self.ident(4)})
        self.row(4,'medication_orders',{'status':'active'})
        self.row(5,'pharmacy_claim_transactions',{'transaction_status':'reversed'})
        self.db.execute('INSERT INTO prescription_fill VALUES (?,?,?)',(self.ident(4),self.ident(5),'2030-01-01'))
        self.db.commit()
        q = 'medication renewal use reports, review, new order and linked fills'
        before = self.evaluate(1,q)
        self.assertEqual({r['record_id'] for r in before},{self.ident(i) for i in (1,2,3)})
        self.row(6,'prescription_followthrough_reviews',{'request_record_id':self.ident(1),'new_prescription_issued':True,
                 'new_order_record_id':self.ident(4)},available='2030-01-22')
        after = self.evaluate(1,q,'2030-02-03')
        pharmacy, = (r for r in after if r['event_type']=='linked_pharmacy_record')
        self.assertEqual(pharmacy['status'],'reversed')

    def test_unbound_qualifier_is_not_swallowed(self):
        base = f'Trace referral status updates and service confirmation for {self.ident(1)} as of 2030-02-01.'
        self.assertIsNotNone(structured_workflows.compile_question(base+' Include exact record IDs.'))
        self.assertIsNone(structured_workflows.compile_question(base+' Include exact record IDs and recommend treatment.'))
        self.assertIsNone(structured_workflows.compile_question(base+' Include exact record IDs from 2030-01-15.'))
