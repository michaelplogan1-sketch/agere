import copy
import sqlite3
import unittest

from clinical_core.agere.clinical import answer_release, ask_context
from clinical_core.agere.tiered import discharge_events as events
from clinical_core.agere.tiered.evidence_delivery import EvidenceDelivery


class DischargeFindings(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript("""
          CREATE TABLE visit_group(visit_group_id,patient_id,start_date,end_date,principal_icd10,has_inpatient,discharge_known);
          CREATE TABLE member_month(patient_id,month,payer_id);
          CREATE TABLE prescription(record_id,patient_id,drug_name,ordered_date,first_fill_date);
          CREATE TABLE fill(fill_date);
          CREATE TABLE payer_claim(payer_claim_id,patient_id,discharge_date,paid_cents,payer_id,version_status,counts_in_metrics,
                                  final_status,claim_received_date,last_available_date);
          INSERT INTO visit_group VALUES ('a','p','2030-02-01','2030-02-07','I50.9',1,1),
              ('b','p','2030-04-01','2030-04-09','I50.1',1,1),('c','q','2030-02-01','2030-02-07','E11',1,1);
          INSERT INTO member_month VALUES ('p','2030-02','payer-A'),('p','2030-04','other'),('q','2030-02','payer-A');
          INSERT INTO prescription VALUES ('o1','p','furosemide','2030-02-03','2030-02-11'),
              ('o2','p','furosemide','2030-02-08',null),('o3','q','furosemide','2030-02-01','2030-02-02');
          INSERT INTO payer_claim VALUES ('c1','p','2030-02-07',null,'payer-A','current',1,'paid','2030-02-17','2030-02-21'),
              ('c2','p','2030-02-07',1000,'payer-A','superseded',0,'paid','2030-02-15','2030-02-18');
          INSERT INTO fill VALUES ('2030-02-11');
        """)
        self.plan = dict(start='2030-01-01',end='2030-12-31',principal=['I50'],membership='payer-A')
        self.rx = dict(**self.plan,link='prescription',order_end=1,drug_class='loop_diuretic',intervals=[[0,2],[3,9]],followup=9)
        self.claim = dict(**self.plan,link='claim',payer='payer-A',tolerance=1)

    def build(self, plan):
        index,_,_=events.index_rows(self.db,plan)
        src=events.sources(self.db,plan,index)
        rows=events.linked_rows(plan,src)
        events.verify(self.db,plan,rows,src)
        return rows,src

    def test_same_index_with_alternative_relations(self):
        rx,src=self.build(self.rx)
        claims,_=self.build(self.claim)
        self.assertEqual([x['event_id'] for x in rx],['a'])
        self.assertEqual(rx[0]['event_id'],claims[0]['event_id'])
        self.assertEqual(rx[0]['category'],'First fill on days 3–9')
        self.assertEqual(claims[0]['source_ids'],['c1'])
        self.assertEqual(claims[0]['category'],'Matching claims with only unknown paid amounts')
        # An equivalent ordering of the same source records is valid.
        rx[0]['source_ids'].reverse()
        events.verify(self.db,self.rx,rx,src)

    def test_corrupt_identity_membership_clock_and_source_link(self):
        rows,src=self.build(self.rx)
        for overrides in ({'event_id':'b'},{'patient_id':'q'},{'end_date':'2030-02-11'},
                          {'source_ids':['o3','o2']},{'category':'No qualifying order'},{'first_linked_fill':None}):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                events.verify(self.db,self.rx,[{**rows[0],**overrides}],src)
        self.db.execute("UPDATE member_month SET month='2030-03' WHERE patient_id='p' AND payer_id='payer-A'")
        with self.assertRaises(ValueError):
            events.verify(self.db,self.rx,rows,src)

    def test_source_status_change_is_checked_in_both_arms(self):
        rows,src=self.build(self.claim)
        self.db.execute("UPDATE payer_claim SET version_status='superseded' WHERE payer_claim_id='c1'")
        with self.assertRaises(ValueError):
            events.verify(self.db,self.claim,rows,src)
        rx,src=self.build(self.rx)
        self.db.execute("UPDATE prescription SET first_fill_date=NULL WHERE record_id='o1'")
        with self.assertRaises(ValueError):
            events.verify(self.db,self.rx,rx,src)

    def test_mutated_display_restored_and_source_change_withheld(self):
        q='Check the observed discharge groups.'
        result={'question':q,'planner_receipt':{},'answer':{'headline':'One eligible discharge.',
                'table':[{'discharges':1}],'status':'answered','limitations':[],'evidence_tables':[]}}
        with ask_context.request(None,q,source={'chart':'example'}) as ctx:
            answer_release.bind_computation(q,result,'discharge_events')
            bad=copy.deepcopy(result)
            bad['answer']['table'][0]['discharges']=99
            fixed=answer_release.finalize(q,bad,ctx)
            self.assertEqual(fixed['answer']['table'],[{'discharges':1}])
            self.assertEqual(fixed['release_decision']['decision'],'restored_verified_findings')
            self.assertEqual(answer_release.finalize(q,bad,{**ctx,'source':{'chart':'other'}})['answer']['table'],[])

    def test_sql_metadata_and_unopened_copy_cannot_substitute_for_note(self):
        q='What did the note say?'
        tracker=EvidenceDelivery(q)
        tracker.plan([{'request':q,'tool':'notes'}])
        tables=[{'sql':'SELECT record_id FROM clinical_note','columns':['record_id'],'rows':[['later']]}]
        tracker.bind([{'item':1,'table':1},{'item':1,'record_id':'later','quote':'Increase therapy.'}],
                     tables,{'earlier':{'date':'2030-01-01','spans':['Increase therapy.']}})
        self.assertEqual(tracker.open_items(),[q])
        tracker.bind([{'item':1,'record_id':'earlier','quote':'Increase therapy.'}],tables,
                     {'earlier':{'date':'2030-01-01','spans':['Increase therapy.']}})
        self.assertEqual(tracker.open_items(),[])

class SourceHandoff(unittest.TestCase):
    def test_original_position_label_and_empty_source(self):
        from clinical_core.agere.tiered.patient_fields import positional_readings
        names='name record_id patient_id event_date event_time value unit concept result_status'.split()
        catalog={'columns':{'measurement':names},'labels':{'rows':[['vitals','Systolic blood pressure supine','code','mmHg',1]]}}
        self.assertIn('Systolic blood pressure supine',positional_readings('How was my blood pressure?',catalog)[1])
        self.assertIsNone(positional_readings('What was my weight?',catalog))
        catalog['labels']['rows']=[]
        self.assertIsNone(positional_readings('Blood pressure?',catalog))

    def test_requested_causal_limit_preserves_clinician_documentation(self):
        from clinical_core.agere.tiered.evidence_delivery import interpretation_limit
        q='Say whether this shows that a low reading caused returns'
        self.assertIn('cannot establish causation',interpretation_limit(q,{'clause':q,'kind':'causation'}))
        self.assertIsNone(interpretation_limit('Review the notes. '+q,{'clause':q,'kind':'causation'}))

    def test_list_order_records_preserves_person_and_open_interval(self):
        from clinical_core.agere.tiered.evidence_delivery import requested_interval_orders
        db=sqlite3.connect(':memory:');self.addCleanup(db.close)
        db.executescript("""CREATE TABLE prescription(patient_id,record_id,ordered_date,drug_name);
            INSERT INTO prescription VALUES ('p','a','2026-01-03','x'),('q','b','2026-01-03','y'),('p','c','2026-01-08','z');""")
        q='Between visits, any prescriptions ordered?'
        s={'columns':['patient_id','previous_visit_date','appointment_date'],'rows':[['p','2026-01-01','2026-01-08']]}
        self.assertEqual([r[3] for r in requested_interval_orders(q,s,db)['rows']],['a'])
        self.assertIsNone(requested_interval_orders('Between visits which statin prescriptions?',s,db))

class AttributedRollup(unittest.TestCase):
    def test_rank_shares_preserve_membership_only_under_the_same_source(self):
        from clinical_core.agere.tiered import aco
        q="""WITH eligible AS (SELECT c.patient_id,c.paid_cents FROM payer_claim c WHERE EXISTS
               (SELECT 1 FROM member_month m WHERE m.patient_id=c.patient_id AND m.month=substr(c.service_from,1,7))),
             people AS (SELECT patient_id,sum(paid_cents) dollars FROM eligible GROUP BY patient_id),
             ranked AS (SELECT patient_id,dollars,row_number() OVER(ORDER BY dollars DESC) rn FROM people),
             total AS (SELECT sum(dollars) amount FROM people)
             SELECT r.patient_id,r.dollars,t.amount,(SELECT sum(dollars) FROM ranked WHERE rn<=5) top_amount
             FROM ranked r CROSS JOIN total t WHERE r.rn<=5"""
        self.assertTrue(aco._joined_membership(q))
        for good,bad in [('m.patient_id=c.patient_id','1=1'),('m.month=substr(c.service_from,1,7)','1=1'),
                         ('sum(dollars) amount FROM people','sum(paid_cents) amount FROM payer_claim'),
                         ('sum(dollars) amount','dollars amount'),('sum(dollars) FROM ranked','sum(paid_cents) FROM payer_claim'),
                         ('SELECT patient_id,dollars,row_number()','SELECT patient_id,(SELECT SUM(paid_cents) FROM payer_claim) dollars,row_number()')]:
            self.assertFalse(aco._joined_membership(q.replace(good,bad)))

class SpendingRanks(unittest.TestCase):
    def test_known_payments_keep_nulls_and_two_payer_clocks(self):
        from clinical_core.agere.tiered import claim_ranking
        db=sqlite3.connect(':memory:');self.addCleanup(db.close)
        db.executescript("""CREATE TABLE member_month(patient_id,month,payer_id);
          CREATE TABLE payer_claim(patient_id,payer_claim_id,service_from,version_status,counts_in_metrics,final_status,paid_cents,payer_id);
          INSERT INTO member_month VALUES ('a','2030-01','X'),('a','2030-01','X'),('b','2030-01','X');
          INSERT INTO payer_claim VALUES ('a','1','2030-01-01','current',1,'paid',200,'X'),
              ('b','2','2030-01-03','current',1,'paid',NULL,'X'),('a','3','2030-01-12','current',1,'paid',900,'Y'),
              ('a','4','2030-02-01','current',1,'paid',300,'X');
          CREATE VIEW ask_member_medical_claim AS SELECT p.*,p.payer_id AS attribution_payer_id FROM payer_claim p
              WHERE EXISTS(SELECT 1 FROM member_month m WHERE m.patient_id=p.patient_id AND m.payer_id=p.payer_id
                 AND m.month=substr(p.service_from,1,7));""")
        plan=dict(start='2030-01-01',end='2030-12-31',payer='X',limit=1)
        summary,_,detail=claim_ranking.execute('',plan,db)
        self.assertEqual((summary[0]['people_with_claims'],summary[0]['claims_with_unknown_payment'],summary[0]['known_paid_dollars']),(2,1,2))
        self.assertEqual(detail[0]['rows'],[[1,'a',1,0,2]])
        db.executescript('DROP VIEW ask_member_medical_claim; CREATE VIEW ask_member_medical_claim AS SELECT *,payer_id AS attribution_payer_id FROM payer_claim;')
        with self.assertRaises(ValueError): claim_ranking.execute('',plan,db)
