"""A learned method can change topics and scopes, never the underlying evidence."""
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

from clinical_core.agere.clinical import answer_release, ask_context, request_guard, transfer
from clinical_core.agere.tiered import care_path, evidence_first as ef, store
from tools.learning_loop.care_path_lessons import teach


class TestNarrativeTransfer(TestCase):
    question = 'Among members booked for a device check, how many got it done?'

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.enterContext(mock.patch.dict(os.environ, AGERE_TRAINING_DIR=tmp.name,
            AGERE_COMPONENT_LEARNING='on', AGERE_RECURSIVE_IMPROVEMENT='on',
            AGERE_BOTTLED='on', AGERE_CLAUDE='off', AGERE_LOCAL_SQL='on'))
        self.file = self.path/'semantic.sqlite3'
        self.db = sqlite3.connect(self.file)
        self.addCleanup(self.db.close)
        self.db.executescript("""CREATE TABLE record(record_id,stream,event_date,payload,patient_id,available_date);
            CREATE TABLE patient(patient_id);INSERT INTO patient VALUES('one'),('two'),('three');
            CREATE TABLE meta(key,value);INSERT INTO meta VALUES ('as_of','2033-05-20');""")
        for name, event in [('one','scheduled'),('two','ordered'),('three','scheduled')]:
            self.add(name, 1, f'The device check was {event}.')
            self.add(name, 3, 'The patient completed the device check.' if name != 'three'
                     else 'The device check was cancelled.')
        token = store.DB_OVERRIDE.set(self.file)
        self.addCleanup(store.DB_OVERRIDE.reset, token)
        self.enterContext(mock.patch.object(store,'connect',side_effect=lambda:sqlite3.connect(self.file)))

    def add(self, person, day, text):
        ident = str(self.db.execute('SELECT count(*) FROM record').fetchone()[0])
        body = dict(source_table='notes', patient_id=person, identity_status='matched', synthetic=True,
                    text=text, note_status='signed', source_document_id='DocumentReference/'+ident)
        self.db.execute('INSERT INTO record VALUES(?,?,?,?,?,?)',
                        ('AGR-'+ident, 'notes', f'2030-02-{day:02}', json.dumps(body), person, f'2030-02-{day:02}'))
        self.db.commit()

    def test_recombine_and_recount(self):
        self.assertIsNone(care_path._bind(self.question, 'device check', True))
        teach()
        q = self.question
        with ask_context.request(None,q,source={'source_digest':'one'}):
            result = ef.recover(q, None, 0, self.path)
            self.assertEqual(request_guard.current().transfer[0].method, 'clause')
            proof = result['planner_receipt']['care_path_result']
            self.assertIn('1 of 2', proof['sentence'])
            self.assertEqual(4, len(proof['ids']))
            self.assertTrue(care_path.verify(proof, result, self.file, q))
            self.assertFalse(care_path.verify(proof, result, self.file, q+' last week'))
            result['record_citations']['sources'][0]['excerpt'] = 'Different'
            self.assertFalse(care_path.verify(proof, result, self.file, q))
        self.add('two', 2, 'The device check was scheduled.')
        with ask_context.request(None,q,source={'source_digest':'two'}) as ctx:
            result = ef.recover(q, None, 0, self.path)
            self.assertIn('2 of 3', result['answer']['headline'])
            self.add('one', 4, 'Correction. The device check was not completed.')
            final = answer_release.finalize(q, result, ctx, record_database=self.file)
            self.assertNotEqual('answered', final['answer']['status'])
            self.assertFalse(request_guard.current().released)

    def test_individual_rebind_and_clinical_ambiguity(self):
        teach()
        q = 'Was my device check booked, and did it go ahead?'
        with ask_context.request(None,q,source={'source_digest':'sample'}):
            result = ef.recover(q,None,0,self.path,patient='three')
            self.assertEqual(request_guard.current().transfer[0].method, 'program')
            self.assertIn('No subsequent completion', result['answer']['headline'])
            self.assertEqual(2,len(result['record_citations']['sources']))
            proof = result['planner_receipt']['care_path_result']
            self.assertTrue(care_path.verify(proof, result, self.file, q))
            self.add('three', 3, 'The patient completed the device check.')
            self.assertFalse(care_path.verify(proof, result, self.file, q))
        for extra in (' last week',' except new members',' even if it was missed',' and send a reminder'):
            self.assertIsNone(care_path._bind(q[:-1]+extra+'?', 'device check', False))

    def test_conflicting_lesson_and_privacy(self):
        teach()
        private = transfer._path().read_bytes()
        for term in (b'language assessment', b'synthetic-records-review', b'booked',
                     b'device check', b'DocumentReference'):
            self.assertNotIn(term, private)
        transfer.remember(transfer.Binding('care_path','booked and go ahead',
                                          ('ordered','completed'),'reviewed'), 'other')
        self.assertIsNone(care_path._bind(self.question, 'device check', True))
        for examples in [[], [dict(approved=True,origin='same',histories=[['ordered']])]*2]:
            with self.assertRaises(ValueError):
                care_path.teach(self.question, 'device check', examples, population=True)

    def test_reuse_does_not_teach_itself(self):
        teach()
        q = self.question
        with ask_context.request(None,q,source={'source_digest':'sample'}) as ctx:
            result = ef.recover(q,None,0,self.path)
            final = answer_release.finalize(q, result, ctx, record_database=self.file)
            self.assertEqual('answered', final['answer']['status'])
            self.assertTrue(final['evidence_contract']['calculation_check']['source_proof'])
        with sqlite3.connect(transfer._path()) as db:
            self.assertEqual(28, db.execute('SELECT count(*) FROM outcome').fetchone()[0])
            self.assertEqual(2, db.execute('SELECT sum(successes) FROM reuse').fetchone()[0])

    def test_plain_native_successes_become_bottle_only_after_two_sources(self):
        q = 'Among members scheduled for a device check, how many had it cancelled?'
        for digest in ['alpha','alpha','beta']:
            with ask_context.request(None, q, source={'source_digest':digest}) as ctx:
                result = ef.recover(q,None,0,self.path)
                self.assertEqual('native',request_guard.current().transfer[0].method)
                final = answer_release.finalize(q,result,ctx,record_database=self.file)
                self.assertEqual('answered', final['answer']['status'])
        self.assertEqual('program',care_path._bind(q,'device check',True).method)

    def test_negative_and_conditional_evidence_does_not_resolve(self):
        teach()
        q = 'Was my device check booked, and did it go ahead?'
        for text in ('The device check was not completed.', 'If the device check was completed.',
                     'There was a correction. The device check was completed.',
                     'The device check was completed. It was not completed.'):
            self.db.execute("UPDATE record SET payload=json_set(payload,'$.text',?) WHERE record_id='AGR-1'", (text,))
            self.db.commit()
            with ask_context.request(None,q,source={'source_digest':'case'}):
                people, _, facts, _ = ef._acquire(q,'one')
                self.assertIsNone(care_path.choose(q, facts, people), text)

    def test_preexisting_completion_does_not_prove_follow_through(self):
        teach()
        self.db.execute("UPDATE record SET event_date='2030-01-31', payload=json_set(payload,'$.text','The patient completed the device check.') WHERE record_id='AGR-5'")
        self.db.commit()
        with ask_context.request(None,self.question,source={'source_digest':'case'}):
            people, _, facts, _ = ef._acquire(self.question,None)
            self.assertIsNone(care_path.choose(self.question, facts, people))

    def test_local_pronoun_needs_subject_and_both_bound_events(self):
        teach()
        q = 'Did my device check ever happen after they ordered it?'
        self.assertTrue(care_path.first_person(q))
        for request in ['Did they order it?', 'Did my previous group go ahead after they ordered it?',
                        'Did my device check happen after they ordered it last week?']:
            self.assertFalse(care_path.first_person(request))
        with ask_context.request(None,q,source={'source_digest':'sample'}):
            self.assertIsNone(ef.recover(q,None,0,self.path,pathway_only=True))
            r = ef.recover(q,None,0,self.path,patient='two',pathway_only=True)
            self.assertIn('then completed', r['answer']['headline'])
            self.assertTrue(care_path.verify(r['planner_receipt']['care_path_result'],r,self.file,q))

    def test_attendance_cannot_certify_an_intervention(self):
        teach()
        q = 'Was my device check booked, and did it go ahead?'
        self.add('one', 5, 'Attended the device check.')
        with ask_context.request(None,q,source={'source_digest':'sample'}):
            self.assertIsNone(ef.recover(q,None,0,self.path,patient='one',pathway_only=True))
