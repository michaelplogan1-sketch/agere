"""Full-scope counts, independent source binding and selective repair."""
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

from clinical_core.agere.clinical import answer_release, ask_context, request_guard
from clinical_core.agere.tiered import evidence_first as ef, population_followup as pop, store
from tools.learning_loop.care_path_lessons import teach


class FollowupTests(TestCase):
    question = 'Among members booked for a valve check, how many went ahead with it?'

    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.path = Path(tmp)
        self.enterContext(mock.patch.dict(os.environ, AGERE_TRAINING_DIR=tmp,
            AGERE_COMPONENT_LEARNING='on', AGERE_RECURSIVE_IMPROVEMENT='on',
            AGERE_BOTTLED='on', AGERE_CLAUDE='off', AGERE_LOCAL_SQL='on'))
        self.file = self.path/'semantic.sqlite3'
        self.db = sqlite3.connect(self.file)
        self.addCleanup(self.db.close)
        self.db.executescript("""CREATE TABLE record(record_id,stream,event_date,payload,patient_id,available_date);
            CREATE TABLE patient(patient_id PRIMARY KEY);
            CREATE TABLE meta(key,value);INSERT INTO meta VALUES ('as_of','2033-05-20');""")
        self.addCleanup(store.DB_OVERRIDE.reset,store.DB_OVERRIDE.set(self.file))
        self.enterContext(mock.patch.object(store,'connect',side_effect=lambda:sqlite3.connect(self.file)))
        self.idx = 0
        teach()

    def note(self, member, day, text):
        self.idx += 1
        self.db.execute('INSERT OR IGNORE INTO patient VALUES(?)',(member,))
        data = dict(source_table='notes', patient_id=member, identity_status='matched', synthetic=True,
                    text=text, note_status='signed', source_document_id=f'DocumentReference/{self.idx}')
        self.db.execute('INSERT INTO record VALUES(?,?,?,?,?,?)',
            (f'AGR-{self.idx:024x}','notes',day,json.dumps(data),member,day))

    def populate(self,n):
        for i in range(n):
            member = f'person{i:04}'
            # Every third individual is outside the denominator. All of
            # those have completion evidence and must still be excluded.
            self.note(member,'2031-03-21','The valve check was '+ ('completed.' if i%2==0 else 'cancelled.'))
            self.note(member,'2031-01-01','The valve check was '+ ('ordered.' if i%3==0 else 'booked.'))
        self.db.commit()

    def ask(self,question=None,mutate=None):
        q = question or self.question
        with ask_context.request(None,q,source={'source_digest':'test'}) as ctx:
            r = ef.recover(q,None,0,self.path,allow_live=True,history_only=bool(question))
            self.assertIsNotNone(r)
            if mutate:
                mutate(r)
            return answer_release.finalize(q,r,ctx,record_database=self.file)

    def test_large_memberships_and_every_record(self):
        self.populate(1025)
        with mock.patch.object(request_guard,'select_packet',side_effect=AssertionError):
            reply = self.ask()
        self.assertEqual('answered',reply['answer']['status'])
        self.assertTrue(reply['answer']['headline'].startswith('342 of 683 '))
        self.assertEqual(1366,len(reply['record_citations']['sources']))
        self.assertEqual(1366,reply['evidence_contract']['record_citations_resolved'])
        step = next(v for v in reply['local_evidence_readers'] if v['status']=='aggregated')
        self.assertEqual((33,1025,2050),(step['batches'],step['patients'],step['records']))

    def test_32_and_33_are_complete(self):
        self.populate(32)
        self.assertIn('10 of 21',self.ask()['answer']['headline'])
        self.note('person0032','2031-01-10','The valve check was scheduled.')
        self.note('person0032','2031-02-10','The valve check was completed.')
        self.db.commit()
        self.assertIn('11 of 22',self.ask()['answer']['headline'])

    def test_new_denominator_member_detected_on_final_read(self):
        self.populate(34)
        def mutate(_):
            self.note('person0000','2031-02-01','The valve check was booked.')
            self.db.commit()
        self.assertEqual('partial',self.ask(mutate=mutate)['answer']['status'])

    def test_full_membership_and_citation_tampering(self):
        self.populate(53)
        # A failed revalidation suspends the stored binding. Probe each mutation
        # within frozen evaluation so one rejection cannot suppress the next.
        self.enterContext(mock.patch.dict(os.environ,AGERE_EVALUATION='1'))
        for change in (lambda r:r['record_citations']['sources'].pop(),
                       lambda r:r['record_citations']['sources'][-1].update(date='2000-01-01'),
                       lambda r:r['planner_receipt']['care_path_result'].update(matched='stale')):
            self.assertEqual('partial',self.ask(mutate=change)['answer']['status'])

    def test_one_ambiguous_history_never_silently_disappears(self):
        self.populate(70)
        self.note('person0042','2031-01-01','The valve check was completed.')
        self.db.commit()
        self.assertEqual('partial',self.ask()['answer']['status'])

    def test_residual_packet_only_and_negation_cannot_be_overruled(self):
        self.populate(37)
        self.note('person0001','2031-04-15','The valve check was not completed.')
        self.db.commit()
        with mock.patch.object(request_guard,'select_packet',return_value=({'1':'completed'},'selected')) as model:
            reply = self.ask()
        self.assertEqual('partial',reply['answer']['status'])
        data = json.loads(model.call_args.args[2])
        self.assertEqual({'1':'the valve check was not completed'},data['statements'])
        self.assertNotIn('person',model.call_args.args[2])
        self.assertNotIn('scheduled',model.call_args.args[2])

    def test_partial_does_not_become_a_verified_history(self):
        self.note('p','2031-01-01','The review was booked.')
        self.note('p','2031-02-01','The review was moved to next month.')
        self.db.commit()
        reply=self.ask('Was my review moved, and has it happened yet?')
        self.assertEqual('partial',reply['answer']['status'])
        self.assertTrue(reply['answer']['missing'])

    def test_narrative_parts_require_separate_original_records(self):
        self.note('p','2031-01-01','The fitting was booked.')
        self.note('p','2031-02-01','The fitting was cancelled.')
        self.note('p','2031-03-01','The fitting was completed.')
        self.db.commit()
        q='What happened to my first fitting, and did I ever get fitted?'
        self.assertEqual('answered',self.ask(q)['answer']['status'])
        def tamper(r):
            parts=r['planner_receipt']['followup_parts']
            parts['1']=parts['2']
        self.assertEqual('partial',self.ask(q,mutate=tamper)['answer']['status'])

    def test_no_filter_stripping(self):
        for q in (self.question[:-1]+' in April?', self.question.replace('members','saved members'),
                  'How many members attended a biopsy after it was booked?',
                  self.question.replace('valve check','valve check for women'),
                  self.question.replace('valve check','valve check before admission')):
            self.assertIsNone(pop.parse(q),q)

    def test_booking_synonyms_without_specific_prior_recipe(self):
        self.enterContext(mock.patch.dict(os.environ,AGERE_BOTTLED='off',AGERE_RECURSIVE_IMPROVEMENT='off'))
        for wording in ('booked','scheduled','set up'):
            for verb,outcome in [('missed it','missed'),('actually went','completed'),('ended up attending','completed')]:
                q=f'For members {wording} for a support group meeting, how many {verb}?'
                self.assertEqual(('scheduled',outcome),pop.parse(q).binding.operators)
        self.assertIsNone(pop.parse('For people booked for a urine test, how many ended up going?'))

    def test_ordered_procedure_requires_both_signed_stages(self):
        self.note('p','2031-01-01','We ordered a nerve study.')
        self.note('p','2031-02-01','Nerve study performed. Report to follow.')
        self.db.commit()
        reply=self.ask('Did she complete the nerve study that was ordered?')
        self.assertEqual('answered',reply['answer']['status'])
        self.assertEqual(2,len(reply['record_citations']['sources']))

    def test_attendance_must_follow_booking(self):
        self.note('p','2031-01-01','Patient attended the infusion visit.')
        self.note('p','2031-03-03','The infusion visit was booked.')
        self.db.commit()
        self.assertEqual('partial',self.ask('Was the infusion visit booked and did she attend it?')['answer']['status'])

    def test_unrelated_signature_does_not_prove_delivery_receipt(self):
        self.note('p','2031-01-01','Left without the oxygen tank.')
        self.note('p','2031-02-01','Oxygen tank delivered to the house.')
        self.note('p','2031-03-01','Signed for the oxygen training class.')
        self.db.commit()
        q='Was the oxygen tank delivered after discharge, and who signed for it?'
        self.assertEqual('partial',self.ask(q)['answer']['status'])

    def test_only_the_uncertain_phrase_is_sent_and_checked(self):
        self.populate(37)
        self.note('person0001','2031-04-15','The valve check was completed in clinic.')
        self.db.commit()
        with mock.patch.object(request_guard,'select_packet',return_value=({'1':'completed'},'selected')) as model:
            reply=self.ask()
        self.assertEqual('answered',reply['answer']['status'])
        self.assertTrue(reply['answer']['headline'].startswith('13 of 24 '))
        self.assertEqual({'1':'the valve check was completed in clinic'},json.loads(model.call_args.args[2])['statements'])

    def test_unrelated_notes_are_not_negative_outcomes(self):
        self.populate(33)
        self.note('other','2031-03-02','The eye visit was cancelled.')
        self.db.commit()
        reply=self.ask()
        self.assertTrue(reply['answer']['headline'].startswith('11 of 22 '))
        self.assertEqual(44,len(reply['record_citations']['sources']))
        self.assertEqual(1,reply['planner_receipt']['care_path_result']['unrelated'])
