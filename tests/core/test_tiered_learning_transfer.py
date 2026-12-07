from contextlib import closing
import fcntl
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from clinical_core.agere.tiered import bottles, learn, upkeep


class TieredLearningTransfer(TestCase):
    def test_worker_lock_survives_pid_file_and_releases_after_owner_leaves(self):
        with TemporaryDirectory() as root:
            out=Path(root)
            lock=out/'auto-learn.lock'
            with patch.object(learn,'OUT',out),patch.object(learn,'LOCK',lock), \
                    patch.object(learn,'promote',return_value={'decision':'nothing_to_promote','candidates':[]}), \
                    patch.object(learn.bottle_store,'Bottles',return_value=bottles.Bottles(out/'bottles.sqlite3')):
                with lock.open('a') as handle:
                    fcntl.flock(handle,fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.assertEqual(learn.auto(),{'decision':'already_running'})
                    self.assertFalse(learn.spawn_auto())
                self.assertEqual(learn.auto()['gate']['decision'],'nothing_to_promote')
                self.assertTrue(lock.is_file())

    def test_candidate_trial_requires_exact_independent_review_revision(self):
        with TemporaryDirectory() as root, patch.object(learn.store,'schema_version',return_value='schema'), \
                patch.object(learn.store,'data_version',return_value='source'):
            library=bottles.Bottles(Path(root)/'bottles.sqlite3')
            question='How many records in 2028'
            with closing(library.db):
                bid,_=library.add(question,{'sql':'SELECT :year','params':{'year':{'type':'year','value':'2028'}}},
                                  {'ok':True},{'question':question,'model':'author'})
                key=library.details(bid)['review_key']
                match=lambda keys: library.match('How many records in 2029',statuses=('promoted','provisional'),
                                                 candidate_review_keys=keys)
                self.assertIsNone(match({bid:key}))
                self.assertTrue(library.record_review(bid,key,{'model':'reviewer','verdict':'confirmed'},
                                                      {'sql':'SELECT :year','params':{'year':'2028'}}))
                self.assertIsNone(match({bid:'older-review-key'}))
                self.assertEqual(match({bid:key})[1],{'year':'2029'})
                self.assertIsNone(library.match('How many records in 2029'))

    def test_failing_recipe_does_not_block_a_correct_independent_transfer(self):
        with TemporaryDirectory() as root, patch.object(learn.store,'schema_version',return_value='schema'), \
                patch.object(learn.store,'data_version',return_value='source'):
            root=Path(root)
            library=bottles.Bottles(root/'bottles.sqlite3')
            suite=root/'suite.json'
            settings=dict(semantic_layer='source',questions=[])
            records=[]
            with closing(library.db):
                for recipe in ('ED visits','statin fills'):
                    question=f'Count {recipe} in 2028'
                    key,_=library.add(question,{'sql':'SELECT :year','params':{'year':{'type':'year','value':'2028'}}},
                                      {'ok':True},{'question':question,'model':'author'})
                    library.record_review(key,library.details(key)['review_key'],{'model':'independent','verdict':'confirmed'},
                                          {'sql':'SELECT :year','params':{'year':'2028'}})
                    settings['questions'].append({'id':recipe,'question':question.replace('2028','2029')})
                    records.append({'id':recipe,'correct':True,'frontier_calls':0,'usd':0.0,'bottle_id':key})
                suite.write_text(json.dumps(settings))
                trial=[records[0],{**records[1],'correct':False}]
                with patch.object(learn.evaluate,'EVAL',suite),patch.object(learn,'OUT',root), \
                        patch.object(learn,'_s1_ledger',return_value=None), \
                        patch.object(learn.evaluate,'run',side_effect=[('baseline',records),('trial',trial)]), \
                        patch.object(upkeep,'gate',return_value={'verdict':'agree'}):
                    result=learn._promote(library)
                by_id={row['bottle']:row['status'] for row in result['candidates']}
                self.assertEqual(by_id,{records[0]['bottle_id']:'promoted',records[1]['bottle_id']:'rejected'})
                self.assertEqual(result['decision'],'promoted')

    def test_no_provider_eval_on_a_different_snapshot_or_only_the_teaching_question(self):
        for candidate_version, teach in (('unrelated source','Question about 2028'),('reviewed source','Question about 2029')):
            with self.subTest(version=candidate_version), TemporaryDirectory() as root:
                suite=Path(root)/'suite.json'
                suite.write_text(json.dumps({'semantic_layer':'reviewed source','questions':[
                    {'id':'W1','shape':'paraphrase','question':'Question about 2029','reference_rows':[[11]]}]}))
                with patch.object(learn.store,'schema_version',return_value='schema'), \
                        patch.object(learn.store,'data_version',return_value=candidate_version), \
                        patch.object(learn.evaluate,'EVAL',suite),patch.object(learn.evaluate,'run') as run:
                    library=bottles.Bottles(Path(root)/'bottles.sqlite3')
                    with closing(library.db):
                        key,problem=library.add(teach,{'sql':'SELECT :year','params':{'year':{'type':'year','value':teach[-4:]}}},
                            {'ok':True},provenance={'question':teach,'model':'author'})
                        self.assertIsNone(problem)
                        branch=library.details(key)
                        self.assertTrue(library.record_review(key,branch['review_key'],{'model':'reviewer','verdict':'confirmed'},
                                                            {'sql':'SELECT :other','params':{'other':teach[-4:]}}))
                        result=learn._promote(library)
                        self.assertEqual(result['decision'],'held')
                        self.assertEqual(library.details(key)['status'],'provisional')
                run.assert_not_called()

    def test_checks_the_exact_second_query_from_the_pre_promotion_review(self):
        with TemporaryDirectory() as root, patch.object(learn.store,'schema_version',return_value='schema'), \
                patch.object(learn.store,'data_version',return_value='source'):
            library=bottles.Bottles(Path(root)/'bottles.sqlite3')
            question='Question about 2028'
            with closing(library.db):
                recipe={'sql':'SELECT :year','params':{'year':{'type':'year','value':'2028'}}}
                key,_=library.add(question,recipe,{'ok':True},provenance={'question':question,'model':'author'})
                library.record_review(key,library.details(key)['review_key'],{'model':'reviewer','verdict':'confirmed'},
                                      {'sql':'SELECT :other','params':{'other':'2028'}})
                with patch.object(upkeep,'bounded',return_value={'verdict':'agree'}) as execute:
                    self.assertEqual(upkeep.gate(library,library.details(key)),{'verdict':'agree'})
                    execute.assert_called_once_with('SELECT :year',{'year':{'type':'year'}},{'year':'2028'},
                                                    'SELECT :other',{'second_params':{'other':'2028'}})

    def test_bound_year_does_not_mask_a_mismatched_value_or_hide_a_grouping_column(self):
        first=(['count'],[(42,)])
        second=(['count','year'],[(42,'2028')])
        compare=learn.evaluate.paired_query_evidence
        numeric_sql='SELECT COUNT(*) AS count FROM visit'
        with_echo='SELECT COUNT(*) AS count, :year AS year FROM visit'
        params={'year':'2028'}
        self.assertEqual(compare(first,numeric_sql,params,second,with_echo,params), ([(42,)],[(42,)]))
        self.assertEqual(compare(first,numeric_sql,params,(['count','year'],[(41,'2028')]),with_echo,params),
                         ([(42,)],[(41,)]))
        with_actual='SELECT COUNT(*) AS count, service_year AS year FROM visit GROUP BY service_year'
        self.assertEqual(compare(first,numeric_sql,params,second,with_actual,params), ([(42,)],[(42,'2028')]))

    def test_native_learning_binds_new_dates_and_payer_without_reusing_teaching_scope(self):
        from clinical_core.agere.tiered import structured_workflows

        teaching = 'For payer WH-PAYER-0, how many claims for services from 2028-02-08 through 2028-04-12 ever had a denial, and how many of those were later paid?'
        same_scope = teaching.replace('ever had a denial', 'were ever denied')
        transfer = ('How many WH-PAYER-2 claims for service dates from 2029-06-07 through 2029-08-17 '
                    'were ever denied, and how many were subsequently paid?')
        plan = structured_workflows.compile_question(teaching)
        candidate = structured_workflows.compile_question(transfer)
        with TemporaryDirectory() as root, patch.object(learn.store, 'schema_version', return_value='schema'), \
                patch.object(learn.store, 'data_version', return_value='source'):
            root = Path(root)
            source = (root/'warehouse.sqlite3').resolve()
            book = bottles.Bottles(root/'bottles.sqlite3')
            with patch.object(learn.store, 'path', return_value=source), closing(book.db):
                params = {key:{'type':'text','value':value} for key,value in plan.params.items()}
                bid, reason = book.add(teaching, {'sql':plan.sql,'grain':list(plan.grain),'params':params}, {'ok':True},
                    {'question':teaching,'model':'native_structured_workflow','native_workflow_source':str(source),
                     'structured_workflow':plan.name,'teaching_params':plan.params})
                self.assertIsNone(reason)
                self.assertIsNone(book.match(transfer))
                key = book.details(bid)['review_key']
                self.assertTrue(book.record_review(bid,key,{'model':'independent','verdict':'confirmed'},
                                                   {'sql':plan.sql,'params':plan.params}))
                hit = book.match(transfer,statuses=('provisional',),candidate_review_keys={bid:key})
                self.assertEqual(hit[1], candidate.params)
                self.assertNotEqual(hit[1], plan.params)
                self.assertIsNone(book.match(transfer + ' Give me a breakdown by patient.', statuses=('provisional',)))
                suite = root/'suite.json'
                suite.write_text(json.dumps({'semantic_layer':'source','questions':[
                    {'id':'same-data','question':same_scope},{'id':'changed','question':transfer}]}))
                with patch.object(learn.evaluate,'EVAL',suite):
                    _, _, mapped, _ = learn._gate_inputs(book)
                self.assertEqual([row['id'] for row in mapped[bid]], ['changed'])
                with patch.object(learn.store,'path',return_value=root/'other-warehouse.sqlite3'):
                    self.assertIsNone(book.match(transfer,statuses=('provisional',)))
