"""Source separation and failure controls, using authored fixtures only."""
import base64
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from clinical_core.agere.clinical import ask_context, evidence_contract
from clinical_core.agere.onboarding.workspace import Workspace
from clinical_core.agere.tiered import fhir_request as compiler, fhir_note_support, store

visit=compiler.visit
Record=compiler.ed.Record


class RequestPlanTests(unittest.TestCase):
    def test_order_and_performance_are_independent(self):
        question='Which antibiotic was prescribed and which antibiotic was given? Cite the prescription and MAR.'
        self.assertEqual([n.authority for n in compiler.plan(question)],['MedicationRequest','MedicationAdministration'])

    def test_leaves_other_scopes_and_exact_resource_routes_alone(self):
        for q in ['How many patients across the population had A1c and a prescription?',
                  'Read Observation/one and my signed note. Cite the lab and note.',
                  'Which visit was the latest with creatinine and a prescription?',
                  'Give an ED timeline and a CT report. Cite the report and MAR.']:
            self.assertFalse(compiler.plan(q))

    def test_note_as_a_verb_does_not_force_a_second_source(self):
        self.assertFalse(compiler.plan('What was the ECG rate, and did it note any change? Cite the final report.'))

    def test_administration_needs_all_fields_on_each_record(self):
        needs=compiler.plan('What did CT show? Which antibiotics were given and at what doses and routes? Cite both administrations.')
        admin=next(n for n in needs if n.kind=='administration')
        self.assertEqual(admin.count,2)
        sources=[dict(source_id=ref,field=f,excerpt='value') for ref in ('a','b')
                 for f in ['source_fhir_status','dose','dose_unit','route']]
        self.assertFalse(compiler.uncovered(admin,sources))
        self.assertEqual(compiler.uncovered(admin,sources[:-1]),['route'])

    def test_pulse_cannot_be_proved_by_a_blood_pressure(self):
        vitals={f'blood_pressure_{name}':dict(field='value',value=value,id='Observation/pressure',
                                              status='final',unit='mm[Hg]') for name,value in [('systolic',119),('diastolic',76)]}
        row=Record('v','vitals','2037-01-01',dict(source_vital_observations=vitals))
        needs=compiler.plan('What were BP and pulse? Cite the vitals and note.')
        result=visit.Visit('question','p',{})
        compiler._read(result,next(n for n in needs if n.concept=='pulse'),row,[row])
        self.assertFalse(result.sources)

    def test_recheck_does_not_choose_arbitrarily(self):
        rows=[Record(str(i),'vitals','2037-01-01',dict(event_time=f'2037-01-01T15:0{i}:00Z',
            source_vital_observations={'heart_rate':dict(field='value',value=75+i,id='Observation/'+str(i),
                                                         status='final')})) for i in range(3)]
        result=visit.Visit('question','p',{})
        visit.vitals(result,'triage pulse and repeat',rows)
        self.assertTrue(result.unmet)
        self.assertEqual(len(result.sources),1)

    def test_handoff_excludes_late_result(self):
        def point(key,stream,minute):
            return Record(key,stream,'2037-01-01',dict(name='Nursing handoff',source_fhir_status='final',
                event_time='2037-01-01T12:00:00Z',recorded_time=f'2037-01-01T12:{minute}:00Z'))
        rows=[point('note','notes','00'),point('early','labs','00'),point('late','labs','04')]
        self.assertEqual(compiler._as_of_handoff('at the 12:00 handoff',rows),rows[:2])
        self.assertFalse(compiler._as_of_handoff('12:15 handoff',rows))

    def test_cannot_mix_encounters_or_systems(self):
        def point(id,encounter,system,status='final'):
            return Record(id,'labs','2037-01-01',dict(encounter_id=encounter,source_system=system,result_status=status))
        rows=[point('same','x','a'),point('other','x','b'),point('other2','y','a'),point('bad','x','a','entered-in-error')]
        self.assertEqual(compiler._linked(rows,rows[0]),rows[:1])

    def test_ingredient_without_strength_asks_for_clarification(self):
        orders=[Record(str(i),'medication_orders','2037-01-01',dict(order_class='order',
                medication_name=f'Insulin aspart U-{i} pen',order_status='active',prescription_id=f'fhir:rx:{i}'))
                for i in (100,200)]
        result=visit.Visit('question','p',{})
        visit.medication_orders(result,'aspart dose',orders)
        self.assertTrue(result.unmet)
        self.assertFalse(result.sources)

    def test_history_does_not_substitute_for_post_treatment_course(self):
        text='History\nVoided twice before arrival.\n\nCourse\nAfter hydration, ate breakfast.\n\nAdvice\nReport decreased urine output.'
        self.assertEqual(visit.scoped_sentences(text,'Did they void after hydration?'),['After hydration, ate breakfast.'])
        self.assertEqual(visit.scoped_sentences(text,'Did they void after surgery?'),[])

    def test_unrouted_third_clause_cannot_silently_disappear(self):
        needs=compiler.plan('What was my sodium? Which drugs were prescribed? Who paid the balance? Cite the lab and prescription.')
        self.assertEqual(needs[-1].kind,'unassigned')
        self.assertIn('paid the balance',needs[-1].request)

    def test_comparison_requires_the_requested_period_and_two_readings(self):
        q='What was sodium compared with June? Cite the lab and visit note.'
        note=next(n for n in compiler.plan(q) if n.kind=='note')
        def missing(text):
            return compiler.uncovered(note,[dict(source_id='DocumentReference/n',excerpt=text)])
        self.assertIn('comparison',missing('Sodium today 141 (139 in March).'))
        self.assertIn('comparison',missing('Sodium 139.5 in June.'))
        self.assertFalse(missing('Sodium today 141 (139 in June).'))

    def test_requester_is_not_the_object_of_a_request(self):
        needs=compiler.plan('Which records were needed? When should I return? Cite the note.')
        def missing(text):
            return compiler.uncovered(needs[0],[dict(source_id='DocumentReference/n',
                excerpt=text+' Follow up in 6 days.')])
        self.assertIn('documents requested',missing('Consult requested by the clinic.'))
        self.assertNotIn('documents requested',missing('Obtain the prior rhythm tracings and outside reports.'))
        self.assertNotIn('documents requested',missing('Outside studies were requested.'))

    def test_timing_and_urgent_return_are_distinct(self):
        needs=compiler.plan('What records were needed? How soon should we review them? What warrants a sooner visit? Cite the note.')
        self.assertEqual(len(needs),1)
        self.assertEqual(compiler.uncovered(needs[0],[dict(source_id='DocumentReference/x',
            excerpt='Obtain outside records. Review in three months.')]),['early review triggers'])

    @patch.object(fhir_note_support,'review')
    def test_system_one_cannot_approve_whole_answer(self,review):
        review.side_effect=[dict(label=l,decided_by='local_student',steps=[],authority='passage_ranking_only')
                            for l in ('unrelated','aligned')]
        selected,trace=fhir_note_support.rank('which',['old','relevant'],None)
        self.assertEqual(selected,['relevant'])
        self.assertEqual(trace['authority'],'passage_ranking_only')
        self.assertIsNone(trace['label'])

    @patch.dict('os.environ',{'AGERE_TIERED_LOCAL':'off','AGERE_MEDGEMMA_CLINICAL_READING':'off'})
    def test_missing_lab_dropped_checklist_and_substituted_citation_fail_closed(self):
        day='2038-05-03'
        patient={'reference':'Patient/example'}
        encounter={'reference':'Encounter/clinic'}
        note='Plan\nCall for worsening symptoms.'
        entries=[
            dict(resourceType='Patient',id='example',name=[{'text':'Synthetic Example'}],active=True,birthDate='1975-01-01'),
            dict(resourceType='Encounter',id='clinic',subject=patient,status='finished',period={'start':day+'T10:00:00Z'},
                 **{'class':{'code':'AMB'}}),
            dict(resourceType='DocumentReference',id='clinic-plan',subject=patient,status='current',date=day+'T16:00:00Z',
                 context={'encounter':[encounter]},description='Specialty visit note',
                 content=[{'attachment':{'contentType':'text/plain','data':base64.b64encode(note.encode()).decode()}}]),
            dict(resourceType='Observation',id='sodium',subject=patient,status='final',encounter=encounter,
                 issued=day+'T17:00:00Z',effectiveDateTime=day+'T15:00:00Z',category=[{'coding':[{'code':'laboratory'}]}],
                 code={'text':'Sodium','coding':[{'system':'http://loinc.org','code':'2951-2'}]},
                 valueQuantity={'value':138,'unit':'mmol/L'}),
        ]
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            src=root/'source'
            src.mkdir()
            (src/'bundle.json').write_text(json.dumps(dict(resourceType='Bundle',type='collection',
                                                       entry=[{'resource':row} for row in entries])))
            workspace=Workspace.create('FHIR scope',str(src),root=root/'workspaces',as_of=day)
            self.assertTrue(workspace.run(through='canonical')['verification'])
            override=store.DB_OVERRIDE.set(workspace.semantic_path)
            try:
                for mode in ('intact','missing','dropped','changed'):
                    with self.subTest(mode=mode):
                        lab='sodium and potassium' if mode=='missing' else 'sodium'
                        q=f'What was the {lab} result, and when should I call? Cite the lab and note.'
                        with ask_context.request(None,q) as state:
                            result=compiler.answer(q)
                            self.assertIsNotNone(result)
                            if mode=='dropped':
                                state['observations']=[e for e in state['observations']
                                    if not (e['kind']=='evidence_checklist' and e['evidence']['operation']==compiler.OP)]
                            if mode=='changed':
                                result['record_citations']['sources'][0]['source_id']='Observation/unrelated'
                            final=evidence_contract.protect(result,state,database=workspace.semantic_path)
                            self.assertEqual(final['evidence_contract']['completion_status'],
                                             'verified' if mode=='intact' else 'partial',final.get('release_decision'))
                            if mode=='missing':
                                self.assertIn('138',final['answer']['headline'])
                                self.assertTrue(final['answer']['missing'])
            finally:
                store.DB_OVERRIDE.reset(override)


if __name__=='__main__':
    unittest.main()
