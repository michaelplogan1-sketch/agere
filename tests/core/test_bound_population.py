import sqlite3
import unittest

from clinical_core.agere.tiered import population_query


class BoundPopulation(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE visit_group(visit_group_id,patient_id,organization_id,start_date,end_date,
                principal_icd10,disposition,has_ed,has_observation,has_inpatient,discharge_known);
            INSERT INTO visit_group VALUES
              ('a','p','West','2030-12-30','2031-01-02','J44.1','home',0,1,1,1),
              ('b','p','West','2031-08-01','2031-08-02','J44.1',NULL,0,0,1,1),
              ('c','q','West','2031-12-29','2031-12-30','J44.9',NULL,1,1,1,1),
              ('e','q','East','2032-01-03','2032-01-03','I50',NULL,1,0,0,1),
              ('f','q','West','2032-01-04','2032-01-05','I50',NULL,1,0,1,1),
              ('x','r','West','2031-11-04','2031-11-05','J44.1',NULL,1,0,1,0);
        """)
        self.question='Among known inpatient discharges during 2031 with principal diagnosis J44, count ED-only returns.'

    def test_downstream_uses_index_grain_and_all_followup_dates(self):
        scope=population_query.resolve(self.question,self.db)
        self.assertEqual(scope.base['rows'],[[3,2]])
        query="""WITH flags AS (SELECT index_id FROM later_visits WHERE has_ed=1 AND has_inpatient=0
            AND days_after BETWEEN 1 AND 10 GROUP BY index_id)
            SELECT count(*) AS eligible,count(f.index_id) AS with_return
            FROM index_discharges i LEFT JOIN flags f USING(index_id)"""
        self.assertEqual(scope.execute(query,self.db)['rows'],[[3,1]])
        self.assertEqual(population_query.resolve(self.question.replace('2031','2034'),self.db).execute(query,self.db)['rows'],[[0,0]])

    def test_other_dates_do_not_redefine_discharge_year(self):
        scope=population_query.resolve(self.question+' Was admission before January 1, 2031?',self.db)
        self.assertEqual(scope.params['end'],'2031-12-31')
        self.assertIsNone(population_query.resolve(self.question.replace('during 2031','during fiscal 2031'),self.db))
        with self.assertRaises(ValueError):
            scope.execute('SELECT count(*) FROM visit_group',self.db)
        with self.assertRaises(ValueError):
            scope.execute('WITH index_discharges AS (SELECT 1) SELECT * FROM index_discharges',self.db)


    def test_discharge_date_range_is_independent_of_followup_clock(self):
        question = ('For known inpatient discharges with principal J44 including subcodes and discharge dates '
                    'January through June 2031, how many returned in the following 30 days?')
        scope = population_query.resolve(question, self.db)
        self.assertEqual(scope.base['rows'], [[1, 1]])
        self.assertEqual((scope.params['start'], scope.params['end']), ('2031-01-01','2031-06-30'))
        self.assertIsNone(population_query.discharge_period('Find discharges with fills January through June 2031.'))


    def test_historical_specimen_uses_admission_clock_even_across_calendar_year(self):
        self.db.executescript("""
            CREATE TABLE measurement(patient_id,record_id,concept,event_date,value,unit,result_current,result_status,excluded_reason);
            INSERT INTO measurement VALUES
              ('p','r1','creatinine','2030-12-29',1.1,'mg/dL',1,'final',NULL),
              ('p','r2','creatinine','2030-12-30',1.3,'mg/dL',1,'final',NULL);
        """)
        scope = population_query.resolve(
            'For known inpatient discharges in calendar year 2031 with principal diagnosis J44, '
            'what final laboratory results preceded admission?', self.db)
        rows = scope.execute("""SELECT record_id,days_from_admission,during_stay
            FROM index_measurements WHERE index_id='a' ORDER BY record_id""", self.db)['rows']
        self.assertEqual(rows,[['r1',-1,0],['r2',0,1]])

    def test_ed_only_is_an_encounter_property(self):
        scope = population_query.resolve(
            'Of 2032 ED-only visits, which were followed by an inpatient visit?', self.db)
        self.assertEqual(scope.base['rows'],[[1,1]])
        rows = scope.execute('SELECT index_id,visit_group_id,days_after FROM later_visits WHERE has_inpatient=1',self.db)['rows']
        self.assertEqual(rows,[['e','f',1]])
        self.assertIsNone(population_query.resolve('Find patients with readmissions after 2032 ED-only visits.', self.db))

    def test_incident_use_keeps_restarts_and_independent_source_horizon(self):
        self.db.executescript("""
            CREATE TABLE fill(fill_id,patient_id,class_key,drug_class,fill_date,supply_end,days_of_data_before,new_user_180,class_fill_seq);
            INSERT INTO fill VALUES ('a','p','example','example','2030-01-01','2030-02-01',200,1,1),
              ('b','p','example','example','2031-01-01','2031-02-01',565,1,2),
              ('c','q','example','example','2031-09-01','2031-10-01',10,0,1),
              ('d','z','different','different','2034-01-01',NULL,90,0,1);
        """)
        scope=population_query.resolve('In 2031 how many people started a class after 180 days without a fill?',self.db)
        rows=scope.execute("""SELECT (SELECT count(*) FROM index_fill_candidates WHERE new_user_180=1),
            (SELECT COUNT(*) FROM person_fill_history WHERE patient_id='p'),
            (SELECT last_dispensing_date FROM dispensing_horizon)""",self.db)['rows']
        self.assertEqual(rows,[[1,2,'2034-01-01']])


    def test_references_to_current_source_records_do_not_require_a_saved_cohort(self):
        from clinical_core.agere.clinical.conversation import requires_saved_cohort
        self.assertFalse(requires_saved_cohort('How many measurements were final, and in what units were they reported?'))
        self.assertTrue(requires_saved_cohort('What measurements were available for those patients?'))
        self.assertTrue(requires_saved_cohort('What measurements did the previous cohort have?'))
