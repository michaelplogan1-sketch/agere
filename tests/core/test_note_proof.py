"""These are changes to evidence with a fixed intent. No benchmark text or model keys."""
from contextlib import closing
from itertools import permutations
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from clinical_core.agere.tiered import encounter_parts as ep, fhir_workflow, note_proof as proof
from clinical_core.agere.clinical import request_guard


def note(text,kind='34111-5',key='a',status='signed'):
    return proof.ed.Record(key,'notes','2033-04-05',
        dict(note_status=status,note_type=kind,text=text,source_table='notes',source_system='fhir:test',
             encounter_id='visit',source_document_id='DocumentReference/'+key))


def request(text):
    parts=request_guard.parts(text)
    return proof.compile_parts(parts,' '.join(ep.citation_hint(text)))


class SectionTests(TestCase):
    def test_permutation_and_removal_of_problem_blocks(self):
        # Changing a sibling section cannot change the selected instruction.
        for condition,other in [('elbow pain','shoulder pain'),('rhinitis','eczema'),('insomnia','vertigo')]:
            spec,=request(f'Which interventions were recommended for {condition}? Cite the clinic note.')
            self.assertEqual(spec.relation,'problem_action')
            for prefix in ('{}.', '{})', '#{}'):
                for blocks in permutations([(condition,'Start alpha.'),(other,'Start beta.'),('allergies','Avoid gamma.')]):
                    for replacement in ('Start alpha.','Continue delta.',''):
                        text='\n'.join(f'{prefix.format(i)} {title}\n{body}' for i,(title,body) in enumerate(blocks,1))
                        text=text.replace('Start alpha.',replacement)
                        self.assertEqual(list(proof.matches(spec,text)),[replacement] if replacement else [])
                        self.assertTrue(proof.issues(spec,[(note(text),'Start beta.')]))

    def test_heading_not_borrowed_after_other_section(self):
        spec,=request('What activity was recommended for shoulder pain? Cite the note.')
        for next_title in ('Follow-up','Plan for insomnia:', '2. Weight', 'Family history:'):
            text='1. Shoulder pain\n'+next_title+'\nContinue jogging.'
            self.assertFalse(list(proof.matches(spec,text)))

    def test_medication_event_must_be_observed_history(self):
        for agent in ('alpha','beta','gamma'):
            spec,=request(f'How frequently was she taking {agent}? Cite the visit note.')
            self.assertEqual(spec.relation,'reported_use')
            actual=f'Takes {agent} once weekly.'
            for distractor in ('Take {name} twice daily.', 'Use {name} every day.', 'Will be taking {name} once weekly.',
                               'Takes something daily; {name} as needed.', 'Not taking {name} daily.',
                               'Uses {name} and takes something weekly.', 'Prescribed {name} daily.'):
                wrong=distractor.format(name=agent)
                self.assertFalse(list(proof.matches(spec,wrong)))
                for text in (actual+'\n'+wrong,wrong+'\n'+actual):
                    self.assertEqual(list(proof.matches(spec,text)),[actual])
            self.assertFalse(list(proof.matches(spec,'Medications\n'+actual)))
            self.assertTrue(proof.issues(spec,[(note(actual+'\nTakes '+agent+' nightly.'),actual)]))
        self.assertFalse(request('How often should she take alpha? Cite the prescription.')[0].active)

    def test_site_has_to_belong_to_the_procedure(self):
        for target in ['thumb','finger','ear','forearm']:
            spec,=request(f'Which portion of which {target} was repaired? Cite the procedure note.')
            self.assertEqual(spec.subject,target)
            for side in ('left','right'):
                full=f'Repair of the distal {side} {target}.'
                self.assertEqual(list(proof.matches(spec,full)),[full])
                for text in [full.replace('distal ',''),full.replace(side+' ',''),full.replace(target,'other'),
                             'Planned '+full, 'No '+full, 'Other '+side+' finding. Repair of distal '+target+'.']:
                    self.assertFalse(list(proof.matches(spec,text)))
            self.assertFalse(list(proof.witnesses(spec,[note(full)])))
            self.assertFalse(list(proof.witnesses(spec,[note(full,'28570-0',status='entered-in-error')])))

    def test_dimension_and_duration_do_not_substitute(self):
        spec,=request('How long was the incision in the procedure note?')
        self.assertEqual(spec.relation,'dimension')
        self.assertFalse(list(proof.matches(spec,'Incision healing after 3 weeks.')))
        self.assertEqual(list(proof.matches(spec,'Incision length 8 mm.')),['Incision length 8 mm.'])
        self.assertFalse(proof.asks_dimension('How long until the incision heals?'))

    def test_two_roles_are_not_exchangeable(self):
        specs=request('What did the doctor diagnose and how long was I supposed to wear the brace at night? Cite the provider note and discharge instructions.')
        self.assertEqual([s.role for s in specs],['provider note','discharge instructions'])
        text='Impression: example. Wear the brace at night for six days.'
        a,b=note(text),note(text,'69730-0','b')
        for s,right,wrong in [(specs[0],a,b),(specs[1],b,a)]:
            self.assertEqual([n for n,_ in proof.witnesses(s,[wrong,right])],[right])
            self.assertEqual(list(proof.witnesses(s,[wrong])),[])
        self.assertFalse(list(proof.matches(specs[1],'Wear the brace for six days.')))
        self.assertFalse(list(proof.matches(specs[1],'Wear the boot at night for six days.')))

    def test_a_date_of_administration_is_not_a_request_for_aftercare(self):
        a,b=request('When did the patient get medication in the ED and when was she told to return? Cite the administration and discharge instructions.')
        self.assertFalse(a.active)
        self.assertEqual(b.role,'discharge instructions')

    def test_bind_return_date_to_the_named_service_only(self):
        for specialty in ('cardiology','oncology','physical therapy'):
            spec,=request(f'When should I see {specialty} for a review? Cite the discharge instructions.')
            self.assertEqual(spec.subject,specialty)
            other='Return in a month. Take a tablet every day for five days.'
            distractor=f'See {specialty} if symptoms worsen in two weeks.'
            prior=f'Last seen by {specialty} two months ago.'
            for cadence in ['in eight days','tomorrow','within 4 weeks']:
                correct=f'See {specialty} {cadence}.'
                for row in [other,distractor,prior]:
                    self.assertEqual(list(proof.matches(spec,row+' '+correct)),[correct])
                    self.assertFalse(list(proof.matches(spec,row)))

    def test_two_services_do_not_share_a_date(self):
        spec,=request('When should I see neurology? Cite the discharge instructions.')
        self.assertFalse(proof.return_interval(spec,'See neurology; see the surgeon in 3 weeks.'))
        self.assertTrue(proof.return_interval(spec,'See your neurologist within two weeks.'))
        self.assertFalse(proof.return_interval(spec,'See a neurologist in 2 days if symptoms persist.'))
        conditional,=request('When should I see neurology if symptoms persist? Cite the discharge instructions.')
        self.assertTrue(proof.return_interval(conditional,'See a neurologist in 2 days if symptoms persist.'))
        self.assertFalse(proof.return_interval(conditional,'See a neurologist in 2 days.'))

    def test_conflicting_return_instructions_require_clarification(self):
        spec,=request('When did they want me back? Cite the clinic note.')
        span='Follow up in 10 days.'
        self.assertFalse(proof.issues(spec,[(note(span),span)]))
        self.assertTrue(proof.issues(spec,[(note(span+' Return in 4 weeks.'),span)]))

    def test_single_and_compound_have_same_obligation(self):
        q='How often did they use alpha? Cite the note.'
        self.assertEqual(len(ep.requests(q)),1)
        self.assertEqual(request(q)[0],request(q+' When did they return?')[0])
        self.assertEqual(ep.requests('What was the last creatinine?'),[])


class ReleaseTests(TestCase):
    def setUp(self):
        self.temp=TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'semantic.sqlite3'
        self.scope={'patient':'p','encounter':'visit'}
        self.answer='Uses alpha once daily.'
        self.other='Use alpha every eight hours.'
        self.q='How often was alpha used?'
        self.spec=proof.Requirement(relation='reported_use',subject='alpha')
        self.n=note(self.answer+'\n'+self.other)
        self.citation=dict(number=1,record_id='a',source_id=self.n.ref,field='text',excerpt=self.answer)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('CREATE TABLE record(record_id,patient_id,stream,event_date,payload)')
            db.execute('INSERT INTO record VALUES(?,?,?,?,?)',('a','p','notes',self.n.day,json.dumps(self.n.body)))
            db.commit()

    def test_real_id_and_wrong_excerpt_or_scope_cannot_pass(self):
        self.assertFalse(proof.verify(self.path,self.scope,[self.citation],self.spec))
        for changes in [dict(excerpt=self.other),dict(excerpt='Uses alpha twice daily.'),dict(field='title'),
                        dict(source_id='DocumentReference/b'),dict(record_id='b')]:
            self.assertTrue(proof.verify(self.path,self.scope,[dict(self.citation,**changes)],self.spec))
        for field in self.scope:
            self.assertTrue(proof.verify(self.path,dict(self.scope,**{field:'different'}),[self.citation],self.spec))

    def test_structured_field_not_just_a_row_id(self):
        with closing(sqlite3.connect(self.path)) as db:
            body=dict(encounter_id='visit',source_system='fhir:test',source_table='labs',name='sample',
                      source_fhir_status='final',value=17,source_observation_id='Observation/x')
            db.execute('INSERT INTO record VALUES(?,?,?,?,?)',('x','p','labs',self.n.day,json.dumps(body)))
            db.commit()
        src=dict(record_id='x',field='value',source_id='Observation/x',excerpt='17')
        self.assertFalse(proof.verify(self.path,self.scope,[src],proof.Requirement()))
        self.assertTrue(proof.verify(self.path,self.scope,[dict(src,excerpt='18')],proof.Requirement()))
        self.assertTrue(proof.verify(self.path,self.scope,[src],self.spec))

    def test_mutating_original_breaks_release_even_if_receipt_unchanged(self):
        q='How often did she use alpha? Cite the note.'
        specs=request(q)
        expected=dict(operation=ep.OP,scope=self.scope,parts=request_guard.parts(q),note_requirements=proof.describe(specs))
        row=dict(part=0,resource_type='DocumentReference',citation_numbers=[1],note_requirement=specs[0].describe())
        receipt=dict(source_findings={ep.OP:dict(items=[row])})
        packet=dict(record_citations=dict(sources=[self.citation],findings=[dict(citations=[1],finding='“'+self.answer+'”')]))
        def check():return proof.release(q,expected,receipt,packet,self.path)
        self.assertFalse(check())
        row['note_requirement']={}
        self.assertTrue(check())
        row['note_requirement']=specs[0].describe()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('UPDATE record SET payload=?',(json.dumps(note(self.other).body),))
            db.commit()
        self.assertTrue(check())

    def test_deny_recipe_on_missing_proof_or_model_proposal(self):
        contract=dict(completion_status='verified',source_findings={ep.OP:dict(scope=self.scope,items=[
            dict(id='note_0',part=0,status='resolved')])})
        for status,review in [(None,False),(False,False),(True,True)]:
            if status is not None:contract['note_evidence_review']=dict(passed=status)
            data=dict(answer=dict(status='answered'),evidence_contract=contract,planner_receipt=dict(
                selection_requires_review=review,fhir_retrieval=dict(kinds=['compound'],id=None)))
            with patch.object(fhir_workflow,'eligible',return_value=True),patch.object(fhir_workflow.bottles,'Bottles') as book:
                fhir_workflow.after_release(data,self.path.parent)
                book.assert_not_called()
