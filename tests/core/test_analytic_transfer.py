"""Cross-workflow safety and attribution checks for the shared Ask paths."""
from pathlib import Path
from types import SimpleNamespace
import json
import os
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

from clinical_core.agere.clinical import (answer_release, ask_context, evaluation,
                                         question_tasks, request_guard, transfer)
from clinical_core.agere.tiered import derived, evidence_first as ef, store, timeline


class TransferTests(TestCase):
    def setUp(self):
        d=TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path=Path(d.name)
        self.enterContext(mock.patch.dict(os.environ,AGERE_TRAINING_DIR=d.name,
            AGERE_RECURSIVE_IMPROVEMENT='on',AGERE_BOTTLED='on',AGERE_COMPONENT_LEARNING='on',
            AGERE_CLAUDE='off',AGERE_LOCAL_SQL='on'))
        self.examples=[dict(approved=True,origin='alpha',inputs=[9,4,2,1,6],outputs=[8]),
                       dict(approved=True,origin='beta',inputs=[11,5,22],outputs=[17])]

    def test_induce_without_transferring_values_or_subjects(self):
        learned=transfer.teach('Give me the spread for stamina','stamina','series',self.examples)
        self.assertEqual(('range',),learned)
        target=transfer.template('Give me the spread for flow','flow')
        self.assertEqual('program',transfer.bind('series',target).method)
        with mock.patch.dict(os.environ,AGERE_BOTTLED='off'):
            self.assertEqual('clause',transfer.bind('series','show the spread for @').method)
            with mock.patch.dict(os.environ,AGERE_RECURSIVE_IMPROVEMENT='off'):
                self.assertIsNone(transfer.bind('series',target))
        self.assertIsNone(transfer.bind('status',target))
        self.assertIsNone(transfer.bind('series','show the spread for @ excluding mornings'))
        db=transfer._path().read_bytes()
        for private in (b'stamina',b'alpha',b'beta',b'spread for'):
            self.assertNotIn(private,db)

    def test_ambiguous_lessons_and_duplicate_origins_are_rejected(self):
        for examples in ([self.examples[0]]*2,[dict(r,inputs=[1,1],outputs=[1]) for r in self.examples],
                         [dict(r,approved=False) for r in self.examples]):
            with self.assertRaises(ValueError):
                transfer.teach('Spread for a test','a test','series',examples)

    def test_conflicting_review_disables_exact_and_learned_routes(self):
        transfer.teach('Spread for flow','flow','series',self.examples)
        x=transfer.Binding('series','spread for @',('sum',),'reviewed')
        transfer.remember(x,'another source')
        self.assertIsNone(transfer.bind('series','spread for @'))

    def test_two_independent_confirmations_and_holdout_freeze(self):
        x=transfer.Binding('series','span for @',('range',),'native')
        transfer.remember(x,'source-1')
        transfer.remember(x,'source-1')
        self.assertIsNone(transfer.bind(x.shape,x.text))
        with evaluation.scope():
            transfer.remember(x,'source-2')
        self.assertIsNone(transfer.bind(x.shape,x.text))
        transfer.remember(x,'source-2')
        self.assertEqual('program',transfer.bind(x.shape,x.text).method)
        transfer.remember(x,'source-1',ok=False)
        self.assertIsNone(transfer.bind(x.shape,x.text))

    def test_no_learning_from_false_complete_or_unverified_answer(self):
        x=transfer.Binding('series','spread for @',('range',),'native')
        for source in ('a','b'):
            with request_guard.request('Spread for flow') as g:
                g.transfer=x,source
                g.finish(dict(answer=dict(status='answered'),evidence_contract={'completion_status':'partial'}))
        self.assertIsNone(transfer.bind(x.shape,x.text))

    def test_count_exclusions_are_not_ratios_and_real_denominators_still_apply(self):
        for q in ('How many started and how many stopped? Null flags are out of both counts.',
                  'How many were kept? Leave duplicates out of the tally.',
                  'How many people missed visits? Voided slots are out of scope.'):
            tasks=question_tasks.plan(q,request_guard.parts(q))
            self.assertNotIn('ratio',{x for t in tasks['tasks'] for x in t['requires']})
        for q in ('Out of all assigned people how many finished?',
                  'Out of the total requests how many were verified?',
                  'How many attended out of the scheduled visits? Leave duplicates out of both counts.',
                  'What fraction of patients finished, leaving withdrawals out of the tally?'):
            with ask_context.request(None,q,source={'chart_sha256':'abc'}) as ctx:
                response=answer_release.finalize(q,dict(answer=dict(status='answered',headline='Seven attended.')),ctx)
                self.assertIn('The requested fraction or denominator is missing.',
                              response['evidence_contract']['calculation_check']['issues'])

    def test_general_checks_on_unbound_chart_and_population(self):
        for q,text in [('How long did the pause last?','09:20 to 11:45'),
                       ('What was the total volume?','Volume 15 and volume 22'),
                       ('What fraction of members attended?','Attendance list attached.'),
                       ('How much did the score change from baseline?','Baseline 7 and end 9')]:
            with ask_context.request(None,q,source={'chart_sha256':'abc'}) as ctx:
                r=answer_release.finalize(q,dict(answer=dict(status='answered',headline=text)),ctx)
                self.assertEqual('partial',r['answer']['status'],q)
                self.assertFalse(request_guard.current().released)

    def test_selector_cannot_cross_subjects_or_omit_a_person(self):
        q='Out of enrolled patients how many returned?'
        groups={'1':[0,1],'2':[2,3]}
        cases={'1':dict(state='yes',rows=[1,2]),'2':dict(state='no',rows=[3])}
        def run(c):
            return timeline.resolve(q,[q],{'cases':c},groups,[])
        self.assertEqual('Matching people — 1 of 2',run(cases)[1][0][0])
        for bad in ({'1':cases['1']},{**cases,'2':dict(state='no',rows=[1])},
                    {**cases,'1':dict(state='unknown',rows=[1])},
                    {**cases,'1':dict(state='yes',rows=[True])}):
            self.assertEqual(({},[]),run(bad))

    def test_pure_count_has_one_subtask_per_subject_and_never_accepts_an_answer(self):
        rows=[]
        for i,person in enumerate(['x','x','y','z']):
            row=SimpleNamespace(day=f'2035-03-0{i+1}',body={'patient_id':person})
            rows.append(SimpleNamespace(row=row,reference=str(i),line='source '+str(i)))
        q='How many participants out of those eligible had a current approval?'
        for response,valid in [({'1':'Y','2':'X','3':'N'},True),({'1':'Y','2':'N'},False),
                               ({'1':'Y','2':'U','3':'N'},False),({'answer':1},False)]:
            with (mock.patch.object(request_guard,'select_packet',return_value=(response,'selected')) as model,
                  request_guard.request(q)):
                selected,groups=timeline.select(q,[q],rows,[],True)
                keys,_,packet=model.call_args.args
                self.assertEqual({'1','2','3'},keys)
                self.assertEqual({'question','subjects'},set(json.loads(packet)))
                self.assertEqual(bool(groups),valid)
                if valid:
                    self.assertEqual([('Matching people — 1 of 2',[0,1,3])],groups)

    def test_membership_expansion_is_total_and_locally_bound(self):
        rows={'1':[0,3],'2':[1],'3':[2]}
        answer=timeline.expand({'classes':{'2':'N','3':'X','1':'Y'}},rows)
        self.assertEqual(answer['cases']['1'],dict(state='yes',rows=[1,4]))
        self.assertEqual({},timeline.expand({'classes':{'2':'N','1':'Y'}},rows))
        self.assertEqual({},timeline.expand({'classes':{'2':'N','3':False,'1':'Y'}},rows))
        self.assertEqual({},timeline.expand({'classes':{'2':'N','3':'Y','1':'Y'},'cases':{}},rows))

    def test_snapshot_copy_and_mtime_do_not_distill_the_same_answer_twice(self):
        lesson=transfer.Binding('series','spread for @',('range',),'native')
        for source in (dict(source_digest='same',mtime_ns=1),dict(source_digest='same',mtime_ns=2),
                       dict(size=999)):
            transfer.remember(lesson,source)
        self.assertIsNone(transfer.bind('series',lesson.text))
        transfer.remember(lesson,dict(source_digest='new'))
        self.assertEqual('program',transfer.bind('series',lesson.text).method)

    def test_reconcile_ignores_unrelated_timeline_and_holds_ties(self):
        def note(patient,day,text):
            return SimpleNamespace(kind='note',row=SimpleNamespace(
                body={'patient_id':patient}, day=day),value=text)
        part='Is the home oxygen order still current'
        for later in ('2035-02-01','2035-01-01'):
            facts=[note('a','2035-01-01','Home oxygen order signed.'),
                   note('b','2035-01-16','Home oxygen order discontinued.'),
                   note('a','2035-01-17','Transportation voucher revoked.'),
                   note('a',later,'Home oxygen order discontinued.')]
            picks={'1':[0]}
            timeline.reconcile([part],facts,picks,[])
            self.assertEqual({'1':[0,3]} if later=='2035-02-01' else {},picks)

    def test_preserve_original_part_keys_on_selective_fallback(self):
        rows=[SimpleNamespace(kind='note',line=v,value=v,candidate=lambda: {}) for v in ('A','B')]
        with (mock.patch.object(ef.local_evidence,'enabled',return_value=True),
              mock.patch.object(ef.local_evidence,'choose',return_value={'1':[0]}),
              mock.patch.object(ef.local_evidence,'relevance',return_value=6),
              mock.patch.object(ef.clause_support,'extend',return_value=[]),
              mock.patch.object(request_guard,'select_packet',return_value=({'2':[2]},'selected')) as selector,
              request_guard.request('What happened and when?')):
            selected,groups=ef._select('What happened and when?',['what happened','when'],rows,False,True,[])
            self.assertEqual({'1':[0],'2':[1]},selected)
            self.assertEqual({'2':'when'},json.loads(selector.call_args.args[-1])['parts'])

    def test_documented_action_does_not_authorize_an_action(self):
        for past in ('Did the nurse send the form?', 'Was it signed, and did staff send a copy?',
                     'Did the specialist write a letter?', 'Did anyone schedule a visit?'):
            self.assertFalse(ef._decline(past),past)
        for mutation in ('Please send the form.', 'Did staff send it? Send it again.',
                         'Did the team draft one and send it?', 'Can the nurse send the form?',
                         'Did anyone export the form? Delete the record.',
                         'Please update the patient list and send the changes.'):
            self.assertTrue(ef._decline(mutation),mutation)

    def test_as_of_and_subject_collision_stay_out(self):
        for q in ('Which patients in the prior cohort signed and who did they name?',
                  'Which saved group did they pick?', 'Which cases from last time did they mean?'):
            self.assertIsNone(ef._antecedent(q))
        self.assertIsNone(derived.choose('Sum of measure before 2026-01-01',[],False))

    def test_status_is_per_subject_and_record_order_independent(self):
        def row(pid,day,value):
            record=SimpleNamespace(day=day,body={'patient_id':pid})
            return ef.Fact(record,'note','text',f'Permit status: {value}.',pid+day,'Progress','')
        facts=[row('a','2029-01-02','active'),row('b','2029-01-01','active'),
               row('b','2029-01-02','revoked'),row('a','2029-01-01','pending')]
        for batch in (facts,facts[::-1]):
            current=derived.choose('How many people are currently active permit?',batch,True)
            self.assertIn('1 of 2',current[2])
            self.assertIn('2 of 2',derived.choose('How many people were ever active permit?',batch,True)[2])
        self.assertIsNone(derived.choose('How many people are currently active permit?',facts+[facts[0]],True))
        self.assertIsNone(timeline.build(facts+[facts[0]]))

    def test_mutated_derivation_cannot_release_or_teach(self):
        dbfile=self.path/'semantic.sqlite3'
        db=sqlite3.connect(dbfile)
        self.addCleanup(db.close)
        db.executescript("""CREATE TABLE record(record_id,stream,event_date,payload,patient_id);
            CREATE TABLE patient(patient_id);INSERT INTO patient VALUES('one');
            CREATE TABLE meta(key,value);INSERT INTO meta VALUES ('as_of','2033-05-20');""")
        for i,v in enumerate([2,7,6]):
            body=dict(source_table='labs',patient_id='one',identity_status='matched',synthetic=True,
                      name='Strength',value=v,unit='kg',result_status='final',source_observation_id=f'Observation/{i}')
            db.execute('INSERT INTO record VALUES(?,?,?,?,?)',(f'AGR-test{i}','labs',f'2030-02-0{i+1}',json.dumps(body),'one'))
        db.commit()
        q='What were the minimum and maximum for strength?'
        token=store.DB_OVERRIDE.set(dbfile)
        self.addCleanup(store.DB_OVERRIDE.reset,token)
        with mock.patch.object(store,'connect',side_effect=lambda:sqlite3.connect(dbfile)):
            with ask_context.request(None,q,source={'source_digest':'first'}) as ctx:
                result=ef.recover(q,None,0,self.path)
                proof=result['planner_receipt']['derived_result']
                self.assertTrue(derived.verify(proof,result,dbfile,q))
                db.execute("UPDATE record SET payload=json_set(payload,'$.value',24) WHERE record_id='AGR-test1'")
                db.commit()
                final=answer_release.finalize(q,result,ctx,record_database=dbfile)
                self.assertEqual('partial',final['answer']['status'])
                self.assertFalse(request_guard.current().released)
