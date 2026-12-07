import sqlite3
import unittest

from clinical_core.agere.tiered import calendar_sql, chart_native, source_measurements


class ReceivedSourceExecution(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)

    def test_date_math_reaches_through_cte_without_changing_numeric_offsets(self):
        self.db.executescript("""
            CREATE TABLE fill(person TEXT, fill_date TEXT, dose REAL);
            INSERT INTO fill VALUES ('p','2028-05-02',4),('p','2028-07-04',5);
            CREATE TABLE lab(person TEXT, event_date TEXT);
            INSERT INTO lab VALUES ('p','2027-01-01'),('p','2028-04-30');
        """)
        proposed = """WITH anchors AS (SELECT person,min(fill_date) AS baseline FROM fill GROUP BY person)
            SELECT count(*) FROM anchors a JOIN lab l ON a.person=l.person
            WHERE l.event_date BETWEEN a.baseline - 7 AND a.baseline"""
        self.assertEqual(self.db.execute(proposed).fetchone(),(2,))
        actual = calendar_sql.bind(proposed,self.db)
        self.assertEqual(self.db.execute(actual).fetchone(),(1,))
        regular = "SELECT dose FROM fill WHERE dose BETWEEN dose - 1 AND 100"
        self.assertEqual(calendar_sql.bind(regular,self.db),regular)

    def test_current_final_missing_status_and_explicit_exclusion_are_distinct(self):
        self.db.executescript("""
            CREATE TABLE measurement(record_id TEXT,patient_id TEXT,event_date TEXT,concept TEXT,
                result_current INTEGER,result_status TEXT,excluded_reason TEXT,
                supersede_reason TEXT,unit TEXT,unit_canonical TEXT);
            INSERT INTO measurement VALUES
            ('a','p','2028-01-01','ldl',1,'corrected',NULL,NULL,'mg/dL','mg/dL'),
            ('b','p','2028-01-02','ldl',1,NULL,NULL,NULL,'mg/dL','mg/dL'),
            ('c','p','2028-01-03','ldl',0,'final',NULL,'duplicate',NULL,NULL),
            ('d','p','2028-01-04','ldl',1,'final','test_not_performed',NULL,NULL,NULL);
        """)
        source_measurements.install(self.db)
        verdicts = self.db.execute("""SELECT record_id,current_final,review_state,set_aside_reason
            FROM ask_measurement_result ORDER BY record_id""").fetchall()
        self.assertEqual(verdicts,[('a',1,'current_final',None),('b',0,'unverified','final status unknown'),
                                   ('c',0,'set_aside','duplicate'),('d',0,'set_aside','test_not_performed')])

    def test_source_page_preserves_scope_clock_paging_and_original_nulls(self):
        self.db.executescript("""
            CREATE TABLE record(record_id TEXT, patient_id TEXT, stream TEXT,
                event_date TEXT,recorded_date TEXT,available_date TEXT);
            CREATE TEMP TABLE chart_subject(patient_id TEXT PRIMARY KEY);
            INSERT INTO chart_subject VALUES ('mine');
            CREATE TEMP TABLE chart_field(record_id TEXT,stream TEXT,field_name TEXT,
                field_path TEXT,value,is_passage INTEGER);
        """)
        self.db.executemany("INSERT INTO record VALUES(?,?,'calls',?,'2029-01-01','2029-01-02')",
                            [(str(i),'mine',None if i==0 else '2028-12-31') for i in range(15)]+[('other','other','2028-12-31')])
        self.db.executemany("INSERT INTO chart_field VALUES(?,'calls','answer_status',?,?,0)",
                            [(str(i),'$."answer_status"',None if i==0 else 'completed') for i in range(15)])
        self.db.execute("""INSERT INTO chart_field VALUES('0','calls','text','$.text',NULL,1)""")
        first,notes=chart_native.source_records(self.db,{'stream':'calls'})
        second,_=chart_native.source_records(self.db,{'stream':'calls','offset':first['next_offset']})
        self.assertEqual(first['total_matching'],15)
        self.assertEqual(first['undated_in_stream_on_this_clock'],1)
        self.assertEqual(len(first['records'])+len(second['records']),15)
        self.assertEqual(notes,['0'])
        self.assertIsNone(first['records'][0]['fields']['answer_status'])
        self.assertFalse(any(x['id']=='other' for x in first['records']+second['records']))
        dated,_=chart_native.source_records(self.db,{'stream':'calls','start':'2029-01-01','clock':'recorded_date'})
        self.assertEqual(dated['total_matching'],15)
        with self.assertRaises(ValueError):
            chart_native.source_records(self.db,{'stream':'calls','clock':'pid'})

if __name__=='__main__':
    unittest.main()

