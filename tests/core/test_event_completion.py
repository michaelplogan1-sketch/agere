import sqlite3
import unittest

from clinical_core.agere.clinical import population_scope
from clinical_core.agere.tiered import event_facts, evidence_delivery, store


class EventCompletion(unittest.TestCase):
    def test_definition_and_missing_population(self):
        observed = 'In our network, how many patients had a final numeric sodium result above 140?'
        self.assertIsNone(population_scope.missing_scope(observed))
        self.assertIsNotNone(population_scope.missing_scope('How many patients in our network have CKD?'))
        self.assertIsNone(population_scope.event_population('Of the previous cohort, how many patients had a lab result?'))

    def test_repeat_crosses_year_and_preserves_unfinished_windows(self):
        db=sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('CREATE TABLE measurement(patient_id, event_date, concept, unit_canonical, value_canonical, result_current, result_status, value_censor, excluded_reason)')
        for person,day,value in [('a','2028-12-29',150),('a','2029-01-02',130),('b','2028-12-31',151),('c','2028-11-01',152)]:
            db.execute("INSERT INTO measurement VALUES(?,?,'sodium','mmol/L',?,1,'corrected',NULL,NULL)",(person,day,value))
        args=dict(concept='sodium',unit='mmol/L',op='>',threshold=149,low_day=1,high_day=7,statuses=['corrected'],start='2028-01-01',end='2028-12-31')
        rows,_=event_facts.repeat(db,args,None,'2029-01-03',[('sodium','mmol/L')])
        self.assertEqual(rows,[dict(people=3,with_repeat=1,without_repeat=1,incomplete_window=1)])

    def test_linked_date_requires_same_person_and_visible_encounter(self):
        db=sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('CREATE TABLE clinical_note(record_id,patient_id,encounter_id,available_date)')
        db.execute('CREATE TABLE visit(patient_id,encounter_id,event_date,available_date)')
        db.execute("INSERT INTO clinical_note VALUES('n','p','e','2028-09-05')")
        db.executemany('INSERT INTO visit VALUES(?,?,?,?)',[('other','e','2027-10-01','2027-10-01'),('p','e','2028-09-01','2028-09-10')])
        self.assertEqual(store.note_visit_dates(['n'],db,'2028-09-06'),{})
        self.assertEqual(store.note_visit_dates(['n'],db,'2028-10-01'),{'n':'2028-09-01'})

    def test_cannot_shortcut_unbound_request_or_source(self):
        q='Count appointments and explain why people cancelled.'
        tracker=evidence_delivery.EvidenceDelivery(q)
        tracker.plan([{'request':'Count appointments','tool':'sql'}])
        table={'sql':'select count(*) as appointments from appointment','rows':[[5]],'columns':['appointments'],'params':{}}
        tracker.bind([{'item':1,'table':1}],[table],{})
        self.assertFalse(tracker.complete_sql_batch([table],0,[{'covers':[1]}]))
        tracker=evidence_delivery.EvidenceDelivery('Count appointments')
        tracker.plan([{'request':'Count appointments','tool':'sql'}]);tracker.bind([{'item':1,'table':1}],[table],{})
        self.assertTrue(tracker.complete_sql_batch([table],0,[{'covers':[1]}]))
