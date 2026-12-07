import sqlite3
import unittest

from clinical_core.agere.tiered import event_facts, event_intersection


class ScopedIntersections(unittest.TestCase):
    def test_period_binds_every_set_before_join_and_deduplication(self):
        q = 'In calendar 2028, how many patients had both a positive housing screen and a cancelled appointment?'
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('create table social_need(patient_id,need,positive,source_stream,event_date)')
        db.execute('create table appointment(patient_id,final_status,scheduled_date)')
        db.executemany("insert into social_need values(?,'housing',1,'screens',?)", [
            ('old', '2027-12-31'), ('repeat', '2028-01-01'), ('repeat', '2028-12-31'), ('screen_only', '2028-01-01')])
        db.executemany("insert into appointment values(?,'cancelled',?)", [
            ('repeat', '2028-12-31'), ('old', '2028-01-01'), ('screen_only', '2029-01-01')])
        args = dict(left=dict(source='screen',filters=dict(need='housing',positive=1)),
                    right=dict(source='appointment',filters=dict(final_status='cancelled')))
        self.assertEqual(event_facts.family(q,False), 'intersection')
        domain = event_intersection.vocabulary(db, q, False)
        rows, _ = event_intersection.execute(q,args,domain,None,'2029-01-02',db,event_facts.select)
        self.assertEqual([rows[0][k] for k in ('left_count','right_count','intersection_count')], [2,2,1])

    def test_distinct_periods_and_chronology_are_handed_back(self):
        for q in ['In 2028 which patients had both a screen and a visit within 10 days?',
                  'Which patients had both a visit in 2028 and a screen in 2029?',
                  'In the first quarter of 2028 which patients had both a visit and a screen?']:
            self.assertFalse(event_intersection.applicable(q,False))

    def test_planner_scope_reaches_ctes_and_rejects_all_year_denominators(self):
        q = 'For calendar 2028 how many patients had both a housing screen and a cancelled appointment that year?'
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('create table social_need(patient_id,event_date)')
        db.execute('create table appointment(patient_id,scheduled_date)')
        db.executemany('insert into social_need values(?,?)',[('a','2027-12-31'),('b','2028-01-01')])
        db.executemany('insert into appointment values(?,?)',[('a','2028-01-01'),('b','2028-12-31')])
        sql = 'WITH screening AS (SELECT patient_id FROM social_need) SELECT count(DISTINCT s.patient_id) AS people FROM screening s JOIN appointment a ON s.patient_id=a.patient_id'
        self.assertEqual(db.execute(sql).fetchone(), (2,))
        self.assertEqual(db.execute(event_intersection.planner_query(q,sql)).fetchone(), (1,))
        with self.assertRaisesRegex(ValueError, 'all-years'):
            event_intersection.planner_query(q,sql.replace('AS people', 'AS all_years'))
        self.assertEqual(event_intersection.planner_query(q+' Include prior history.',sql),sql)
