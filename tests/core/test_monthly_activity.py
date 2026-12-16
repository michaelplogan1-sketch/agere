"""Reusable workflow checks with new event versions, conflicting evidence and negative scope."""
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from clinical_core.agere.clinical import answer_release, ask_context
from clinical_core.agere.tiered import monthly_activity as activity, reviewed_transfer


class MonthlyActivity(TestCase):
    visits = 'For appointments scheduled in 2030-05, how many were kept and how many were no-shows?'
    vaccines = 'In 2030-05 how many vaccine doses were administered and how many distinct patients received them?'

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)/'semantic.sqlite3'
        book = Path(temp.name)/'book.db'
        env = patch.dict(os.environ,AGERE_TIERED_DB=str(self.path),AGERE_TIERED_BOTTLES=str(book),
                         AGERE_BOTTLED='on',AGERE_CLAUDE='off',AGERE_ASK_MAX_USD='0')
        env.start()
        self.addCleanup(env.stop)
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE meta(key,value);
            INSERT INTO meta VALUES('version','test'),('source_digest','source'),('as_of','2030-05-30');
            CREATE TABLE record(record_id,patient_id,stream,event_date,payload,available_date);
        """)

    def post(self,event,status,seq=0,person='P',day='2030-05-13',received='2030-05-16'):
        body = dict(source_system='clinic', version_seq=seq)
        if event.startswith('a'):
            stream='appointments'
            body.update(appointment_id=event,scheduled_date=day,status=status)
        else:
            stream='immunizations'
            body.update(source_fhir_reference='Immunization/'+event,administration_status=status)
        rid='REC-'+str(self.db.execute('SELECT COUNT(*) FROM record').fetchone()[0]+1)
        self.db.execute('INSERT INTO record VALUES(?,?,?,?,?,?)',(rid,person,stream,day,json.dumps(body),received))
        self.db.commit()
        return rid

    def run_ask(self,q,damage=False):
        with ask_context.request(None,q,source={'version':1}) as context:
            result=activity.answer(q)
            if damage:
                result['answer']['sources'].pop()
            return answer_release.finalize(q,result,context,record_database=self.path)

    def test_slot_changes_receive_order_and_zero_groups(self):
        self.post('a1','booked')
        self.post('a1','fulfilled',1,day='2030-04-20')
        self.post('a2','no_show')
        current=self.post('a2','attended',1)
        self.post('a2','cancelled',2,received='2030-06-01')
        cancelled=self.post('a3','cancelled')
        out=self.run_ask(self.visits)
        self.assertEqual(out['answer']['sources'],[current,cancelled])
        self.assertIn('1 kept, 0 no-shows',out['answer']['headline'])
        self.assertEqual(out['evidence_contract']['completion_status'],'verified')

    def test_reuse_recalculates_both_counts_and_records(self):
        self.post('i1','completed')
        second=self.post('i2','administered')
        self.post('i3','historical',person='Q')
        self.post('i4','not-done',person='R')
        first=self.run_ask(self.vaccines)
        self.assertIn('2 doses administered, 1 distinct patient',first['answer']['headline'])
        replacement=self.post('i1','entered-in-error',1)
        q=self.vaccines.replace('doses were administered','shots were given')
        out=self.run_ask(q)
        self.assertIn(replacement,out['answer']['sources'])
        self.assertIn(second,out['answer']['sources'])
        self.assertEqual(out['bottle_reuse']['credited'],1)
        self.assertIn('1 dose administered',out['answer']['headline'])
        failed=self.run_ask(q,damage=True)
        self.assertEqual(failed['answer']['status'],'partial')
        self.assertEqual(failed['bottle_reuse']['credited'],0)

    def test_no_guessing_on_ties_or_identity_changes(self):
        for person,seq in [('P',0),('Q',1)]:
            self.db.execute('DELETE FROM record')
            self.post('a1','fulfilled')
            self.post('a1','cancelled',seq,person=person)
            out=self.run_ask(self.visits)
            self.assertEqual(out['answer']['status'],'partial')
            self.assertFalse(out['answer']['sources'])

    def test_do_not_expand_scope_or_apply_an_ambiguous_qualifier(self):
        for suffix in (' only for cardiology',' before discharge',' in 2030-04',' except adults',' for those patients',
                       ' and list the patients',' split by facility',' but not cancellations',' above age 50'):
            self.assertIsNone(activity.intent(self.visits+suffix))
            self.assertIsNone(activity.intent(self.vaccines+suffix))
        self.assertIsNone(activity.intent(self.vaccines.replace('vaccine','influenza vaccine')))
        self.assertFalse(activity.local_antecedent('Of them, how many received vaccinations?'))
        self.assertTrue(activity.local_antecedent(self.vaccines))

    def test_reviewed_terms_cannot_change_the_month(self):
        q=self.visits.replace('scheduled in','on the books in')
        with reviewed_transfer.trial(()):
            self.assertIsNone(activity.intent(q))
        self.assertEqual(activity.intent(q),(activity.SCHEDULE,'2030-05'))
        self.assertIsNone(activity.intent(q.replace('2030-05','2030-50')))

    def governed(self):
        self.db.executescript("""
            UPDATE meta SET value='semantic-layer/20' WHERE key='version';
            CREATE TABLE appointment(appointment_id,patient_id,scheduled_date,final_status);
            CREATE TABLE immunization(record_id,patient_id,event_date,status,available_date);
        """)

    def test_earlier_booking_and_later_status_require_separate_citations(self):
        self.governed()
        self.db.execute("INSERT INTO appointment VALUES('a','P','2030-05-13','attended')")
        original=self.post('a','booked')
        final=self.post('a','attended',1,day=None)
        got=self.run_ask(self.visits)
        self.assertEqual(got['answer']['sources'],[final,original])
        self.assertEqual(got['evidence_contract']['completion_status'],'verified')
        self.db.execute("UPDATE appointment SET final_status='no_show'")
        self.db.commit()
        self.assertEqual(self.run_ask(self.visits)['answer']['status'],'partial')

    def test_undated_doses_need_explicit_scope_and_historical_doses_do_not_count(self):
        self.governed()
        self.db.executescript("""
            INSERT INTO immunization VALUES
                ('WHR-dose','P','2030-05-13','completed','2030-05-16'),
                ('WHC-dose','P','2030-05-14','historical','2030-05-16'),
                ('WHM-dose','P',NULL,'completed','2030-05-16');
            INSERT INTO record SELECT record_id,patient_id,'immunizations',event_date,
                json_object('source_system','registry','administration_status',status),available_date
                FROM immunization;
        """)
        base='Show distinct patients and doses administered for immunizations in 2030-05'
        self.assertEqual(self.run_ask(base)['answer']['status'],'partial')
        q=base+' using dated records'
        result=self.run_ask(q)
        self.assertIn('1 dose administered, 1 distinct patient.',result['answer']['headline'])
        self.assertEqual(set(result['answer']['sources']),{'WHR-dose','WHC-dose'})
        self.assertIn('Excluded 1 undated record',result['answer']['headline'])
        self.assertFalse(result.get('bottle_reuse'))
        self.assertEqual(self.run_ask(q)['bottle_reuse']['credited'],1)
        self.assertEqual(self.run_ask(base)['answer']['status'],'partial')
