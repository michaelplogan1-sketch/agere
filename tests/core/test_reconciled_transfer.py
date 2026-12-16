"""Exercise changes in the underlying evidence, not a growing list of known answers."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from clinical_core.agere.clinical import (ask_context, answer_release, contract_performance as contracts,
                                          measures, request_guard)
from clinical_core.agere.tiered import (bottles, learn, note_proof, reconciliation, reviewed_transfer as transfer,
                                       structured_source)


class ClinicalEvidence(TestCase):
    def test_use_temporality_and_intent(self):
        for med in ('alpha','beta','gamma'):
            past=f'Previously she took {med} once daily.'
            present=f'Currently she takes {med} nightly.'
            for target,expected in [('previously',past),('currently',present)]:
                spec,=note_proof.compile_parts([f'How often was she {target} taking {med}?'],'')
                for claims in ([past,present],[present,past]):
                    text=' '.join(claims+[f'Orders: Take {med} every morning.'])
                    self.assertEqual(list(note_proof.matches(spec,text)),[expected])
            for text in (past,f'She should take {med} daily.',f'Currently her sister takes {med} daily.',
                         present+f' She has stopped {med}.',f'Currently {med} prescribed once daily.'):
                row=note_proof.ed.Record('r','notes','2030-01-01',
                    dict(text=text,note_status='signed',source_document_id='DocumentReference/r'))
                self.assertFalse(list(note_proof.witnesses(spec,[row])))
            plan,=note_proof.compile_parts([f'How often should she take {med}?'],'')
            self.assertNotEqual(plan.relation,'reported_use')

    def test_per_encounter_contradictions_survive_omitted_citation(self):
        with TemporaryDirectory() as root:
            path=Path(root)/'chart.db'
            with closing(sqlite3.connect(path)) as db:
                db.execute('CREATE TABLE record(record_id,patient_id,stream,event_date,payload)')
                def put(key,phrase,enc):
                    body=dict(encounter_id=enc,note_type='34111-5',source_system='fhir:test',note_status='signed',
                              text=phrase,source_table='notes',source_document_id='DocumentReference/'+key)
                    db.execute('INSERT INTO record VALUES(?,?,?,?,?)',(key,'A','notes','2032-01-01',json.dumps(body)))
                    db.commit()
                quote='Currently she takes alpha daily.'
                put('first',quote,'one')
                put('other','Currently she takes alpha twice daily.','two')
                spec=note_proof.Requirement(relation='reported_use',subject='alpha',qualifier='current')
                def check():
                    return note_proof.verify(path,{'patient':'A','encounter':'one'},
                        [dict(record_id='first',source_id='DocumentReference/first',field='text',excerpt=quote)],spec)
                self.assertFalse(check())
                put('second','She stopped alpha.','one')
                self.assertTrue(check())

    def test_wrong_or_uncertain_diagnosis_is_not_confirmation(self):
        spec,=note_proof.compile_parts(['What was the diagnosis for asthma'],'provider note')
        self.assertEqual(spec.subject,'asthma')
        for phrase in ['Diagnosis: eczema.','Diagnosis: possible asthma.','Diagnosis: asthma ruled out.']:
            self.assertFalse(list(note_proof.matches(spec,phrase)))
        self.assertEqual(list(note_proof.matches(spec,'Diagnosis: asthma.')),['Diagnosis: asthma.'])


class NativeChecks(TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/'semantic.sqlite3'
        self.book=Path(tmp.name)/'bottles.db'
        env=patch.dict(os.environ,AGERE_TIERED_DB=str(self.path),AGERE_BOTTLED='on',
                      AGERE_TIERED_BOTTLES=str(self.book))
        env.start()
        self.addCleanup(env.stop)
        self.db=sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE meta(key,value);
            INSERT INTO meta VALUES('version','test'),('source_digest','source'),('as_of','2030-03-31');
            CREATE TABLE enrollment_span(patient_id,attribution_practice_id,coverage_start,available_date,record_id);
            INSERT INTO enrollment_span VALUES
             ('A','p1','2030-01-01','2030-01-01','REC-e1'),('A','p1','2030-01-02','2030-01-03','REC-e2'),
             ('A','p2','2030-01-04','2030-01-04','REC-e3'),('B',null,'2030-01-01','2030-01-02','REC-e4'),
             ('C','p2','2030-01-01','2030-04-02','REC-e5'),('B','p2','2030-02-01','2030-02-02','REC-e6');
            CREATE TABLE payer_adjudication(patient_id,payer_claim_id,service_from,available_date,claim_status,
                                             paid_cents,record_id,sequence);
            INSERT INTO payer_adjudication VALUES
             ('A','X','2030-01-04','2030-01-06','paid',300,'p1',1),
             ('A','X','2030-01-04','2030-01-08','reversal',-300,'p2',2),
             ('A','X','2030-01-04','2030-02-08','paid',123,'p3',3),
             ('B','X','2030-01-04','2030-01-06','paid',900,'p4',1);
        """)

    def invoke(self,month,omit=False):
        q=f'Give the distinct attributed denominator by practice for coverage starting in 2030-{month}'
        with ask_context.request(None,q,source={'version':1}) as ctx:
            result=structured_source.native_attribution_count(q)
            if omit:
                result['answer']['sources'].pop()
            return answer_release.finalize(q,result,ctx,record_database=self.path)

    def test_unique_members_overlap_and_late_enrollment(self):
        result=self.invoke('01')
        proof=result['planner_receipt']['reconciliation']['checked']
        self.assertEqual((proof['distinct'],proof['unassigned_only'],proof['overlap']),(1,1,1))
        self.assertEqual(proof['by_practice'],dict(p1=1,p2=1))
        self.assertEqual(set(result['answer']['sources']),{'REC-e1','REC-e2','REC-e3'})

    def test_reuse_rebinds_after_refresh_and_rejected_answer_never_earns_credit(self):
        self.invoke('01')
        failed=self.invoke('02',omit=True)
        self.assertEqual(failed['answer']['status'],'partial')
        self.assertEqual(failed['bottle_reuse'],dict(attempted=1,credited=0))
        self.db.execute("UPDATE enrollment_span SET record_id='REC-new' WHERE record_id='REC-e6'")
        self.db.commit()
        accepted=self.invoke('02')
        self.assertEqual(accepted['answer']['sources'],['REC-new'])
        self.assertEqual(accepted['bottle_reuse'],dict(attempted=1,credited=1))
        with closing(sqlite3.connect(self.book)) as db:
            self.assertEqual(db.execute('SELECT uses FROM bottle').fetchall(),[(1,)])

    def test_ambiguous_month_or_before_is_not_a_valid_rebind(self):
        q='Show attributed denominator by practice for coverage starting in 2030-01'
        for suffix in (' or 2030-02',' before 2030-03',' only',' and 2030-01'):
            self.assertIsNone(structured_source.native_attribution_count(q+suffix))

    def test_boundary_values_current_flags_and_excluded_people(self):
        self.db.executescript("""
        CREATE TABLE measurement(patient_id,value,unit,available_date,record_id,result_status,
                                 result_current,correction_link_issue,concept);
        INSERT INTO measurement VALUES
         ('A',60,'mL/min/1.73m2','2030-01-01','REC-l1','corrected',1,null,'egfr'),
         ('C',45,'mL/min/1.73m2','2030-01-01','REC-l2','corrected',1,null,'egfr'),
         ('A',37,'mL/min/1.73m2','2030-01-01','REC-l3','corrected',0,null,'egfr'),
         ('B',22,'mL/min/1.73m2','2030-04-01','REC-l4','corrected',1,null,'egfr');
        """)
        bindings=dict(month='2030-01',cutoff='2030-03-31')
        spans=self.db.execute('SELECT patient_id,coverage_start,available_date,record_id '
            "FROM enrollment_span WHERE record_id IN ('REC-e1','REC-e2','REC-e3','REC-e4')").fetchall()
        values=[('A',60,'mL/min/1.73m2','2030-01-01','REC-l1')]
        proof=reconciliation.corrected_roster(self.db,bindings,60,spans,values)
        self.assertEqual((proof['denominator'],proof['below']),(2,0))
        self.assertFalse(reconciliation.corrected_roster(self.db,bindings,60,spans[:-1],values))
        self.db.execute("UPDATE measurement SET value=59 WHERE record_id='REC-l1'")
        self.assertFalse(reconciliation.corrected_roster(self.db,bindings,60,spans,values))

    def test_signed_claim_cutoff_and_duplicate(self):
        params=dict(patient='A',claim='X',service='2030-01-04',cutoff='2030-01-31')
        rows=[('p1','paid','2030-01-06',300),('p2','reversal','2030-01-08',-300)]
        def verify(r):return reconciliation.payments(self.db,params,r)
        self.assertEqual(verify(rows)['net_cents'],0)
        self.assertFalse(verify(rows[:1]))
        self.assertFalse(verify(rows+[rows[0]]))
        params.update(cutoff='2030-03-01')
        self.assertFalse(verify(rows))
        rows.append(('p3','paid','2030-02-08',123))
        self.assertEqual(verify(rows)['net_cents'],123)
        self.db.execute("INSERT INTO payer_adjudication SELECT * FROM payer_adjudication WHERE record_id='p1'")
        self.assertFalse(verify(rows+rows[:1]))

    def test_unknown_and_wrong_sign_are_not_zero(self):
        for amount in (None,300,2.5):
            self.db.execute("UPDATE payer_adjudication SET paid_cents=? WHERE record_id='p2'",(amount,))
            self.assertFalse(reconciliation.payments(self.db,dict(patient='A',claim='X',service='2030-01-04',
                cutoff='2030-01-31'),[('p1','paid','2030-01-06',300),('p2','reversal','2030-01-08',amount)]))


class LearningChecks(TestCase):
    def test_gains_never_cancel_regressions(self):
        before={k:dict(bottle_id=7,correct=k==2,usd=0.2,frontier_calls=1) for k in (1,2)}
        for change in [dict(correct=False),dict(usd=0.22),dict(frontier_calls=2),dict(status='partial'),
                       dict(exact_citations=False),dict(validation_failed=['wrong sign'])]:
            after={1:dict(before[1],correct=True,usd=0,frontier_calls=0),2:dict(before[2],**change)}
            review=learn.transfer_review(7,[1,2],before,after)
            self.assertEqual(review['improved'],[1])
            self.assertEqual(review['failures'],[2])
        self.assertEqual(learn.transfer_review(6,[2],before,before)['unexercised'],[2])

    def test_missing_or_unpriced_comparisons(self):
        row=dict(correct=True,id=1,usd=0.0,frontier_calls=0)
        for bad in ([],[row,row],[dict(row,id=2)],[dict(row,usd=float('nan'))],[dict(row,total_cost_known=False)]):
            self.assertFalse(learn.paired_cases([row],[row],bad))

    def test_verified_pairs_and_unseen_improvement_required(self):
        examples=[dict(binding=i,domain='attribution',failed=True,reviewed=True,exact=True,
                       original='coverage beginning in June',correction='coverage starting in June') for i in (1,2)]
        for bad in (dict(binding=1),dict(failed=False),dict(reviewed=False),dict(exact=False)):
            self.assertFalse(transfer.propose([examples[0],dict(examples[1],**bad)]))
        rules=transfer.propose(examples)
        self.assertEqual(len(rules),1)
        records=[dict(binding=i,applied=rules,baseline_exact=False,exact=True,attempts=0,complete=True) for i in (3,4)]
        self.assertEqual(transfer.promote(rules,examples,records),rules)
        for bad in (dict(binding=1),dict(binding=3),dict(attempts=1),dict(exact=False),dict(complete=False)):
            with self.assertRaises(ValueError):
                transfer.promote(rules,examples,[records[0],dict(records[1],**bad)])
        with self.assertRaises(ValueError):
            transfer.promote(rules,examples,[dict(r,baseline_exact=True) for r in records])

    def test_translations_do_not_store_or_change_scope_and_numbers(self):
        for changed in ('coverage beginning 2030','not covered','coverage before','coverage prior','never enrolled'):
            self.assertIsNone(transfer.alignment('attribution',changed,'coverage starting'))
        for rule in transfer.RELEASED:
            name,phrase,target=rule
            text=f'{phrase} on 2030-12-03 under the 12.5 threshold for P-140'
            self.assertEqual(transfer.normalize(name,text),text.replace(phrase,target))
            self.assertEqual(transfer.normalize(name,text+' '+phrase),text+' '+phrase)
            with transfer.trial(()):
                self.assertEqual(transfer.normalize(name,text),text)

    def test_no_recipe_saved_on_partial(self):
        with TemporaryDirectory() as root:
            with closing((library:=bottles.Bottles(Path(root)/'book')).db):
                with request_guard.request('Q') as guard:
                    library.add('Q',{},dict(ok=True),{})
                    guard.finish({'answer':{'status':'partial'}})
                self.assertEqual(library.full(),[])


class PopulationAndFinance(TestCase):
    def test_exclusions_and_group_reassignment(self):
        rows=[('north','A',True,False),('north','B',False,True)]
        groups={'north':dict(eligible=2,excluded=1,denominator=1,numerator=1)}
        measures.membership_check(rows,groups)
        for changed in [rows[:1],rows+rows[:1],[('south','A',True,False),rows[1]],
                        [('north','A',False,False),rows[1]]]:
            with self.assertRaises(ValueError):
                measures.membership_check(changed,groups)

    def test_quality_gate_binds_direction_membership_and_exclusions(self):
        rows=[dict(patient_id='A',excluded=False,met=True),dict(patient_id='B',excluded=True,met=False)]
        quality=dict(overall=dict(numerator=1,denominator=1),patient_rows=rows)
        def gate(q,direction='higher_is_better'):
            return contracts._quality_gate(q,['A','B'],dict(quality=dict(target_bps=6000)),
                                           dict(unit='patient',direction=direction))
        self.assertTrue(gate(quality))
        self.assertFalse(gate(quality,'lower_is_better'))
        self.assertIsNone(gate(dict(quality,partial=True)))
        for wrong in (dict(met=True),dict(patient_id='C'),dict(excluded=False)):
            with self.assertRaises(ValueError):
                gate(dict(quality,patient_rows=[rows[0],dict(rows[1],**wrong)]))

    def test_saved_version_direction_and_capped_loss(self):
        with TemporaryDirectory() as tmp, closing(sqlite3.connect(':memory:')) as db:
            name='demo-vbc-2029-c3'
            target=Path(tmp)/(name+'.json')
            data=json.loads((contracts.DIRECTORY/target.name).read_text())
            data.update(version=2,downside_rate_bps=5000,loss_cap_cents=350,benchmark_pmpm_cents=10000)
            target.write_text(json.dumps(data))
            db.executescript("""
            CREATE TABLE member_month(patient_id,month,payer_id,attribution_practice_id,record_id);
            INSERT INTO member_month VALUES ('K','2029-05','WH-PAYER-C3','Practice1','E1');
            CREATE TABLE payer_claim(payer_claim_id,patient_id,payer_id,service_from,allowed_cents,
                                     counts_in_metrics,last_available_date,record_id);
            INSERT INTO payer_claim VALUES('S','K','WH-PAYER-C3','2029-05-04',12000,1,'2029-06-01','R1'),
            ('Old','K','WH-PAYER-C3','2029-05-04',95000,0,'2029-06-01','R2'),
            ('Late','K','WH-PAYER-C3','2029-05-04',450,1,'2031-01-01','R3');
            """)
            assessment={'overall':{'denominator':1,'numerator':1},
                        'patient_rows':[{'patient_id':'K','met':True,'excluded':False}]}
            with patch.object(contracts,'DIRECTORY',Path(tmp)),patch.dict(os.environ,AGERE_CONTRACT_INPUTS=''), \
                    patch.object(contracts.vbc,'eligibility',return_value={'K':{}}), \
                    patch.object(measures,'evaluate_db',return_value=assessment):
                plan=contracts.validate({'contract_id':name})
                def report():
                    return contracts.run(db,None,plan,'2030-01-31')
                original=report()
                self.assertEqual(original['summary']['illustrative_net_provider_cents'],-350)
                self.assertEqual(original['table'][0]['source_record_ids'],['E1','R1'])
                db.execute("UPDATE payer_claim SET allowed_cents=10003 WHERE record_id='R1'")
                self.assertEqual(report()['summary']['illustrative_net_provider_cents'],-2)
                db.execute("UPDATE payer_claim SET allowed_cents=NULL WHERE record_id='R1'")
                self.assertIsNone(report()['summary']['illustrative_net_provider_cents'])
                db.execute("UPDATE payer_claim SET allowed_cents=8000 WHERE record_id='R1'")
                assessment['patient_rows'][0]['patient_id']='outside'
                guarded=report()
                self.assertIsNone(guarded['summary']['illustrative_provider_share_cents'])
                self.assertEqual(guarded['quality']['patient_rows'],[])
                self.assertEqual(guarded['summary']['observed_allowed_cents'],8000)
                db.execute("INSERT INTO payer_claim SELECT * FROM payer_claim WHERE record_id='R1'")
                with self.assertRaises(ValueError):
                    report()
                target.write_text(json.dumps(dict(data,version=3,loss_cap_cents=60)))
                with self.assertRaisesRegex(ValueError,'changed'):
                    report()
                del data['loss_cap_cents']
                target.write_text(json.dumps(data))
                with self.assertRaisesRegex(ValueError,'explicit'):
                    contracts.load(name)
