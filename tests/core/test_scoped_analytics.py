import sqlite3
import unittest

from clinical_core.agere.tiered import aco, scoped_analytics, store


class ScopedAnalytics(unittest.TestCase):
    def test_grouped_claims_require_the_same_member_and_service_month(self):
        sql = """SELECT pc.discharge_status, sum(pc.paid_cents) FROM payer_claim pc
            WHERE substr(pc.service_from,1,7)='2028-10'
            AND EXISTS (SELECT 1 FROM member_month mm WHERE mm.patient_id=pc.patient_id
                        AND mm.month='2028-10') GROUP BY 1"""
        self.assertTrue(aco.membership_evidence([{'sql':sql}]))
        for change in (sql.replace("mm.month='2028-10'","mm.month='2028-09'"),
                       sql.replace('mm.patient_id=pc.patient_id','mm.patient_id=mm.patient_id'),
                       sql.replace('AND EXISTS','OR EXISTS')):
            self.assertFalse(aco.membership_evidence([{'sql':change}]))

    def test_intersection_requires_equivalent_period_payer_and_person(self):
        sql = """WITH cohort AS (SELECT DISTINCT patient_id FROM ask_member_period WHERE attribution_month='2027-04' AND attribution_payer_id='P'),
            labs AS (SELECT DISTINCT patient_id FROM ask_member_measurement WHERE attribution_month='2027-04' AND attribution_payer_id='P'),
            fills AS (SELECT DISTINCT patient_id FROM ask_member_dispensing WHERE attribution_month='2027-04' AND attribution_payer_id='P')
            SELECT count(*) FROM cohort m LEFT JOIN labs l ON l.patient_id=m.patient_id LEFT JOIN fills f ON m.patient_id=f.patient_id"""
        self.assertTrue(aco.membership_evidence([{'sql':sql}]))
        for changed in (sql.replace("ask_member_measurement WHERE attribution_month='2027-04'","ask_member_measurement WHERE attribution_month='2027-03'"),
                        sql.replace("attribution_payer_id='P')\n            SELECT count", "attribution_payer_id='Q')\n            SELECT count"),
                        sql.replace('m.patient_id=f.patient_id','f.patient_id=f.patient_id')):
            self.assertFalse(aco.membership_evidence([{'sql':changed}]))

    def test_nonmatching_discharges_and_duplicate_specimens(self):
        db=sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE visit_group(visit_group_id,patient_id,end_date,principal_icd10,has_inpatient,discharge_known);
            INSERT INTO visit_group VALUES('x','a','2028-05-31','N18.4',1,1),('y','b','2028-05-30','N18',1,1),
                ('z','c','2028-05-30','N18',1,0),('w','a','2028-05-28','I50',1,1);
            CREATE TABLE measurement(patient_id,event_date,concept,result_current,result_status,excluded_reason);
            INSERT INTO measurement VALUES('a','2028-06-01','sodium',1,'final',NULL),('a','2028-06-02','sodium',1,'amended',NULL),
                ('b','2028-06-01','sodium',1,'preliminary',NULL);
        """)
        q='Of inpatient discharges in May 2028 with principal diagnosis N18, how many had a final current sodium specimen collected days 1–3 after discharge?'
        table,=scoped_analytics.prepare(q,db)
        self.assertEqual(table['rows'],[[2,1,50.0]])
        self.assertTrue(table['scope_check_required'])
        empty,=scoped_analytics.prepare(q.replace('N18','J45'),db)
        self.assertEqual(empty['rows'],[[0,0,None]])
        self.assertEqual(scoped_analytics.calendar_period(q.replace('May 2028','fiscal 2028')),None)


    def test_collection_cutoff_does_not_supply_an_unasked_month_start(self):
        store.clear_caches()
        self.addCleanup(store.clear_caches)
        db=sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript('''
            CREATE TABLE meta(key,value);
            INSERT INTO meta VALUES ('as_of','2031-12-31');
            CREATE TABLE measurement(patient_id,concept,event_date,available_date,value,value_censor,unit,record_id,
                result_status,result_current,excluded_reason,superseded_by_record_id);
            INSERT INTO measurement VALUES ('p','potassium','2031-03-24','2031-03-25',4.5,NULL,'mmol/L','march','final',1,NULL,NULL),
                ('p','potassium','2031-04-02','2031-04-04',4.1,NULL,'mmol/L','april','final',1,NULL,NULL);
        ''')
        question='As of the April 2, 2031 visit, what was the most recent final potassium on or before that date?'
        observed=scoped_analytics.measurement_projection(question,db,('2031-04-01','2031-04-30'),'p')
        self.assertEqual(observed[0]['rows'][0][5], 'march')
        self.assertNotIn('start',observed[0]['params'])
        collection='What was the latest final potassium collected on or before 2031-04-02?'
        observed=scoped_analytics.measurement_projection(collection,db,None,'p')
        self.assertEqual(observed[0]['rows'][0][5], 'april')
