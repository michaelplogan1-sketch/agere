import sqlite3
import unittest
from unittest.mock import patch

from clinical_core.agere.tiered import aco, evidence_delivery, note_selection, store


class EvidenceDeliveryTests(unittest.TestCase):
    def test_patient_only_source_skips_warehouse_risk_cache(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('CREATE TABLE patient(patient_id TEXT PRIMARY KEY)')
        with patch.object(aco, 'cache_path', side_effect=AssertionError('Risk cache opened for a patient chart')):
            aco.install(db, ['synthetic-person'])
        self.assertFalse(db.execute("SELECT 1 FROM pragma_database_list WHERE name='gov'").fetchone())

    def test_forward_link_preserves_missing_or_contradictory_reverse_pointer(self):
        db = sqlite3.connect(':memory:')
        db.execute('CREATE TABLE payer_claim(patient_id,payer_id,payer_claim_id,service_from,claim_type,final_status,version_status,counts_in_metrics,original_payer_claim_id,superseded_by_payer_claim_id,paid_cents)')
        db.executemany('INSERT INTO payer_claim VALUES (?,?,?,?,?,?,?,?,?,?,?)', [
            ('a','p','old','2028-01-01','professional','voided','superseded_by_replacement',0,None,None,400),
            ('a','p','new','2028-02-01','professional','paid','current',1,'old',None,700),
            ('b','p','other','2028-02-01','professional','paid','current',1,'old',None,800)])
        aco.install_attribution(db,{'payer_claim'})
        self.assertEqual(db.execute('SELECT replacement_id,found_predecessor_id,paid_change_cents FROM ask_claim_predecessor ORDER BY 1').fetchall(),
                         [('new','old',300),('other',None,None)])
        db.close()

    def test_anchored_read_stays_with_selected_patient(self):
        db = sqlite3.connect(':memory:')
        db.execute('CREATE TABLE document(record_id,patient_id,event_date,document_type,source)')
        db.executemany('INSERT INTO document VALUES (?,?,?,?,?)',[
            ('a','P1','2028-06-03','progress','clinical_note'),('b','P2','2028-06-03','progress','clinical_note')])
        question = 'What did the June 3, 2028 note say about SYN-00000001-123?'
        self.assertFalse(note_selection.anchored_notes(question, db, ['P1']))
        evidence = note_selection.anchored_notes('What did my June 3, 2028 note say?', db, ['P1'])
        self.assertEqual([r[0] for r in evidence[0]['rows']],['a'])
        self.assertFalse(note_selection.anchored_notes('What did the June 3, 2028 note say?', db, None))
        db.close()

    def test_explicit_notes_precede_comparison_date_and_cannot_substitute_another(self):
        with sqlite3.connect(':memory:') as db:
            db.execute('CREATE TABLE document(record_id,patient_id,event_date,document_type,source)')
            db.executemany('INSERT INTO document VALUES (?,?,?,?,?)', [
                ('WHL-R-1','P1','2028-03-02','progress','clinical_note'),
                ('WHL-R-2','P1','2028-03-02','progress','clinical_note'),
                ('WHL-R-3','P1','2027-01-02','summary','clinical_note'),
                ('WHL-R-4','P2','2027-01-02','progress','clinical_note')])
            question='Do notes WHL-R-1 and WHL-R-2 describe my visit on 2027-01-02?'
            entry,=note_selection.anchored_notes(question,db,['P1'])
            self.assertEqual([r[0] for r in entry['rows']],['WHL-R-1','WHL-R-2'])
            self.assertIsNone(note_selection.single_document(question,db,['P1']))
            for missing in ('WHL-R-4','WHL-R-5'):
                self.assertFalse(note_selection.anchored_notes('Does '+missing+' describe my visit on 2027-01-02?',db,['P1']))

    def test_one_note_can_support_two_parts_and_leave_a_third_unknown(self):
        original='What medication did I stop, why did I stop it, and did the note establish my highest tolerated dose?'
        def judge(subject, fields, evidence, **kwargs):
            self.assertEqual(subject,original)
            self.assertEqual(len(fields),3)
            labels=['s0','s1','unknown']
            return {'steps':[], 'judgments':{key:{'label':label,'decided_by':None if label=='unknown' else 'jev'}
                                              for key,label in zip(fields,labels)}}
        note={'event_date':'2029-05-01','source':'clinical_note','text':'Stopped carvedilol. Dizziness was the reason.'}
        with patch.object(store,'texts',return_value={'r':note}), patch.object(store,'as_of',return_value='2029-05-05'), \
                patch('clinical_core.agere.clinical.system_one.judge_fields',side_effect=judge) as provider:
            result=note_selection.review_passages(original,['r'],None,{},[])
        provider.assert_called_once()
        self.assertEqual([v['quote'] for v in result[0]['findings']],['Stopped carvedilol.','Dizziness was the reason.'])

    def test_completed_lab_lookup_declines_added_reason_patient_or_threshold(self):
        from clinical_core.agere.tiered.bound_evidence import finalized_measurement_request
        base='For P-1003 what were the latest finalized potassium results before 2029-11-02?'
        self.assertEqual(finalized_measurement_request(base),('P-1003','2029-11-02',['potassium']))
        for extra in (' Why did it change?', ' For P-1004 too?', ' Above 9?'):
            self.assertIsNone(finalized_measurement_request(base+extra))

    def test_single_document_keeps_explicit_cross_source_question_on_full_route(self):
        text='What did this note say? Reconcile it with pharmacy history.'
        with patch.object(note_selection,'anchored_notes') as locate:
            self.assertIsNone(note_selection.single_document(text,None,None))
            locate.assert_not_called()

    def test_cost_distinguishes_full_response_reuse_from_prompt_caching(self):
        from clinical_core.agere.tiered.app import _paid_steps
        self.assertEqual(_paid_steps([{'model':'jev','cache_hit':True},
            {'model':'perplexity','cache_hit':True},{'model':'haiku','cache_read':200},
            {'model':'jev','outcome':'prepared'},{'tier':'sql'}]),1)

    def test_calendar_day_comparisons_require_both_original_dates_and_correct_direction(self):
        doc='Discharged 2030-03-07. Care began 2030-03-13T01:00+00:00.'
        claim='The timestamp (2030-03-13T01:00+00:00) is 6 calendar days after 2030-03-07.'
        self.assertEqual(note_selection.documented_date_differences(claim,doc),{'6'})
        for wrong in (claim.replace('6 calendar','7 calendar'),claim.replace('after','before'),claim.replace('03-13','04-13')):
            self.assertFalse(note_selection.documented_date_differences(wrong,doc))

    def test_grounding_preserves_values_that_coincide_with_numbered_headings(self):
        from clinical_core.agere.tiered.narrative import finding_numbers
        answer='1. Findings: reviewed. 2. New results: potassium 2.5. 3. Visits: 1 ED visit.'
        self.assertEqual(finding_numbers(answer),{'2.5','1'})
        self.assertEqual(finding_numbers('Potassium was 3.1. Count: 2.'),{'3.1','2'})

    def test_registered_ask_runs_full_recipe_before_generalist(self):
        from clinical_core.agere.tiered import app
        from types import SimpleNamespace
        from contextlib import ExitStack
        with ExitStack() as patching:
            for name,value in [('warehouse_gpt.subscription_planner',True),('warehouse_gpt.registered_scope',True),
                    ('recipes.match',('claim_example',{})),('certified.annual_recipe',None),('bottles.Bottles.match',None)]:
                patching.enter_context(patch('clinical_core.agere.tiered.'+name,return_value=value))
            route=patching.enter_context(patch.object(app.router,'answer',return_value={'status':'answered'}))
            done=patching.enter_context(patch.object(app,'_render_outcome',return_value='checked'))
            generalist=patching.enter_context(patch.object(app,'_takeover'))
            self.assertEqual(app._climb(SimpleNamespace(),'Show the reconciled annual count',None,True,{}),'checked')
            self.assertEqual(route.call_args.kwargs['tiers'],('bottles','recipes'))
            done.assert_called_once()
            generalist.assert_not_called()

    def test_derived_percent_requires_same_row_and_unit(self):
        from clinical_core.agere.tiered import narrative
        cols = ['full_paid_dollars','late_paid_dollars','eligible_patients','late_claims']
        self.assertEqual(narrative.row_shares(cols,[(200,65,20,14),(0,0,30,0)]),
                         [{'numerator':'late_paid_dollars','denominator':'full_paid_dollars','percent_by_row':['32.5',None]}])

    def test_delivered_calculations_are_bound_to_returned_groups_and_cited_appointments(self):
        from clinical_core.agere.tiered import narrative
        results=[dict(columns=['service_month','paid_dollars','late_paid_dollars'],
                      rows=[['2029-01',80,20],['2029-02',50,25]])]
        answer='2029-01 $80 total and $20 late. 2029-02 $50 total and $25 late.'
        tables=narrative.presented_shares('Monthly dollar share?',answer,results)
        self.assertEqual([row[-1] for row in tables[0]['rows']],['25.0','50.0'])
        self.assertFalse(narrative.presented_shares('Monthly dollar share?',answer.split('2029-02')[0],results))
        db=sqlite3.connect(':memory:')
        db.execute('CREATE TABLE appointment(patient_id,appointment_id,booked_date,scheduled_date,final_status,kept)')
        db.executemany('INSERT INTO appointment VALUES (?,?,?,?,?,?)',[
            ('p','UH-APPT-a','2029-01-01','2029-01-07','fulfilled',1),
            ('p','UH-APPT-b','2029-01-03','2029-01-20','no_show',0)])
        question='What was the difference in appointment lead time?'
        cited='UH-APPT-a and UH-APPT-b'
        self.assertIn('11 calendar days',narrative.presented_interval_gap(question,cited,db,['p'])[0])
        self.assertIsNone(narrative.presented_interval_gap(question,cited,db,['another']))
        db.close()

    def test_each_output_keeps_its_own_source(self):
        work = evidence_delivery.EvidenceDelivery('How many bookings, what did the patient say, and did they attend?')
        work.plan([{'request':'How many bookings','tool':'sql'},{'request':'what did the patient say','tool':'notes'},
                   {'request':'did they attend','tool':'availability'}])
        results=[{'sql':'SELECT count(*) AS booked FROM appointment','columns':['booked'],'rows':[[2]]}]
        opened={'r':{'date':'2028-04-10','spans':['I need a ride.']}}
        work.bind([{'item':1,'table':1},{'item':2,'record_id':'r','quote':'I have a ride.'},
                   {'item':3,'checked':['appointments'],'limitation':'No attendance recorded.'}],results,opened)
        self.assertEqual(work.open_items(),['what did the patient say','did they attend'])
        work.checked.add('appointment')
        work.bind([{'item':2,'record_id':'r','quote':'I need a ride.'},
                   {'item':3,'checked':['appointment'],'limitation':'Attendance requires an encounter linked to the booking.'}],results,opened)
        text,tables=work.render(results)
        self.assertFalse(work.open_items())
        self.assertIn('booked: 2',text)
        self.assertEqual(tables[0]['rows'],[[2]])
        self.assertIn('2028-04-10 (r)',text)

    def test_month_and_payer_binding_preserves_claim_multiplicity_and_patient_scope(self):
        db=sqlite3.connect(':memory:')
        db.executescript("""CREATE TABLE member_month(patient_id,month,payer_id);
            CREATE TABLE payer_claim(patient_id,payer_id,service_from,claim_id);
            INSERT INTO member_month VALUES ('A','2029-01','X'),('A','2029-01-01','X'),('B','2029-01','X');
            INSERT INTO payer_claim VALUES ('A','X','2029-01-20',1),('A','Y','2029-01-20',2),
            ('A','X','2029-02-01',3),('B','X','2029-01-20',4);""")
        sql='SELECT claim_id FROM ask_member_medical_claim ORDER BY claim_id'
        with patch.object(store,'mapping',return_value=None):
            self.assertEqual(db.execute(store._portable(sql,['A'])).fetchall(),[(1,)])
        aco.install_attribution(db,{'member_month','payer_claim'})
        self.assertEqual(db.execute(sql).fetchall(),[(1,),(4,)])
        db.close()

    def test_long_source_remains_readable_to_its_last_sentence(self):
        sentences = [f'Sentence {n} is present.' for n in range(80)]
        windows=list(note_selection.passage_windows({'text':' '.join(sentences)}))
        self.assertGreater(len(windows),1)
        self.assertEqual([s for batch in windows for s in batch],sentences)

    def test_event_roster_proof_cannot_be_replaced_by_two_unrelated_totals(self):
        individual_counts=[{'sql':'select count(*) from member_month'},{'sql':'select count(*) from payer_claim'}]
        self.assertFalse(aco.membership_evidence(individual_counts))
        cross={'sql':'select v.patient_id,v.event_date,m.month from visit v cross join member_month m'}
        self.assertFalse(aco.membership_evidence([cross]))
        self.assertTrue(aco.membership_evidence([{'sql':'select count(*) from ask_member_medical_claim'}]))
        joined={'sql':"select count(*) from visit v join member_month m on m.patient_id=v.patient_id and substr(v.event_date,1,7)=substr(m.month,1,7)"}
        self.assertTrue(aco.membership_evidence([joined]))

    def test_dispensing_joins_use_the_same_member_and_month(self):
        def accepted(sql):
            return aco.membership_evidence([{'sql':sql}])
        cte = ("WITH periods AS (SELECT patient_id, attribution_month AS month FROM ask_member_period), "
               "disp AS (SELECT DISTINCT patient_id,substr(CAST(fill_date AS TEXT),1,7) AS month FROM fill) ")
        joined = 'SELECT count(*) FROM periods m LEFT JOIN disp f ON f.patient_id=m.patient_id AND f.month=m.month'
        self.assertTrue(accepted(cte+joined))
        self.assertTrue(accepted(cte.replace('FROM fill','FROM ask_member_dispensing')+joined))
        self.assertTrue(accepted(cte.replace('substr(CAST(fill_date AS TEXT),1,7)','attribution_month')
                                 .replace('FROM fill','FROM ask_member_dispensing')+joined))
        self.assertTrue(accepted(cte+'SELECT count(*) FROM periods m JOIN disp f USING(patient_id,month)'))
        self.assertFalse(accepted(cte+joined.replace(' AND ', ' OR ')))
        self.assertFalse(accepted(cte+joined.replace('f.month=m.month','f.month=f.month')))
        self.assertFalse(accepted(cte+joined.replace('f.patient_id=m.patient_id','m.patient_id=m.patient_id')))
        self.assertFalse(accepted(cte.replace('substr(CAST(fill_date AS TEXT),1,7)', 'drug_class')+joined))
        self.assertFalse(accepted(cte+joined.replace('f.month=m.month','1=1')+' JOIN disp g ON g.month=m.month'))
        self.assertFalse(accepted('WITH unused AS (SELECT * FROM ask_member_dispensing) SELECT count(*) FROM fill'))
        self.assertTrue(accepted(cte+'SELECT count(*) FROM periods m WHERE EXISTS '
                                 '(SELECT 1 FROM disp f WHERE f.patient_id=m.patient_id AND f.month=m.month)'))

    def test_monthly_counts_keep_event_attribution_through_both_aggregates(self):
        sql = """SELECT m.month,m.members,c.claims FROM
             (SELECT month,count(DISTINCT patient_id) AS members FROM member_month
              WHERE payer_id='P' GROUP BY month) m LEFT JOIN
             (SELECT mm.month,count(pc.payer_claim_id) AS claims FROM payer_claim pc
              JOIN member_month mm ON mm.patient_id=pc.patient_id AND mm.payer_id=pc.payer_id
              AND mm.month=substr(pc.service_from,1,7) WHERE pc.payer_id='P' GROUP BY mm.month) c
              ON c.month=m.month"""
        self.assertTrue(aco.membership_evidence([{'sql':sql}]))
        for before, after in (('c.month=m.month','1=1'),('mm.patient_id=pc.patient_id','1=1'),
                              ('mm.month=substr(pc.service_from,1,7)','1=1'),("pc.payer_id='P'","pc.payer_id='Q'"),
                              ('mm.payer_id=pc.payer_id','1=1')):
            with self.subTest(before=before):
                self.assertFalse(aco.membership_evidence([{'sql':sql.replace(before,after)}]))

    def test_governed_dispensing_view_includes_other_payers_only_in_the_attributed_month(self):
        db = sqlite3.connect(':memory:')
        with db:
            db.executescript("""CREATE TABLE member_month(patient_id,month,payer_id);
                CREATE TABLE fill(patient_id,fill_date,payer_id);
                INSERT INTO member_month VALUES('a','2029-08','M'),('a','2029-08','M'),('b','2029-08','M');
                INSERT INTO fill VALUES('a','2029-08-03','OTHER'),('a','2029-09-03','M'),('c','2029-08-04','M');""")
            aco.install_attribution(db,{'member_month','fill'})
            self.assertEqual(db.execute('SELECT patient_id,payer_id,attribution_payer_id FROM ask_member_dispensing').fetchall(),
                             [('a','OTHER','M')])
        db.close()
