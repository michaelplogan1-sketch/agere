from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from clinical_core.agere.tiered import local_evidence as local, encounter_parts as ep
from clinical_core.agere.tiered import fhir_workflow as wf, fhir_ed_episode as ed
from clinical_core.agere.clinical import system_one_source as student


def candidate(kind,label,value,ref='test',event='2030-05-02T13:40:00Z'):
    body=dict(source_fhir_event_time=event,source_fhir_status='final',text=value)
    row=ed.Record(ref,'notes','2030-05-02',body)
    return ep.Candidate(kind,row,value,[(row,'text',value,ep.AUTHORITY[kind]+'/'+ref)],label)


class SelectionTests(unittest.TestCase):
    def test_ranker_qualification_and_disabled_student(self):
        spec=student.model()
        self.assertEqual(spec['qualification']['folds'],5)
        self.assertGreater(spec['qualification']['top_record'],spec['qualification']['lexical'])
        rows=[candidate('note','provider note','not given','n'),
              candidate('lab','Magnesium','1.0','m')]
        q='What was the magnesium result?'
        with patch.dict('os.environ',AGERE_SYSTEM_ONE_STUDENT='on'):
            scores=student.scores(q,'lab and note',rows)
            self.assertGreater(scores['Observation/m'],scores['DocumentReference/n'])
        with patch.dict('os.environ',AGERE_SYSTEM_ONE_STUDENT='off'):
            self.assertFalse(student.scores(q,'lab and note',rows))

    def test_duplicate_spans_do_not_raise_source_score(self):
        note=candidate('note','procedure note','Text one.')
        self.assertEqual(student.scores('Which repair?', 'procedure note',[note]),
                         student.scores('Which repair?', 'procedure note',[note,note]))

    def test_invalid_model_ids_are_never_accepted(self):
        for bad in ([0],[True],[-1],[2],['1'],[1,2],[],list(range(1,11))):
            self.assertEqual(local.decode({'A':bad},'A',[100]),{})
        self.assertEqual(local.decode({'A':[2,1,1]},'A',[4,9]),{'A':[9,4]})
        self.assertEqual(local.decode({'A':[1],'B':[1]},'A',[4]),{})

    def test_independent_votes_are_required(self):
        rows=[candidate('lab','Sodium','Sodium 139','r1'),candidate('lab','Sodium','Sodium 136','r2')]
        q={'0':'Which sodium result?'}
        scores={'0':{'Observation/r1':.94,'Observation/r2':.94}}
        for opinions in [({'0':[0]},{'0':[1]}),({'0':[1]},{}), ({}, {})]:
            with patch.object(local,'proposals',return_value=(opinions,scores)),patch.object(local,'enabled',return_value=True):
                self.assertEqual(local.choose(q,rows,'lab',{'lab'},[]),{})

    def test_reject_partial_agreement_about_a_list(self):
        rows=[candidate('lab','Magnesium','Magnesium 2.2','a'),candidate('lab','Phosphate','Phosphate 3.5','b')]
        with patch.object(local,'proposals',return_value=([{'0':[0]},{'0':[0,1]}],{'0':{'Observation/a':.96}})),patch.object(local,'enabled',return_value=True):
            self.assertFalse(local.choose({'0':'What were magnesium and phosphate?'},rows,'labs',{'lab'},[]))

    def test_prescription_cannot_establish_administration(self):
        c=candidate('prescription','Aspirin','Take once')
        self.assertFalse(local.admissible(c,'administration',None))

    def test_role_boundaries(self):
        a=candidate('note','provider note','Follow up in one week')
        b=candidate('note','discharge instructions','Follow up in one week')
        self.assertFalse(local.admissible(a,'note','discharge instructions'))
        self.assertTrue(local.admissible(b,'note','discharge instructions'))
        self.assertFalse(local.admissible(a,'note','consult'))
        self.assertEqual(ep.note_role(ed.Record('n','notes','2030-05-03',dict(note_type='34111-5',text='What you have\nAllergic rash'))),'discharge instructions')

    def test_distinct_source_requirements_survive_local_selection(self):
        local_rows={'0':[0],'1':[0]}
        row=candidate('note','discharge instructions','Call tomorrow')
        local.enforce_roles(local_rows,{0:[],1:[]},[row],{'note'},'provider note and discharge instructions',
                            ['What did my provider note say?', 'What did discharge instructions say?'])
        self.assertNotIn('0',local_rows)

    def test_non_matching_vaccine_is_not_added(self):
        items=[candidate('immunization',name,'completed',name) for name in ['HPV','measles','Influenza vaccine']]
        picked={0:[]}
        local.bind_structured(['Were HPV and measles vaccines given?'],items,{'immunization'},picked,[])
        self.assertEqual(picked[0],[0,1])

    def test_duplicate_time_cannot_prove_trend(self):
        rows=[candidate('lab','Potassium','4.7','one'),candidate('lab','Potassium','4.5','two')]
        picked={0:[]}
        local.bind_structured(['How did potassium change between the two draws?'],rows,{'lab'},picked,[])
        self.assertFalse(picked[0])

    def test_only_reviewed_source_combinations_can_narrow_a_projection(self):
        with patch.object(wf,'eligible',return_value=True):
            self.assertEqual(wf.projection({'lab','administration'},Path('.')),('administration','lab'))
            self.assertEqual(wf.projection({'lab','administration','note'},Path('.')),('compound',))
        with patch.object(wf,'eligible',return_value=False):
            self.assertEqual(wf.projection({'lab','administration'},Path('.')),('compound',))

    def test_rebound_plan_contains_no_prior_identity(self):
        sig=('lab','report')
        first,_=wf.compile_read(sig,'person1')
        second,_=wf.compile_read(sig,'person2')
        self.assertEqual(first.sql,second.sql)
        self.assertNotIn('person1',second.sql)
        self.assertEqual(second.params,{'patient':'person2'})

    def test_failed_selector_cannot_create_a_bottle(self):
        data=dict(answer={'status':'partial'},evidence_contract={'completion_status':'partial'},
                  planner_receipt={'fhir_retrieval':{'id':None,'kinds':['compound']}})
        with patch.object(wf,'eligible',return_value=True),patch.object(wf.bottles,'Bottles') as book:
            wf.after_release(data,Path('.'))
            book.assert_not_called()

    def test_conjunction_is_not_an_order_identifier(self):
        rows=[candidate('service',name,'active',name) for name in
              ('Folate','Magnesium','Calcium and Phosphorus')]
        picked={0:[]}
        local.bind_structured(['Were folate and magnesium ordered?'],rows,{'service'},picked,[])
        self.assertEqual(picked[0],[0,1])

    def test_same_note_cannot_reverse_order_timing(self):
        self.assertTrue(local._same_qualifier('CBC (before next visit)', 'Which panel before the next visit?'))
        self.assertFalse(local._same_qualifier('CBC (after next visit)', 'Which panel before the next visit?'))

    def test_one_order_in_a_list_is_bound_to_its_own_clause(self):
        rows=[candidate('service',name,'active',name) for name in ('Basic metabolic panel','Triglycerides')]
        rows.append(candidate('note','consult','Orders: Basic metabolic panel (within one week); Triglycerides (before next visit).'))
        picked={0:[2]}
        local.complete_links(['Which lab was requested before the next visit?'],rows,picked,{'note','service'})
        self.assertEqual(picked,{0:[2,1]})

    def test_ranking_trainer_rejects_unreviewed_or_incomplete_targets(self):
        for bad in ({'reviewed':False,'complete':True},{'reviewed':True,'complete':False}):
            with self.assertRaises(ValueError):
                student.fit_reviewed([bad])

    def test_ranking_trainer_rejects_an_absent_reference(self):
        with self.assertRaises(ValueError):
            student.fit_reviewed([dict(subject='case',reviewed=True,complete=True,
                candidates=[candidate('lab','Serum calcium','8.9')],reference_set={'Observation/not-here'})])
