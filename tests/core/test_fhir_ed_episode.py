import base64
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from clinical_core.agere.onboarding.workspace import Workspace
from clinical_core.agere.tiered import fhir_ed_episode, recipes, store


class FhirEdEpisodeTests(unittest.TestCase):
    def test_growth_plate_question_cites_original_physeal_finding(self):
        report_text = 'Findings\nAlignment is maintained. No physeal extension.\n\nImpression\nDistal radial torus fracture.'
        anchor = fhir_ed_episode.Record('event','encounters','2038-05-03',{
            'source_fhir_reference':'Encounter/ed-fixture','source_fhir_status':'in-progress','encounter_id':'ed-fixture'})
        report = fhir_ed_episode.Record('report','diagnostic_test_reports','2038-05-03',{
            'source_fhir_reference':'DiagnosticReport/wrist','name':'Wrist radiographs','source_fhir_status':'final',
            'source_fhir_issued_time':'2038-05-03T17:39:00Z','conclusion':report_text})
        episode = fhir_ed_episode.Episode('Did the ED wrist radiograph show a fracture into the growth plate?',
                                           'test-chart',anchor,[report],set())
        episode.imaging()
        self.assertIn('No physeal extension.', ' '.join(episode.lines))
        self.assertTrue(any(c['source_id']=='DiagnosticReport/wrist' and c['field']=='conclusion'
                            and c['excerpt']=='No physeal extension.' for c in episode.citations))

    def test_relates_original_records_without_ids_and_excludes_other_visits_and_later_doses(self):
        day = '2038-05-03'
        earlier = '2038-05-01'
        subject = {'reference': 'Patient/ed-fixture'}

        def resource(kind, identifier, **fields):
            return {'resourceType':kind, 'id':identifier, 'subject':subject, **fields}

        def encounter(identifier, date):
            return resource('Encounter',identifier,status='finished',
                            period={'start':f'{date}T10:30:00Z'},
                            hospitalization={'dischargeDisposition':{'text':'Admitted to Hospital Medicine'}},
                            **{'class':{'code':'EMER'}})

        current, previous = ({'reference':f'Encounter/{name}'} for name in ('visit-x','visit-y'))
        note = resource('DocumentReference','note-k',status='current',date=f'{day}T11:05:00Z',
                        context={'encounter':[current]},description='ED Provider Note',
                        content=[{'attachment':{'contentType':'text/plain','data':base64.b64encode(
                            b'ED plan\nGive ceftriaxone now, with no dose administered yet.').decode()}}])
        dose = resource('MedicationAdministration','MAR-z',status='completed',context=current,
                        medicationCodeableConcept={'text':'Ceftriaxone'},effectiveDateTime=f'{day}T11:15:00Z',
                        dosage={'dose':{'value':1,'unit':'g'},'route':{'coding':[{'display':'Intravenous'}]}})
        chemistry = resource('Observation','ua-r',status='final',encounter=current,issued=f'{day}T10:59:00Z',
                             category=[{'coding':[{'code':'laboratory'}]}], code={'text':'Urine nitrite'},
                             valueCodeableConcept={'text':'Positive'})
        pending = resource('ServiceRequest','culture-n',status='active',intent='order',encounter=current,
                           category=[{'text':'Laboratory'}],code={'text':'Blood culture'})
        unrelated = resource('DiagnosticReport','culture-m',status='final',encounter=previous,issued=f'{earlier}T10:59:00Z',
                             basedOn=[{'reference':'ServiceRequest/culture-n'}],code={'text':'Blood culture'})
        admission = resource('ServiceRequest','admit-j',status='completed',intent='order',encounter=current,
                             category=[{'text':'Admission order'}],code={'text':'Admit to Hospital Medicine'})

        with TemporaryDirectory() as directory:
            root = Path(directory)
            export = root/'export'
            export.mkdir()
            patient = {'resourceType':'Patient','id':'ed-fixture','active':True,'name':[{'text':'ED Test Patient'}],'birthDate':'1980-08-12'}
            rows = (patient,encounter('visit-x',day),encounter('visit-y',earlier),note,dose,chemistry,pending,unrelated,admission)
            (export/'bundle.json').write_text(json.dumps({'resourceType':'Bundle','type':'collection',
                                                         'entry':[{'resource':row} for row in rows]}))
            workspace = Workspace.create('ED transfer',str(export),root=root/'workspaces',as_of=day)
            self.assertTrue(workspace.run(through='canonical')['verification'])
            database = workspace.semantic_path
            with sqlite3.connect(database) as db:
                patient_id, = db.execute('SELECT patient_id FROM patient').fetchone()

            override = store.DB_OVERRIDE.set(database)
            try:
                cases = [
                    (f'On {day} in the ED, what was the urine nitrite and was the blood culture final?',
                     ('Positive','order active','No final result'), {'Observation/ua-r','ServiceRequest/culture-n'}),
                    (f'On {day} in the ED, had ceftriaxone been given by the 11:05 physician note? Cite the point in the timeline.',
                     ('no completed administration','11:05 UTC'), {'DocumentReference/note-k'}),
                    (f'On {day} in the ED, which ceftriaxone dose was administered, by what route and at what time?',
                     ('1 g','Intravenous','11:15 UTC'), {'MedicationAdministration/MAR-z'}),
                    (f'On {day} where was the patient admitted from the ED? Cite the encounter and admission order.',
                     ('Admitted to Hospital Medicine','order is completed'), {'Encounter/visit-x','ServiceRequest/admit-j'}),
                ]
                for question, facts, refs in cases:
                    with self.subTest(question=question):
                        response = fhir_ed_episode.answer(question,patient_id)
                        self.assertEqual(response['answer']['status'],'answered')
                        self.assertEqual(response['new_paid_api_calls'],0)
                        self.assertEqual({row['source_id'] for row in response['record_citations']['sources']},refs)
                        for fact in facts:
                            self.assertIn(fact,response['answer']['headline'])
            finally:
                store.DB_OVERRIDE.reset(override)

    def test_filter_review_accepts_positional_parameters_without_guessing_bindings(self):
        sql = "SELECT status FROM orders WHERE status = ? AND name = 'Blood culture'"
        columns = lambda table: {'status','name'}
        self.assertEqual(list(recipes._literal_filters(sql,['active'],columns,False)),
                         [('orders','name','=','Blood culture')])
