"""Qualification for the local composite selection and case-log routes."""
from types import SimpleNamespace
from unittest import TestCase, mock
from clinical_core.agere.clinical import request_guard
from clinical_core.agere.tiered import case_sets, clause_support, evidence_first as ef


def facts(*lines):
    return [ef.Fact(SimpleNamespace(day='2030-04-%02d'%(i+1),body={'patient_id':'p'+str(i)}),
                    'note','text',s,'DocumentReference/'+str(i),'Case log',s)
            for i,s in enumerate(lines)]


def proof(q,rows):
    return case_sets.verify(q,request_guard.parts(q),rows,ef._antecedent(q)=='collection',[])


class SetProof(TestCase):
    def setUp(self):
        self.rows=facts('A received a blue kit. The screen was completed.',
                        'B received a blue kit. The screen was canceled.',
                        'C received a green kit. The screen was completed.',
                        'D requested a blue kit. The request was denied.')
        self.count='Which screens were completed and how many were there?'

    def test_local_set_ignores_order_and_never_asks_a_model_to_count(self):
        for rows in (self.rows,self.rows[::-1]):
            with mock.patch.object(request_guard,'select_packet') as call:
                selected,groups=ef._select(self.count,request_guard.parts(self.count),rows,True,True,[])
                self.assertEqual({rows[i].value[0] for i in selected['1']},{'A','C'})
                self.assertEqual([0,2] if rows==self.rows else [1,3],groups[0][1])
                self.assertTrue(groups[0][0].endswith('2'))
                call.assert_not_called()

    def test_cancel_does_not_remove_eligibility(self):
        q='Among the blue kits issued, how many resulted in completed screens out of how many issued?'
        selected,groups=proof(q,self.rows)
        self.assertEqual({'1':[0,1]},selected)
        self.assertIn('1 of 2',groups[0][0])

    def test_intersect_sets_before_counting(self):
        q='Which screens were completed, and of those which received a blue kit?'
        selected,groups=proof(q,self.rows)
        self.assertEqual({'1':[0,2],'2':[0]},selected)
        self.assertEqual([0],groups[1][1])

    def test_two_different_event_objects(self):
        rows=facts('A declined the survey. A signed the release.',
                   'B signed the survey. The release was declined.')
        _,groups=proof('Which participants declined the survey versus the release?',rows)
        self.assertEqual([[0],[1]],[ids for _,ids in groups])

    def test_do_not_merge_subjects_or_records(self):
        rows=self.rows[:]
        self.assertIsNone(proof(self.count,rows+[rows[0]]))
        rows[1].row.body['patient_id']='p0'
        self.assertIsNone(proof(self.count,rows))

    def test_declined_unsigned_and_planned_are_not_positive(self):
        rows=facts('A signed the waiver and the release.',
                   'B signed the waiver and the release remains unsigned.',
                   'C has not signed the release.')
        self.assertEqual({'1':[0]},proof('Which participants signed the release?',rows)[0])
        self.assertIsNone(proof(self.count,facts('Screen was completed.','Screen was to be completed tomorrow.')))

    def test_ambiguous_conflicting_and_reversed_facts_defer(self):
        for line in ('Screen was completed. Screen was not completed.',
                     'Screen was completed in error.', 'Screen possibly completed.',
                     'Screen was completed. Entry reversed.', 'Screen status uncertain.'):
            self.assertIsNone(proof(self.count,facts('A screen was completed.',line)),line)
        self.assertIsNone(proof('Which screens were completed within six days?',self.rows))
        self.assertIsNone(proof('Which screens were completed before discharge?',self.rows))
        self.assertIsNone(proof('Which screens were completed and how many declined it?',self.rows))

    def test_conflicting_status_not_counted_as_unconfirmed(self):
        q='Which events were completed, and of those which lacked confirmed payment?'
        rows=facts('Event completed. Payment settled.', 'Event completed. No details available.')
        self.assertIsNone(proof(q,rows))

    def test_no_partial_set_release_on_conflicting_note(self):
        rows=facts('A screen was completed.', 'Screen was canceled. Screen was completed.')
        with mock.patch.object(request_guard,'select_packet') as call:
            self.assertEqual(({},[]),ef._select(self.count,request_guard.parts(self.count),rows,True,False,[]))
            call.assert_not_called()


class ClauseProof(TestCase):
    def check_contact(self,*notes):
        inputs=facts('A was negative.',*notes)
        inputs[0]=ef.Fact(inputs[0].row,'report','conclusion','A was negative.','DiagnosticReport/1','Report','A was negative.')
        selected={'1':[0]}
        steps=[]
        info=clause_support.extend({'1':'What did the test show','2':'How was I notified'},
                                   inputs,selected,{'2':([],[1])},steps)
        return selected,info

    def test_channel_and_uncertain_link(self):
        selected,info=self.check_contact('We reached the patient by telephone.')
        self.assertEqual({'1':[0],'2':[1]},selected)
        self.assertIn('not explicitly',info[0][0])

    def test_documented_result_communication(self):
        selected,info=self.check_contact('Results were discussed by telephone with the patient.')
        self.assertEqual([1],selected['2'])
        self.assertEqual([],info)

    def test_contact_needs_patient_and_channel_on_same_event(self):
        for line in ('Attempted to contact the patient by telephone.',
                     'Called the patient about scheduling by phone.',
                     'The patient was not reached by phone.',
                     'We reached the patient by phone about a prior issue.',
                     'The patient was reached. Phone number on file.'):
            self.assertNotIn('2',self.check_contact(line)[0],line)
        self.assertNotIn('2',self.check_contact('Reached patient by phone.','Reached patient by video.')[0])

    def test_one_model_cannot_import_unrelated_source(self):
        selected={'1':[0]}
        clause_support.extend({'1':'what arrived','2':'what was ordered'},facts('Kit arrived.','Refill ordered.'),
                              selected,{'2':([],[1])},[])
        self.assertEqual({'1':[0]},selected)

    def test_wrong_duration_or_unsupported_calculation_does_not_clear(self):
        selected={'1':[0]}
        clause_support.extend({'1':'what was given','2':'how long until recovery'},facts('A dose of 3 mg was given.'),
                              selected,{'2':([0],[0])},[])
        self.assertNotIn('2',selected)


class SnapshotAndRouting(TestCase):
    def test_event_and_issuance_both_matter(self):
        from clinical_core.agere.tiered import fhir_visit_evidence as visit
        row=SimpleNamespace(day='2029-03-01',body={})
        self.assertFalse(visit.visible(row,'2029-02-28'))
        self.assertTrue(visit.visible(row,'2029-03-01'))
        for field in ('source_fhir_issued_time','recorded_date','available_date','signed_time','resulted_time'):
            row.body={field:'2029-03-10T13:00:00Z'}
            self.assertFalse(visit.visible(row,'2029-03-09'),field)
            self.assertTrue(visit.visible(row,'2029-03-10'),field)

        row.day=None
        row.body={'source_fhir_issued_time':'2029-03-10T13:00:00Z'}
        self.assertTrue(visit.visible(row,'2029-03-10'))
        self.assertFalse(visit.visible(row,'2029-03-09'))
        row.body={}
        self.assertFalse(visit.visible(row,'2029-03-10'))

    def test_empty_timeline_stops_before_planning(self):
        import sqlite3
        from pathlib import Path
        for day in ('2029-03-01','2029-04-01'):
            db=sqlite3.connect(':memory:')
            db.execute('create table record (stream,event_date)')
            db.execute("insert into record values ('labs',?)",(day,))
            with (mock.patch.object(ef.store,'foreign',return_value=False),
                  mock.patch.object(ef.store,'mapping',return_value=False),
                  mock.patch.object(ef.store,'path',return_value=Path('semantic.sqlite3')),
                  mock.patch.object(ef.store,'connect',return_value=db),
                  mock.patch.object(ef.store,'as_of',return_value='2029-03-01'),
                  mock.patch.object(ef.primary_findings,'deliver') as reply):
                result=ef.outside_snapshot('What is the maximum level?','.')
                if day=='2029-04-01':
                    self.assertIs(result,reply.return_value)
                    self.assertIn('2029-03-01',reply.call_args.args[5])
                    self.assertNotIn(day,reply.call_args.args[5])
                    self.assertEqual([],reply.call_args.args[6])
                else:
                    reply.assert_not_called()

    def test_local_enumeration_vs_previous_turn(self):
        q='How many forms were submitted, and which cases were they?'
        self.assertEqual('enumeration',ef._antecedent(q))
        self.assertEqual({'1':[0],'2':[0]},proof(q,facts('A submitted the form.','B never submitted the form.'))[0])
        self.assertIsNone(ef._antecedent('How many saved forms were submitted, and which cases were they?'))
        self.assertIsNone(ef._antecedent('Which cases from the previous group were they?'))

    def test_update_object_does_not_allow_writes(self):
        self.assertFalse(ef._decline('Did the team receive an update?'))
        for q in ('Update the team.','Did they get the update, and can you update the plan?',
                  'Tell the team to update the chart','Did they get the update, and send the note?'):
            self.assertTrue(ef._decline(q))

    def test_extremum_and_endpoint_delta_are_explicit(self):
        rows=[]
        for i,v in enumerate([11,20,15]):
            row=SimpleNamespace(day='2031-04-0'+str(i+1),body={'value':v,'unit':'mg'})
            rows.append(ef.Fact(row,'lab','value',str(v),str(i),'Measure A','measure'))
        peak=ef._series('Which date was the highest Measure A?',rows)
        self.assertEqual([1],peak[0])
        self.assertIn('20 mg on 2031-04-02',peak[1])
        delta=ef._series('How did Measure A change from earliest to latest?',rows)
        self.assertEqual([0,2],delta[0])
        self.assertIn('increased by 4 mg',delta[1])


class LifecycleDenominators(TestCase):
    def test_separate_stages_do_not_cancel_each_other(self):
        rows=facts('A filed a petition. The petition was approved.',
                   'B filed a petition. The petition was withdrawn before a decision.',
                   'C requested petition information but did not file a petition.',
                   'D filed a petition. The petition was denied.')
        for q in ('Of the petitions that were filed, how many were approved?',
                  'Among petitions filed how many were denied?'):
            for cases in (rows,rows[::-1]):
                selected,groups=proof(q,cases)
                self.assertEqual({'A','B','D'},{cases[i].value[0] for i in selected['1']})
                self.assertTrue(groups[0][0].endswith('1 of 3'))

    def test_different_objects_and_ambiguous_reversals_do_not_bind(self):
        q='Out of the requests that were filed, how many were denied?'
        rows=facts('A filed a request. The request was denied.',
                   'B filed a request. The request was approved. The request was denied.')
        self.assertIsNone(proof(q,rows))
        self.assertIsNone(proof(q,facts(rows[0].value,'B filed a request. The entry was withdrawn.')))
        self.assertIsNone(proof(q,facts(rows[0].value,'B filed a request. The request was denied in error.')))
        self.assertIsNone(proof(q.replace('were denied','invoices were denied'),rows))

    def test_receipt_alone_does_not_imply_a_return(self):
        rows=facts('A received a device. The device was returned.',
                   'B received a device. The device was not returned.',
                   'C received a device.')
        selected,groups=proof('Which devices were returned?',rows)
        self.assertEqual({'1':[0]},selected)
        self.assertTrue(groups[0][0].endswith('1'))
