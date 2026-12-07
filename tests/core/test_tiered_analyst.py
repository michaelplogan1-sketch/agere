"""The routing redesign (2026-11-17), no model calls: the analyst rung never plans blind, runs its plan through code and
System One, checks it against an independent method and System One, escalates a disagreement to the model with both
results, and saves an agreed plan; documents are classified by content when a plan names their kind; cheap answers need
positive evidence; the shadow comparison switches off a route measured below the LLM alone; the last rung is the
LLM-alone configuration."""
import json,os,sqlite3,tempfile,unittest
from pathlib import Path
from unittest import mock
from clinical_core.agere.tiered import analyst as AN,bottles as BS,models as M,read as RD,router,shadow as SH,store,takeover as TK

SEL="SELECT record_id, patient_id FROM document WHERE source = 'scanned_document' AND substr(event_date, 1, 7) = :month ORDER BY record_id"
PLAN={'sql':SEL,'params':{'month':{'type':'month','value':'2029-06'}},
      'read':{'statement':'The report describes a possible lung infiltrate.','mode':'count'},
      'question_template':'How many scanned radiology reports dated in {month} describe a possible lung infiltrate?'}
Q='How many scanned radiology reports dated in 2029-06 describe a possible lung infiltrate?'


def said(*replies):
    """The analyst model's replies in order; any other model call fails the test."""
    queue=[json.dumps(r) for r in replies]
    def claude(model,system,user,timeout=180):
        assert model==AN.MODEL and 'HOW YOU WORK' in system,(model,system[:80])
        return queue.pop(0),{'model':model,'usd':0.05,'tokens':1000}
    return mock.patch.object(M,'_claude',side_effect=claude),queue


def s1(statement,doc,ledger,as_of):
    text=doc['text']
    if statement.startswith('This document is'):label='yes' if 'IMPRESSION' in text else 'no'
    else:label='yes' if 'infiltrate' in text.lower() or 'infltrate' in text else 'no'
    return {'label':label,'by':'system1','model':'stub','usd':0.0001,'tokens':0,'confidence':0.95}


def batch(question,statement,kind,docs,model,tag):
    """The batched readers, judging by the words as the stub System One does; the kind by the report header."""
    yes=lambda t:('infiltrate' in t.lower() or 'infltrate' in t) and (not kind or 'IMPRESSION' in t)
    return {d['record_id']:'yes' if yes(d['text']) else 'no' for d in docs},[{'tier':'read','reader':tag,'model':model,'usd':0.01,'tokens':10}]


class Analyst(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir=tempfile.TemporaryDirectory();path=Path(cls.dir.name)/'semantic.sqlite3'
        db=sqlite3.connect(path)
        db.executescript('''CREATE TABLE meta(key,value);INSERT INTO meta VALUES('version','t/1'),('source_digest','abc'),('as_of','2030-05-27');
            CREATE TABLE utilization_event(patient_id,kind,event_date);
            INSERT INTO utilization_event VALUES('p1','ed_visit','2029-01-03'),('p1','ed_visit','2029-02-03'),('p2','inpatient','2029-02-03');
            CREATE TABLE concept_patient(concept,kind,patient_id);INSERT INTO concept_patient VALUES('heart_failure','condition','p1');
            CREATE TABLE clinical_note(record_id,patient_id,note_type,event_date,organization_id,text_chars);
            CREATE TABLE hie_document(record_id,patient_id,document_type,event_date,author_organization_id,text_chars);
            CREATE TABLE record(record_id,payload);
            CREATE TABLE scanned_document(record_id,patient_id,document_type,event_date,text_chars,readable);
            CREATE TABLE scanned_document_text(record_id,text);
            INSERT INTO scanned_document VALUES('d1','P-1','Radiology Report','2029-06-02',40,1),('d2','P-2','Radiology Report','2029-06-09',40,1),
                ('d3','P-3','Radiology Report','2029-06-20',40,1),('d6','P-3','Radiology Report','2029-06-22',40,1),('d5','P-1','Radiology Report','2029-07-01',40,1);
            INSERT INTO scanned_document_text VALUES('d1','IMPRESSION: Possible early right lower lobe infiltrate.'),('d2','IMPRESSION: No acute findings.'),
                ('d3','IMPRESSION: Possible early rigbt l0wer lobe infltrate.'),('d6','FAX COVER SHEET. Mentions infiltrate in the referral reason.'),
                ('d5','IMPRESSION: Possible infiltrate.');''')
        db.commit();db.close()
        cls.env=mock.patch.dict(os.environ,{'AGERE_TIERED_DB':str(path),'AGERE_TIERED_SHADOW':str(Path(cls.dir.name)/'shadow.sqlite3')});cls.env.start();store.clear_caches()
        cls.no_model=mock.patch.object(M,'_claude',side_effect=RuntimeError('a test reached a model'));cls.no_model.start()

    @classmethod
    def tearDownClass(cls):
        cls.no_model.stop();cls.env.stop();cls.dir.cleanup();store.clear_caches()

    def setUp(self):
        self.prompt=mock.patch.object(M,'recipe_system',return_value=(AN.INTRO_OLD+'\nTables...','')) ;self.prompt.start()
        self.check=mock.patch.dict(os.environ,{'AGERE_TIERED_ANALYST_CROSSCHECK':'on'});self.check.start()   # these tests exercise the independent method
    def tearDown(self):self.prompt.stop();self.check.stop()

    def ladder(self,*replies,second=PLAN,confirm='yes',bottles=None,entry=None):
        claude,queue=said(*replies)
        second=(dict(second),{'tier':'llm','outcome':'proposed','usd':0.02,'tokens':500,'model':M.LLM}) if second else (None,{'outcome':'cannot_answer','reason':'no','usd':0.02,'tokens':5})
        with claude,mock.patch.object(RD,'_system_one',s1),mock.patch.object(RD,'batch_read',side_effect=batch),mock.patch.object(M,'llm_recipe',return_value=second) as writer,\
             mock.patch.object(AN,'confirms',return_value=(confirm,{'tier':'analyst','outcome':'system_one_answer_check','usd':0.0001,'tokens':0})):
            out=(entry or router.answer)(Q,tiers=('analyst',),bottles=bottles,bottle_new=bottles is not None)
        return out,queue,writer

    def test_the_document_view_shows_who_sent_a_document_and_how_it_arrived_where_the_source_has_it(self):
        db=store.connect()
        cols,rows=store.run("SELECT record_id, sender, received_via, title FROM document WHERE source = 'scanned_document' ORDER BY 1",db=db)
        self.assertEqual(cols,['record_id','sender','received_via','title']);self.assertEqual(rows[0][1:],[None,None,None])   # this test source has no sender columns
        sql=store._document_view(db);self.assertIn('organization_id AS sender',sql);self.assertIn('text_chars, NULL, NULL, NULL FROM scanned_document',sql)

    def test_the_analyst_sees_the_warehouse_source_tables_beneath_the_layer(self):
        db=store.connect();src=store.source_schema_text(db)
        self.assertIn('clinical_note(',store.schema_text(db));self.assertIn('scanned_document(',src)
        self.assertNotIn('scanned_document_text',src);self.assertNotIn('record(',src);self.assertNotIn('meta(',src)
        with mock.patch.object(M,'recipe_system',return_value=(AN.INTRO_OLD,'')):
            self.assertIn('SOURCE TABLES',AN.Session(Q,db).system);self.assertNotIn('SOURCE TABLES',AN.Session(Q,db,cohort=['p1']).system)

    def test_a_plan_is_never_run_blind_code_samples_its_selection_first(self):
        out,queue,_=self.ladder({'plan':PLAN},{'plan':PLAN})   # the model planned at once: code sampled, then it confirmed
        self.assertEqual((out['status'],out['final_tier'],queue),('answered','analyst',[]))
        self.assertEqual(out['analyst']['probes'],{'query':0,'sample':0,'auto':1})
        self.assertEqual(out['analyst']['turns'],2)
        names={c['name']:c['ok'] for c in out['validation']['checks']}
        self.assertTrue(names['plan_seen_before_it_ran'] and names['independent_method_agrees'] and names['system_one_confirms_it_answers_the_question'])
        self.assertEqual(out['rows'],[[4,3,1,0,2]])   # d1, d3 (garbled scan) and the fax cover d6 mention it; patients P-1 and P-3

    def test_probes_show_counts_and_samples_and_the_kind_screen_reads_faxes_by_content(self):
        kinded={**PLAN,'read':{**PLAN['read'],'kind':'a radiology report'}}
        out,queue,_=self.ladder({'probe':'query','sql':"SELECT source, document_type, COUNT(*) AS n FROM document GROUP BY 1, 2"},
                                {'probe':'sample','sql':SEL,'params':{'month':'2029-06'},'statement':PLAN['read']['statement'],'kind':'a radiology report','n':3},
                                {'plan':kinded},second=kinded)
        self.assertEqual((out['status'],queue,out['analyst']['probes']),('answered',[],{'query':1,'sample':1,'auto':0}))
        self.assertEqual(out['rows'],[[4,2,2,0,2]])   # the fax cover sheet is not a radiology report: classified by content, not counted
        self.assertEqual({d['record_id']:(d['label'],d['by']) for d in out['documents']},
                         {'d1':('yes','system1'),'d2':('no','system1'),'d3':('yes','system1'),'d6':('no','top')})
        self.assertLessEqual(out['analyst']['documents_seen'],AN.SAMPLE_MAX)

    def test_a_disagreement_goes_back_to_the_model_with_both_results_and_an_agreed_plan_is_saved(self):
        narrow={**PLAN,'sql':SEL.replace("ORDER BY"," AND record_id <> 'd3' ORDER BY")}
        out,queue,_=self.ladder({'plan':PLAN},{'plan':PLAN},{'keep':'the garbled scan d3 is a radiology report in June and must be read'},second=narrow)
        self.assertEqual((out['status'],queue),('answered',[]))
        self.assertEqual((out['agreement']['agree'],out['agreement']['kept_after_review']),(False,'the garbled scan d3 is a radiology report in June and must be read'))
        self.assertIn('Only in yours: d3',out['agreement']['detail'])
        with tempfile.TemporaryDirectory() as d:
            bottles=BS.Bottles(Path(d)/'b.sqlite3')
            out,_,_=self.ladder({'plan':PLAN},{'plan':PLAN},bottles=bottles)
            self.assertIsInstance(out['bottled'],int)
            question='How many scanned radiology reports dated in 2029-05 describe a possible lung infiltrate?'
            self.assertEqual(bottles.match(question,statuses=('provisional',))[0]['id'],out['bottled'])
            self.assertIsNone(bottles.match(question))
            with mock.patch.dict(os.environ,{'AGERE_TIERED_ANALYST_PROMOTE':'off'}):
                out,_,_=self.ladder({'plan':{**PLAN,'question_template':'Count scanned radiology reports dated in {month} with a possible lung infiltrate'}},
                                    {'plan':{**PLAN,'question_template':'Count scanned radiology reports dated in {month} with a possible lung infiltrate'}},bottles=bottles)
            out,_,_=self.ladder({'plan':PLAN},{'plan':PLAN},{'keep':'checked'},second=narrow,bottles=BS.Bottles(Path(d)/'c.sqlite3'))
            self.assertNotIn('bottled',out)   # a plan the independent method did not reproduce is never saved

    def test_a_live_answer_check_can_save_a_recipe_for_review_but_cannot_promote_it(self):
        with mock.patch.dict(os.environ,{'AGERE_TIERED_ANALYST_CROSSCHECK':'off'}),tempfile.TemporaryDirectory() as d:
            bottles=BS.Bottles(Path(d)/'b.sqlite3')
            out,_,_=self.ladder({'plan':PLAN},{'plan':PLAN},confirm='yes',bottles=bottles)
            self.assertEqual(out['status'],'answered')
            self.assertEqual(bottles.all()[0]['status'],'provisional')
            other=BS.Bottles(Path(d)/'c.sqlite3')
            out,_,_=self.ladder({'plan':PLAN},{'plan':PLAN},confirm=None,bottles=other)   # no positive evidence: saved, not replayed
            self.assertEqual(other.all()[0]['status'],'provisional')

    def test_an_unsettled_disagreement_never_stands_it_goes_to_the_person_or_the_last_rung(self):
        narrow={**PLAN,'sql':SEL.replace("ORDER BY"," AND record_id <> 'd3' ORDER BY")}
        two=[{'label':'documents','question':'How many reports ...?'},{'label':'patients','question':'How many patients ...?'}]
        out,queue,_=self.ladder({'plan':PLAN},{'plan':PLAN},{'readings':two},second=narrow,entry=router._ladder)
        self.assertEqual((out['status'],queue),('needs_readings',[]))
        with mock.patch.object(AN,'REPAIR_TURNS',1),mock.patch.object(AN,'MAX_TURNS',2):
            out,queue,_=self.ladder({'plan':PLAN},{'plan':PLAN},{'probe':'query','sql':'SELECT 1 AS x'},second=narrow,entry=router._ladder)
        self.assertEqual((out['status'],out['final_tier']),('unanswered',None));self.assertIn('Two independent methods',out['missing'])

    def test_a_one_number_question_gets_one_number_and_never_a_neighbouring_figure(self):
        q='How many ED visits were there in 2029?'
        self.assertIsNotNone(AN.shaped('How many discharge summaries say X?',{'sql':'SELECT 1 AS n','params':{}})[1])   # a document question is read, never a column
        two={'sql':"SELECT COUNT(*) AS ed_visits, COUNT(DISTINCT patient_id) AS patients FROM utilization_event WHERE kind = 'ed_visit' AND substr(event_date, 1, 4) = :year",
             'params':{'year':{'type':'year','value':'2029'}},'question_template':'How many ED visits were there in {year}?'}
        named={**two,'answer':{'shape':'number','column':'ed_visits'}}
        claude,queue=said({'plan':two},{'plan':two},{'plan':named})
        second=({**named,'sql':"SELECT COUNT(*) AS n FROM utilization_event WHERE kind = 'ed_visit' AND substr(event_date, 1, 4) = :year"},{'outcome':'proposed','usd':0.0,'tokens':0})
        with claude,mock.patch.object(M,'llm_recipe',return_value=second),mock.patch.object(AN,'confirms',return_value=('yes',{'usd':0.0})):
            out=router.answer(q,tiers=('analyst',))
        self.assertEqual((out['status'],out['columns'],out['rows'],queue),('answered',['ed_visits'],[[2]],[]))
        columns,rows=store.run(out['recipe']['sql'],{'year':'2029'})
        self.assertEqual((columns,rows),(['ed_visits'],[[2]]))
        self.assertTrue(AN.one_number('What share of our statin patients were adherent in 2028?'))
        self.assertFalse(AN.one_number('How many ED visits were there in 2029 by facility?'))
        self.assertIsNotNone(AN.shaped('How many notes say X?',{**PLAN,'read':{**PLAN['read'],'mode':'list'}})[1])

    def test_two_readings_that_agree_on_the_figure_asked_are_one_answer(self):
        a={'columns':['documents_read','documents_stating','documents_not_stating','documents_undecided','patients_stating'],'rows':[[15,7,8,0,7]]}
        b={**a,'rows':[[9,7,2,0,7]]}
        q='How many patients came in with chest discomfort?'
        from clinical_core.agere.tiered import readings
        self.assertTrue(readings.same(router._asked(a,q),router._asked(b,q),q))
        self.assertFalse(readings.same(a['rows'],b['rows'],q))

    def test_the_review_shows_the_documents_only_one_selection_has(self):
        narrow={**PLAN,'sql':SEL.replace("ORDER BY"," AND record_id <> 'd6' ORDER BY")}
        with mock.patch.object(M,'llm_recipe',return_value=(narrow,{'outcome':'proposed','usd':0.0,'tokens':0})):
            got=AN.cross_check(Q,PLAN,[],[],store.connect())
        self.assertFalse(got['agree']);self.assertIn('FAX COVER SHEET',got['detail'])

    def test_system_one_saying_the_result_does_not_answer_the_question_is_escalated_and_a_revised_plan_runs(self):
        june={**PLAN,'params':{'month':{'type':'month','value':'2029-07'}}}
        out,queue,writer=self.ladder({'plan':june},{'plan':june},{'plan':PLAN},{'plan':PLAN},confirm='no')
        self.assertEqual((out['status'],queue,out['recipe']['params']['month']['value']),('answered',[],'2029-06'))
        self.assertEqual(writer.call_count,2)

    def test_a_lone_system_one_objection_the_review_does_not_change_leaves_the_checked_result_standing(self):
        # scale_v4 Q04: System One called a correct share wrong; the review ran out of turns and the takeover answered again at $1.84
        with mock.patch.object(AN,'REPAIR_TURNS',1),mock.patch.object(AN,'MAX_TURNS',2):
            out,queue,_=self.ladder({'plan':PLAN},{'plan':PLAN},{'probe':'query','sql':'SELECT 1 AS x'},confirm='no',entry=router._ladder)
        self.assertEqual((out['status'],out['final_tier'],out['rows'][0][:2]),('answered','analyst',[4,3]))
        self.assertTrue(out['agreement']['kept_after_review'].startswith('System One objected'))
        # an independent method's disagreement is never settled this way: it still goes to the person or the last rung
        narrow={**PLAN,'sql':SEL.replace("ORDER BY"," AND record_id <> 'd3' ORDER BY")}
        with mock.patch.object(AN,'REPAIR_TURNS',1),mock.patch.object(AN,'MAX_TURNS',2):
            out,_,_=self.ladder({'plan':PLAN},{'plan':PLAN},{'probe':'query','sql':'SELECT 1 AS x'},second=narrow,confirm='no',entry=router._ladder)
        self.assertEqual(out['status'],'unanswered')

    def test_readings_cannot_answer_and_running_out_of_turns_never_answer(self):
        out,_,_=self.ladder({'readings':[{'label':'documents','question':'How many documents ...?'},{'label':'patients','question':'How many patients ...?'}]},entry=router._ladder)
        self.assertEqual((out['status'],len(out['readings'])),('needs_readings',2))
        out,_,_=self.ladder({'cannot_answer':'the reports are not in these tables'})
        self.assertEqual((out['status'],out['final_tier']),('unanswered',None))
        self.assertIn('cannot answer',out['escalations'][-1]['reason'])
        with mock.patch.object(AN,'MAX_TURNS',2):
            out,_,_=self.ladder({'probe':'query','sql':'SELECT 1 AS x'},{'probe':'query','sql':'SELECT 2 AS x'})
        self.assertEqual(out['status'],'unanswered')

    def test_a_plan_that_fails_is_repaired_with_the_error_in_front_of_the_model(self):
        bad={**PLAN,'sql':"SELECT record_id, patient_id FROM document WHERE source = 'scanned_document' ORDER BY record_id",'params':{}}   # the question's month is not in it
        out,queue,_=self.ladder({'plan':bad},{'plan':bad},{'plan':PLAN},{'plan':PLAN})
        self.assertEqual((out['status'],queue,out['recipe']['sql']),('answered',[],SEL))
        self.assertTrue(any('time_window_bound' in str(e['reason']) for e in out['escalations']))

    def test_population_scale_plans_are_screened_by_system_one_beyond_the_tier_limit(self):
        with mock.patch.object(RD,'MAX_DOCUMENTS',2),mock.patch.object(RD,'MAX_SCREENED',3):
            out,_,_=self.ladder({'plan':PLAN},{'plan':PLAN})
            self.assertEqual((out['status'],out['rows'][0][:2]),('answered',[4,3]))
            with mock.patch.object(RD,'_system_one',s1),mock.patch.object(RD,'batch_read',side_effect=batch):
                with self.assertRaises(store.RecipeError):RD.execute(Q,SEL,{'month':'2029-06'},PLAN['read'],store.connect())   # a blind plan keeps the old limit
                ok=RD.execute(Q,"SELECT record_id, patient_id FROM document ORDER BY 1",{},PLAN['read'],store.connect(),readers=('system1',),scale={'screened':10,'model_reads':5})
            self.assertEqual(ok[1],[[5,4,1,0,2]])


class Routes(unittest.TestCase):
    def setUp(self):
        self.dir=tempfile.TemporaryDirectory()
        self.env=mock.patch.dict(os.environ,{'AGERE_TIERED_SHADOW':self.dir.name+'/s.sqlite3','AGERE_TIERED_SHADOW_MIN':'3'});self.env.start()
    def tearDown(self):self.env.stop();self.dir.cleanup()

    def result(self,tier='analyst',docs=0,table=({'n':5},)):
        return {'answer':{'headline':'5.','table':list(table),'grounding':[]},'planner_receipt':{'recipe':{'sql':'SELECT 5 AS n'},'steps':[],'escalations':[]},
                'tiered_core':{'final_tier':tier,'seconds':1.0,'escalations':[],**({'documents':[{}]*docs} if docs else {})}}

    def test_the_last_rung_is_the_llm_alone_configuration(self):
        self.assertEqual((TK.MODEL,TK.MAX_STEPS,TK.MAX_DOCUMENTS),(M.LLM,12,40))
        self.assertGreaterEqual(TK.MAX_SECONDS,600)
        self.assertEqual(AN.MODEL,M.LLM)

    def test_kinds_and_a_route_below_the_llm_alone_is_switched_off_for_that_kind_only(self):
        self.assertEqual([SH.kind(self.result(docs=n)) for n in (0,12,400,4000)],
                         ['analyst:structured','analyst:documents:small:top','analyst:documents:medium:top','analyst:documents:population:top'])
        self.assertIsNone(SH.kind(self.result(tier='takeover')))
        alone=lambda n:mock.patch.object(TK,'answer',return_value={'text':f'There are {n}.','columns':['n'],'rows':[[n]],'queries':['q'],'documents':[],'usd':0.5})
        with alone(5):self.assertEqual(SH.compare('q',self.result())['verdict'],'both')
        review=lambda right:mock.patch.object(SH.models,'_claude',return_value=(json.dumps({'right':right,'why':'w'}),{'usd':0.1,'tokens':9}))
        for _ in range(3):
            with alone(7),review('second'):SH.compare('q',self.result())
        st=SH.standing('analyst:structured')
        self.assertEqual((st['compared'],st['route_right'],st['alone_right'],st['disabled']),(4,1,4,True))
        self.assertFalse(SH.disabled('analyst:documents:small:top'))
        SH.reset('analyst:structured');self.assertFalse(SH.disabled('analyst:structured'))
        with alone(7),review('unclear'):SH.compare('q',self.result())
        self.assertEqual(SH.standing('analyst:structured')['compared'],0)   # an unclear review counts for neither side
        self.assertIsNone(SH.sample('q',self.result()))   # rate 0: off
        with mock.patch.dict(os.environ,{'AGERE_TIERED_SHADOW_RATE':'0.05'}),mock.patch.object(SH,'compare') as c:
            self.assertIsNone(SH.sample('q',self.result(),chance=lambda:0.9))
            SH.sample('q',self.result(),chance=lambda:0.01).join(5);c.assert_called_once()

    def test_the_app_sends_a_switched_off_kind_to_the_last_rung(self):
        from clinical_core.agere.tiered import app as A
        taken={'answer':{'status':'answered','table':[]},'tiered_core':{'final_tier':'takeover'}}
        with mock.patch.object(A,'_climb',return_value=self.result()),mock.patch.object(SH,'disabled',return_value=True),\
             mock.patch.object(A,'_takeover',return_value=taken) as tk:
            out=A._single(mock.Mock(spec=[]),'q')
        self.assertEqual(out['tiered_core']['final_tier'],'takeover');self.assertIn('switched off',tk.call_args[0][2]['escalations'][-1]['reason'])
        with mock.patch.object(A,'_climb',return_value=self.result()),mock.patch.object(SH,'disabled',return_value=True):
            self.assertIsNone(A._single(mock.Mock(spec=[]),'q',takeover_ok=False))

    def test_a_cheap_answer_needs_positive_evidence_or_goes_to_the_analyst(self):
        from clinical_core.agere.tiered import app as A
        self.enterContext(mock.patch.object(A.store,'connect',return_value=mock.Mock()));self.enterContext(mock.patch.object(A.store,'as_of',return_value='2030-05-27'))
        cheap={'status':'answered','final_tier':'near','recipe':{'sql':'SELECT 1'},'columns':['n'],'rows':[[1]],'steps':[],'escalations':[],'seconds':0.1}
        better={**cheap,'final_tier':'analyst','rows':[[2]],'steps':[{'tier':'analyst','usd':0.2}]}
        with mock.patch.object(AN,'confirms',return_value=('no',{'outcome':'system_one_answer_check'})),mock.patch.object(router,'answer',return_value=better) as r:
            out=A._positive_evidence('q',cheap,None,None,None,False)
        self.assertEqual((out['final_tier'],out['rows']),('analyst',[[2]]));self.assertEqual(r.call_args[1]['tiers'],('analyst',))
        with mock.patch.object(AN,'confirms',return_value=('yes',{'outcome':'system_one_answer_check'})),mock.patch.object(router,'answer') as r:
            self.assertEqual(A._positive_evidence('q',cheap,None,None,None,False)['final_tier'],'near');r.assert_not_called()
        with mock.patch.object(AN,'confirms',return_value=(None,{'outcome':'system_one_answer_check'})),mock.patch.object(router,'answer',return_value=better):
            self.assertEqual(A._positive_evidence('q',cheap,None,None,None,False)['final_tier'],'analyst')   # unsure is not evidence
        with mock.patch.object(AN,'confirms') as c:   # verified routes are not second-guessed
            A._positive_evidence('q',{**cheap,'final_tier':'bottles'},None,None,None,False);c.assert_not_called()
        self.assertEqual(A._tiers()[-1],'analyst')
        with mock.patch.dict(os.environ,{'AGERE_TIERED_ANALYST':'off'}):self.assertEqual(A._tiers()[-1],'llm')


class Measured(unittest.TestCase):
    """Reading for analyst plans: the top-tier model with the question for small scopes; at scale a calibration sample it
    reads decides which cheaper reader may read the rest."""
    def docs(self,n):return [{'record_id':f'r{i:03d}','text':'yes' if i%3==0 else 'no','source':'clinical_note','event_date':'2029-01-01'} for i in range(n)]
    def go(self,n,cascade_right=True,small_right=True):
        calls=[]
        def br(question,statement,kind,docs,model,tag):
            calls.append((tag,len(docs)));wrong=(tag.startswith('small') and not small_right)
            return {d['record_id']:('no' if wrong else d['text']) for d in docs},[{'tier':'read','reader':tag,'model':model,'usd':0.01,'tokens':5}]
        def casc(statement,docs,readers,s1,clock,large,mr,one=None):
            calls.append(('cascade',len(docs)))
            return [{'record_id':d['record_id'],'label':d['text'] if cascade_right else 'yes','by':'system1','attempts':[{'by':'system1','label':'x','usd':0.0,'tokens':0}]} for d in docs]
        with mock.patch.object(RD,'batch_read',side_effect=br),mock.patch.object(RD,'_cascade',side_effect=casc):
            ev,steps=RD.measured('q?','It says yes.',None,self.docs(n),RD.READERS,None,'2030-01-01',400)
        return ev,steps,calls
    def test_small_scopes_use_the_configured_cascade_and_larger_ones_calibrate_readers(self):
        ev,steps,calls=self.go(30)
        self.assertEqual(calls,[('cascade',30)]);self.assertEqual(sum(e['label']=='yes' for e in ev),10)
        ev,steps,calls=self.go(300)
        self.assertEqual([c[0] for c in calls],['top_calibration','cascade','cascade']);self.assertEqual(steps[-1]['chosen'],'system_one_cascade')
        self.assertEqual((len(ev),sum(e['label']=='yes' for e in ev)),(300,100))
        ev,steps,calls=self.go(300,cascade_right=False)
        self.assertEqual([c[0] for c in calls],['top_calibration','cascade','small_calibration','small_batch']);self.assertEqual(steps[-1]['chosen'],'small_model_batch')
        ev,steps,calls=self.go(300,cascade_right=False,small_right=False)
        self.assertEqual(calls[-1],('mid_batch',280));self.assertEqual(sum(e['label']=='yes' for e in ev),100)
        self.assertEqual([t['reader'] for t in steps[-1]['trials']],['system_one_cascade','small_model_batch'])

    def test_a_certified_definition_settles_the_reading_and_the_blind_check_is_off_by_default(self):
        self.assertFalse(AN.cross_check_on())
        with mock.patch.object(AN,'definitions_settle',return_value=True),mock.patch('clinical_core.agere.tiered.readings.detect') as d:
            with mock.patch.object(router,'_ladder',return_value={'status':'answered'}):router.answer('What was our readmission rate in 2028?')
            d.assert_not_called()


class NeverWorse(unittest.TestCase):
    """2026-11-18: a stack that contains the LLM can only lose to the LLM where a cheaper part replaces its judgment
    unchecked, where its own LLM sees less, or where the reported table is not the answer written. One test per guard."""
    def docs(self,n,every=3):return [{'record_id':f'r{i:03d}','text':'yes' if i%every==0 else 'no','source':'clinical_note','event_date':'2029-01-01'} for i in range(n)]
    def reader(self,calls,mid_right=True):
        def br(question,statement,kind,docs,model,tag):
            calls.append((tag,len(docs)))
            truth=lambda d:d['text'] if tag!='mid_recheck' or mid_right else 'no'
            return {d['record_id']:truth(d) for d in docs},[{'tier':'read','reader':tag,'model':model,'usd':0.01,'tokens':5}]
        return br
    def test_every_cheaper_yes_is_reread_by_the_top_model_so_false_yeses_never_count(self):
        docs=self.docs(300)
        # a cheaper reader that also says yes to every seventh document: 100 true yeses, 28 false ones
        ev=[{'record_id':d['record_id'],'label':'yes' if d['text']=='yes' or i%7==0 else 'no','by':'system1','attempts':[]} for i,d in enumerate(docs)]
        calls=[]
        with mock.patch.object(RD,'batch_read',side_effect=self.reader(calls)):
            out,steps,check=RD.verify('q?','It says yes.',None,docs,ev)
        self.assertEqual(sum(e['label']=='yes' for e in out),100)
        self.assertEqual(calls,[('top_verify',40),('top_verify',88),('independent_miss_sample',40)])
        self.assertTrue(check['ok']);self.assertEqual(steps[-1]['yes_overturned'],28)
    def test_clean_cheaper_yeses_at_scale_are_checked_on_a_sample_only(self):
        docs=self.docs(300)
        ev=[{'record_id':d['record_id'],'label':d['text'],'by':'system1','attempts':[]} for d in docs]
        calls=[]
        with mock.patch.object(RD,'batch_read',side_effect=self.reader(calls)):
            out,steps,check=RD.verify('q?','It says yes.',None,docs,ev)
        self.assertEqual(calls,[('top_verify',40),('independent_miss_sample',40)])
        self.assertEqual(sum(e['label']=='yes' for e in out),100);self.assertTrue(check['ok'])
        self.assertEqual((steps[-1]['yes_rechecked'],steps[-1]['yes_accepted_on_sample']),(40,60))
    def test_misses_found_in_the_sample_send_the_noes_to_the_mid_tier_reader_and_its_yeses_are_verified(self):
        docs=self.docs(300)
        ev=[{'record_id':d['record_id'],'label':'yes' if d['text']=='yes' and i%2==0 else 'no','by':'slm','attempts':[]} for i,d in enumerate(docs)]
        calls=[]
        with mock.patch.object(RD,'batch_read',side_effect=self.reader(calls)):
            out,steps,check=RD.verify('q?','It says yes.',None,docs,ev)
        self.assertEqual(sum(e['label']=='yes' for e in out),100)
        self.assertEqual([c[0] for c in calls],['top_verify','top_miss_sample','mid_recheck','top_verify'])
        self.assertTrue(check['ok'])
    def test_misses_beyond_the_recheck_bound_are_estimated_and_the_answer_is_not_called_complete(self):
        docs=self.docs(300)
        ev=[{'record_id':d['record_id'],'label':'no','by':'system1','attempts':[]} for d in docs]
        with mock.patch.object(RD,'batch_read',side_effect=self.reader([])),mock.patch.object(RD,'RECHECK_MAX',10):
            out,steps,check=RD.verify('q?','It says yes.',None,docs,ev)
        self.assertFalse(check['ok']);self.assertGreater(steps[-1]['estimated_missed'],0)
    def test_top_model_labels_are_not_read_twice(self):
        docs=self.docs(30)
        ev=[{'record_id':d['record_id'],'label':d['text'],'by':'top','attempts':[]} for d in docs]
        calls=[]
        with mock.patch.object(RD,'batch_read',side_effect=self.reader(calls)):
            out,steps,check=RD.verify('q?','It says yes.',None,docs,ev)
        self.assertEqual(calls,[]);self.assertTrue(check['ok'])
    def test_calibration_rejects_a_reader_that_misses_the_rare_document_that_counts(self):
        docs=self.docs(300,every=1000)   # one document of 300 counts, and it is in the calibration sample
        calls=[]
        def br(question,statement,kind,docs,model,tag):
            calls.append(tag);return {d['record_id']:d['text'] for d in docs},[]
        def casc(statement,docs,readers,s1,clock,large,mr,one=None):   # says no to everything: 19 of 20 agree
            return [{'record_id':d['record_id'],'label':'no','by':'system1','attempts':[]} for d in docs]
        with mock.patch.object(RD,'batch_read',side_effect=br),mock.patch.object(RD,'_cascade',side_effect=casc):
            ev,steps=RD.measured('q?','It says yes.',None,docs,RD.READERS,None,'2030-01-01',400)
        self.assertEqual(steps[-1]['trials'][0]['agree'],0.0);self.assertNotEqual(steps[-1]['chosen'],'system_one_cascade')
    def test_every_llm_path_gets_the_same_data_view(self):
        with mock.patch.object(store,'schema_text',return_value='LAYER'),mock.patch.object(store,'source_schema_text',return_value='adt_visit(patient_class)'),\
             mock.patch.dict(os.environ,{'AGERE_TIERED_LAYER_AUDIT_USE':'off'}):   # the warehouse's real audit is not part of this test
            view=store.data_view_text()
            self.assertIn('adt_visit(patient_class)',view);self.assertIn('own facilities',view)
            self.assertEqual(store.data_view_text(cohort=['p1']),'LAYER')
        import inspect
        from clinical_core.agere.tiered import notes_proof as NP
        self.assertIn('data_view_text',inspect.getsource(TK.answer));self.assertIn('data_view_text',inspect.getsource(NP._emr_arm))
    def test_the_written_answer_must_match_its_table(self):
        ids=[f'SYN-{i:04d}-ABC' for i in range(22)]
        self.assertIn('names 3 of the 22',TK.mismatch('Three patients: SYN-0000-ABC, SYN-0001-ABC and SYN-0002-ABC.',['patient_id'],[[i] for i in ids]))
        self.assertIsNone(TK.mismatch('Three patients: SYN-0000-ABC, SYN-0001-ABC and SYN-0002-ABC.',['patient_id'],[[i] for i in ids[:3]]))
        self.assertIsNone(TK.mismatch('WH-HOSPITAL-3 had the most.',['organization_id','n'],[['WH-HOSPITAL-3',9],['WH-HOSPITAL-1',4]]))
        self.assertIsNone(TK.mismatch('The rate was 18.58%.',['rate'],[[0.1858]]))
        self.assertIn('none of the figures',TK.mismatch('The rate was 22%.',['rate'],[[0.1858]]))
    def test_a_question_about_what_notes_say_never_goes_to_a_structured_method(self):
        from clinical_core.agere.tiered import app as AP,methods as MT
        with mock.patch.object(MT,'claims',return_value=True) as claims,mock.patch.object(MT,'worth_asking',return_value=True) as ask,\
             mock.patch.object(AP.router,'answer',return_value={'status':'answered','steps':[],'escalations':[],'seconds':0.0}),\
             mock.patch.object(AP,'_positive_evidence',side_effect=lambda q,o,*a:o),mock.patch.object(AP,'_finish',create=True):
            try:AP._climb(None,'Of all office follow-up notes, how many say the patient needs help with transportation?',None,True,{})
            except Exception:pass
        claims.assert_not_called();ask.assert_not_called()
    def test_a_locked_bottle_file_never_discards_a_checked_answer(self):
        import inspect
        src=inspect.getsource(router._analyst)
        self.assertIn('except Exception as exc',src[src.index('bottles.add('):][:600].split('return finish')[0])
    def test_the_app_answers_by_replay_the_analyst_or_the_takeover_only(self):
        from clinical_core.agere.tiered import app as AP
        self.assertEqual(AP._tiers(),('bottles','recipes','analyst'))   # System One, the small model and near matches are tools, not answers

    def test_the_reader_is_part_of_the_kind_the_shadow_switches_off(self):
        r={'planner_receipt':{'steps':[{'tier':'read','reader':'calibration','chosen':'small_model_batch'}]},'tiered_core':{'final_tier':'analyst','documents':[{}]*2000}}
        self.assertEqual(SH.kind(r),'analyst:documents:population:small_model_batch')
        r={'planner_receipt':{'steps':[{'tier':'read','reader':'system1','outcome':'read'}]},'tiered_core':{'final_tier':'bottles','documents':[{}]*5}}
        self.assertEqual(SH.kind(r),'bottles:documents:small:system1')


class MixedScaleScoring(unittest.TestCase):
    def test_population_keys_sample_by_stratum_and_score_inside_the_interval_structured_numbers_by_tolerance(self):
        from clinical_core.agere.tiered import notes_proof as NP
        docs=[{'record_id':f'r{i}','patient_id':f'p{i%50}','source':'clinical_note' if i<900 else 'scanned_document','document_type':'t','text':'x'} for i in range(1000)]
        q={'id':'P1','group':'population','aggregate':'count_documents'}
        with mock.patch.object(NP,'documents',return_value=docs),mock.patch.object(NP,'KEY_SAMPLE',100):
            sample=NP.keyed_scope(q)
            self.assertEqual((len(sample),sum(d['source']=='scanned_document' for d in sample)),(100,10))   # proportional
            self.assertEqual([d['record_id'] for d in sample],[d['record_id'] for d in NP.keyed_scope(q)])   # seeded
            labels={d['record_id']:(d['patient_id'],'yes' if int(d['record_id'][1:])%4==0 else 'no') for d in sample}
            est,(lo,hi)=NP.estimate_population(q,labels,docs)
        self.assertTrue(lo<=est<=hi and lo<250<hi and hi-lo<260,(est,lo,hi))
        self.assertEqual([NP._kind(v,est,{'interval':[lo,hi]}) for v in (lo,hi,hi+1,None)],['right','right','wrong','declined'])
        num={'aggregate':'number'}
        self.assertEqual([NP._kind(v,0.1234,num) for v in (0.1234,0.12345,12.34,0.13)],['right','right','right','wrong'])
        self.assertEqual([NP._kind(v,412,num) for v in (412,412.0,413)],['right','right','wrong'])
        self.assertEqual(NP._value_from_rows('number',['n','d','rate'],[[10,80,0.125]]),0.125)
        self.assertIsNone(NP._value_from_rows('number',['org','rate'],[['a',0.1],['b',0.2]]))


if __name__=='__main__':unittest.main()
