import sqlite3
import unittest

from clinical_core.agere.tiered import visit_followup


class VisitFollowupTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE visit_group(visit_group_id,patient_id,start_date,end_date,has_inpatient,organization_id,transfer_in)')
        self.db.executemany('INSERT INTO visit_group VALUES(?,?,?,?,?,?,?)', [
            ('a','p','2028-12-28','2028-12-31',0,'site-a',None),
            ('b','p','2028-12-31','2028-12-31',1,'111',0),
            ('c','p','2029-01-30','2029-01-31',1,'site-b',1),
            ('d','p','2029-01-30','2029-02-01',1,'shared',None),
            ('e','p','2029-02-01','2029-02-03',1,None,None),
            ('f','p','2028-12-29',None,1,'site-a',0),
            ('g','other','2029-01-01','2029-01-02',1,'site-a',0),
        ])

    def test_cross_namespace_collisions_missing_sites_and_event_clock(self):
        self.db.execute('CREATE TABLE organization(organization_id,npi)')
        self.db.executemany('INSERT INTO organization VALUES(?,?)', [
            ('site-a','111'), ('site-b','shared'), ('shared','222'),
        ])
        visit_followup.install(self.db)
        rows = self.db.execute("""SELECT return_id,days_after_end,facility_comparison,return_transfer_in
            FROM ask_later_inpatient_visit WHERE index_id='a' ORDER BY return_id""").fetchall()
        self.assertEqual(rows,[('b',0,'same',0),('c',30,'different',1),('d',30,None,None),('e',32,None,None)])
        self.assertEqual(self.db.execute("SELECT count(*) FROM ask_later_inpatient_visit WHERE index_id='f' OR index_id=return_id").fetchone()[0],0)

    def test_warehouse_without_a_facility_directory_preserves_observed_returns(self):
        visit_followup.install(self.db)
        self.assertEqual(self.db.execute("""SELECT count(*),count(facility_comparison)
            FROM ask_later_inpatient_visit WHERE index_id='a' AND days_after_end BETWEEN 1 AND 30""").fetchone(),(2,0))
