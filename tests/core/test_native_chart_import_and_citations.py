import hashlib
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import zipfile

from clinical_core.agere.clinical import cost_telemetry, registered_discharge
from clinical_core.agere.onboarding.workspace import Workspace
from clinical_core.agere.pilot_exhibit import PilotExhibit
from clinical_core.agere.tiered import app, chart_citations, exact_note, latest_observations, original_chart_record, patient_source, store


class NativeChartImportAndCitationsTest(unittest.TestCase):
    def test_chart_source_choices_resume_after_reopening_with_exact_current_records(self):
        with TemporaryDirectory() as temporary:
            root=Path(temporary).resolve()
            delivery=root/'export'
            delivery.mkdir()
            patient={'resourceType':'Patient','id':'source-choice','active':True,
                     'name':[{'text':'Test Patient'}],'birthDate':'1980-01-02'}
            clock='2034-02-16T11:15:00Z'
            original={'resourceType':'Observation','id':'k-amended','status':'final',
                      'subject':{'reference':'Patient/source-choice'},'effectiveDateTime':clock,
                      'meta':{'versionId':'1','lastUpdated':clock},
                      'code':{'text':'Potassium','coding':[{'system':'http://loinc.org','code':'2823-3'}]},
                      'valueQuantity':{'value':6.7,'unit':'mmol/L'}}
            corrected={**original,'status':'corrected','meta':{'versionId':'2','lastUpdated':'2034-02-16T12:00:00Z'},
                       'valueQuantity':{'value':4.8,'unit':'mmol/L'}}
            repeat={**original,'id':'k-duplicate-clock','valueQuantity':{'value':5.3,'unit':'mmol/L'}}
            older={**original,'id':'k-older-year','effectiveDateTime':'2033-02-16T11:15:00Z',
                   'valueQuantity':{'value':4.1,'unit':'mmol/L'}}
            report={'resourceType':'DiagnosticReport','id':'xray-first','status':'preliminary',
                    'subject':original['subject'],'effectiveDateTime':clock,'code':{'text':'Chest radiograph'},
                    'conclusion':'Repeat views are recommended.'}
            other={**report,'id':'xray-second','status':'corrected','conclusion':'No pleural effusion.'}
            (delivery/'bundle.json').write_text(json.dumps({'resourceType':'Bundle','type':'collection','entry':[
                {'resource':row} for row in (patient,corrected,repeat,original,older,report,other)]}))
            workspace=Workspace.create('Chart source choices',str(delivery),root=root/'workspaces',
                                       as_of='2034-02-20',raw='none')
            self.assertTrue(workspace.run(through='canonical')['verification'])
            source=workspace.dir/'semantic.sqlite3'
            with sqlite3.connect(source) as db:
                for name in ('delivery_file','delivery_gap'):
                    db.execute(f'DROP TABLE IF EXISTS {name}')
                subject,=db.execute('SELECT patient_id FROM patient').fetchone()
            atlas=root/'atlas.json'
            atlas.write_text('{}')
            def asset(path):
                return {'file':str(path.relative_to(root)),'sha256':hashlib.sha256(path.read_bytes()).hexdigest()}
            manifest=root/'exhibit.json'
            manifest.write_text(json.dumps({'kind':'agere-synthetic-pilot/1','chart':asset(source),'atlas':asset(atlas)}))
            registry={str(source):{'patient':subject,'sha256':asset(source)['sha256']}}
            def open_chart():
                return PilotExhibit(manifest,runtime=root,registered_charts=registry)
            def choose(response, label):
                self.assertEqual(response['status'],'clarify')
                self.assertEqual(response['model_calls'],0)
                card=response['clarification']
                self.assertTrue(card['options_only'])
                self.assertEqual(len(card['options']),2)
                self.assertNotIn('6.7',json.dumps(card['options']))
                item,=(opt for opt in card['options'] if label in opt['label'])
                return {'conversation_id':card['conversation_id'],'clarification_id':card['id'],
                        'response':{'option_id':item['id']}}
            ledger=root/'provider.sqlite3'
            with sqlite3.connect(ledger) as db:
                db.execute('PRAGMA user_version=0')
            with (patch.dict(os.environ,{'AGERE_LEDGER_PATH':str(ledger)}),
                  patch.object(app,'_single',side_effect=AssertionError('No provider should be needed'))):
                first=open_chart().ask({'question':'What was my potassium on February 16? Cite the original observation.'})
                year=choose(first,'2034-02-16')
                duplicate=choose(open_chart().ask(year),'Observation/k-amended')
                self.assertEqual(year['conversation_id'],duplicate['conversation_id'])
                with self.assertRaises(ValueError):
                    open_chart().ask({**duplicate,'response':{'text':'Use any result'}})
                answer=open_chart().ask(duplicate)
                self.assertIn('4.8 mmol/L',answer['answer'])
                self.assertEqual(open_chart().ask(duplicate),answer)
                cited,=answer['record_citations']['sources']
                self.assertEqual((cited['source_id'],cited['excerpt']),('Observation/k-amended','4.8'))
                q='What was my chest X-ray impression on 2034-02-16? Cite the original report.'
                pick=choose(open_chart().ask({'question':q}),'DiagnosticReport/xray-second')
                answer=open_chart().ask(pick)
                self.assertEqual(answer['status'],'answered')
                sources=answer['record_citations']['sources']
                self.assertEqual({item['source_id'] for item in sources},{'DiagnosticReport/xray-second'})
                self.assertIn('No pleural effusion.',answer['answer'])
                self.assertEqual(answer['model_calls'],0)

    def test_turn_handoff_preserves_both_documented_and_unnamed_responsibility(self):
        question = ('In the original November 24, 2026 note DocumentReference/handoff, who was to coordinate '
                    'the turn, and when was the team asked to page? Cite the exact note.')
        page = 'Page for a sustained desaturation.'
        known = {'record_id': 'original', 'text': 'Bedside handoff\nRT and bedside RN to coordinate the turn. ' + page}
        answer = exact_note.original_turn_handoff(question, known)
        self.assertEqual([x['sources'][0]['quote'] for x in answer['findings']],
                         ['RT and bedside RN to coordinate the turn.', page])
        self.assertEqual(answer['missing'], [])

        unknown = {**known, 'text': 'Bedside handoff\nBefore the turn, confirm tube depth with RT. ' + page}
        answer = exact_note.original_turn_handoff(question, unknown)
        self.assertEqual([item['sources'][0]['quote'] for item in answer['findings']], [page])
        self.assertIn('does not name who coordinates', answer['missing'][0])

    def test_allocated_empty_cost_ledger_supports_a_zero_call_receipt(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / 'ledger.sqlite3'
            with sqlite3.connect(path) as db:
                db.execute('PRAGMA user_version=0')
            receipt = cost_telemetry.start('Exact source lookup', ledger_path=path).finish()
            self.assertTrue(receipt['accounting_complete'])
            self.assertEqual(receipt['api_calls'], 0)
            self.assertEqual(receipt['api_usd'], 0)
            with sqlite3.connect(path) as db:
                db.execute('CREATE TABLE unrelated (id TEXT)')
            receipt = cost_telemetry.start('Exact source lookup', ledger_path=path).finish()
            self.assertFalse(receipt['accounting_complete'])
            self.assertIsNone(receipt['api_usd'])

    def test_fhir_reports_administrations_and_links_survive_native_chart_import(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            delivery = root / 'delivery'
            delivery.mkdir()
            patient = {'resourceType': 'Patient', 'id': 'patient-a', 'name': [{'text': 'Test Patient'}],
                       'birthDate': '1980-01-02'}
            subject = {'reference': 'Patient/patient-a'}
            visit = {'reference': 'Encounter/visit'}
            clock = '2026-11-24T14:05:00.000Z'
            encounter = {'resourceType': 'Encounter', 'id': 'visit', 'subject': subject,
                         'status': 'in-progress', 'class': {'code': 'IMP'}, 'period': {'start': clock},
                         'basedOn': [{'reference': 'ServiceRequest/image-order'}]}
            order = {'resourceType': 'ServiceRequest', 'id': 'image-order', 'subject': subject, 'encounter': visit,
                     'status': 'completed', 'intent': 'order', 'authoredOn': clock, 'code': {'text': 'Chest radiograph'}}
            study = {'resourceType': 'ImagingStudy', 'id': 'image', 'subject': subject, 'encounter': visit,
                     'status': 'available', 'started': clock, 'basedOn': [{'reference': 'ServiceRequest/image-order'}]}
            report = {'resourceType': 'DiagnosticReport', 'id': 'report', 'subject': subject, 'encounter': visit,
                      'status': 'final', 'effectiveDateTime': clock, 'issued': '2026-11-24T14:17:00.000Z',
                      'code': {'text': 'Chest radiograph'}, 'conclusion': 'No pneumothorax.',
                      'basedOn': [{'reference': 'ServiceRequest/image-order'}],
                      'imagingStudy': [{'reference': 'ImagingStudy/image'}]}
            drug = {'text': 'Ceftriaxone'}
            prescription = {'resourceType': 'MedicationRequest', 'id': 'prescription', 'subject': subject, 'encounter': visit,
                            'status': 'active', 'intent': 'order', 'authoredOn': clock, 'medicationCodeableConcept': drug}
            administration = {'resourceType': 'MedicationAdministration', 'id': 'mar-a', 'subject': subject,
                              'context': visit, 'status': 'completed', 'effectiveDateTime': '2026-11-24T14:26:00.000Z',
                              'medicationCodeableConcept': drug, 'request': {'reference': 'MedicationRequest/prescription'}}
            specimen = {'resourceType': 'Specimen', 'id': 'sample', 'subject': subject, 'status': 'available',
                        'collection': {'collectedDateTime': clock}}
            immunization = {'resourceType': 'Immunization', 'id': 'immunization-a', 'patient': subject,
                            'status': 'completed', 'primarySource': False,
                            'occurrenceDateTime': '2018-05-14T15:00:00Z', 'vaccineCode': {'text': 'Tdap'}}
            source = delivery / 'bundle.json'
            source.write_text(json.dumps({'resourceType': 'Bundle', 'type': 'collection', 'entry': [
                {'resource': item} for item in (patient, encounter, order, study, report, prescription,
                                                administration, specimen, immunization)]}))
            workspace = Workspace.create('FHIR original chart records', str(delivery), root=root, as_of='2026-12-01')
            self.assertTrue(workspace.run(through='verify')['verification'])
            chart = workspace.dir / 'stack' / 'semantic.sqlite3'
            with sqlite3.connect(chart) as db:
                pid, = db.execute('SELECT patient_id FROM patient').fetchone()
                records = dict(db.execute("SELECT json_extract(payload,'$.source_fhir_reference'), record_id FROM record "
                                          "WHERE json_extract(payload,'$.source_fhir_reference') IS NOT NULL"))
                self.assertEqual(set(records), {'Encounter/visit', 'DiagnosticReport/report', 'MedicationAdministration/mar-a',
                                                'ImagingStudy/image', 'ServiceRequest/image-order', 'Specimen/sample',
                                                'Immunization/immunization-a'})
                edges = dict(db.execute('SELECT field,target_record_id FROM link WHERE record_id=?',
                                        (records['DiagnosticReport/report'],)))
                self.assertEqual(edges['based_on_record_ids'], records['ServiceRequest/image-order'])
                self.assertEqual(edges['imaging_study_record_ids'], records['ImagingStudy/image'])
                outgoing = db.execute('SELECT target_record_id FROM link WHERE record_id=? AND field=?',
                                      (records['Encounter/visit'], 'based_on_record_ids')).fetchone()
                self.assertEqual(outgoing, (records['ServiceRequest/image-order'],))
                rx, = db.execute("SELECT record_id FROM record WHERE stream='medication_orders'").fetchone()
                self.assertIn(('request_record_ids', rx), db.execute('SELECT field,target_record_id FROM link WHERE record_id=?',
                              (records['MedicationAdministration/mar-a'],)).fetchall())
            report_id = records['DiagnosticReport/report']
            _, citations, missing = chart_citations.bind(chart, pid, {'findings': [
                {'finding': 'The report says no pneumothorax.', 'sources': [
                    {'record_id': report_id, 'field': 'conclusion', 'quote': 'No pneumothorax.'}]}]},
                [{'columns': ['record_id'], 'rows': [[report_id]]}])
            self.assertEqual(citations[0]['source_id'], 'DiagnosticReport/report')
            self.assertEqual(missing, [])
            token = store.DB_OVERRIDE.set(chart)
            try:
                report_answer = original_chart_record.answer(
                    'What does the final November 24, 2026 chest radiograph DiagnosticReport/report say about '
                    'pneumothorax? Cite the exact original radiology report.', pid, [])
                administration_answer = original_chart_record.answer(
                    'On November 24, 2026 show the status and administration time for ceftriaxone from '
                    'MedicationAdministration/mar-a. Cite the original administration record.', pid, [])
                self.assertIsNone(original_chart_record.answer(
                    'What does DiagnosticReport/report say about pneumothorax? Cite the exact report.', 'different-patient', []))
                inventory = original_chart_record.answer('Does the received chart contain any immunization records? '
                    'Give the count and list their exact original dates if documented.', pid, [])
                self.assertEqual(inventory['new_paid_api_calls'], 0)
                self.assertIn('1 immunization record', inventory['answer']['headline'])
                self.assertIn('2018-05-14', inventory['answer']['headline'])
            finally:
                store.DB_OVERRIDE.reset(token)
            for answer, reference, excerpt in ((report_answer, 'DiagnosticReport/report', 'No pneumothorax.'),
                    (administration_answer, 'MedicationAdministration/mar-a', '2026-11-24T14:26:00.000Z')):
                self.assertIsNotNone(answer, reference)
                self.assertEqual(answer['new_paid_api_calls'], 0)
                sources = answer['record_citations']['sources']
                self.assertEqual({item['source_id'] for item in sources}, {reference})
                self.assertIn(excerpt, [item['excerpt'] for item in sources])

    def test_coordinated_note_topics_keep_each_original_finding(self):
        note={'record_id':'original','text':'Furosemide remains on the active list. An older duplicate bottle was set aside.'}
        question=('In the original June 12, 2023 note DocumentReference/pharm, what did the pharmacist record about the '
                  'active furosemide and the older duplicate bottle? Cite the exact note.')
        answer=exact_note.original_topic_findings(question,note)
        self.assertEqual([x['sources'][0]['quote'] for x in answer['findings']],
                         ['Furosemide remains on the active list.','An older duplicate bottle was set aside.'])
        self.assertIsNone(exact_note.original_topic_findings(question,{**note,'text':'Furosemide remains on the active list.'}))

    def test_portal_followup_preserves_numbered_plan_and_signed_followup(self):
        note={'record_id':'original','title':'Patient Portal Message Reply',
              'text':('Plan:\n1. Hypertension: Follow the pending ABPM result.\n'
                      '2. Anemia: Outpt w/u w/ PCP.\n\nFollow-up:\n'
                      'Call in one week. Signed 20:47.\n\nClinician signature')}
        question=('In original portal reply DocumentReference/example, what follow-up steps did the clinician document? '
                  'Cite the exact note.')
        answer=exact_note.portal_followup(question,note)
        self.assertEqual([x['sources'][0]['quote'] for x in answer['findings']],
                         ['1. Hypertension: Follow the pending ABPM result.','2. Anemia: Outpt w/u w/ PCP.','Call in one week.'])

    def test_sepsis_uses_the_condition_linked_to_the_dated_inpatient_encounter(self):
        question=('What sepsis diagnosis and ICD-10-CM code were recorded for my 2035-03-06 inpatient encounter? '
                  'Use the charted diagnosis and cite the exact condition record.')
        with TemporaryDirectory() as temporary:
            path=Path(temporary)/'semantic.sqlite3'
            with sqlite3.connect(path) as db:
                db.execute('CREATE TABLE encounter(encounter_id,patient_id,event_date,type_concept)')
                db.execute('CREATE TABLE record(record_id,patient_id,stream,event_date,payload)')
                db.executemany('INSERT INTO encounter VALUES (?,?,?,?)',[
                    ('index','p','2035-03-06','inpatient_admission'),
                    ('other','p','2035-03-06','primary_care_visit'),
                    ('unrelated','q','2035-03-06','inpatient_admission')])
                db.executemany('INSERT INTO record VALUES (?,?,?,?,?)',[
                    ('linked','p','conditions','2035-03-09',
                     json.dumps({'encounter_id':'index','description':'sepsis due to Escherichia coli','icd10':'A41.51'})),
                    ('unlinked','p','conditions','2035-03-06',
                     json.dumps({'encounter_id':'other','description':'sepsis','icd10':'A41.9'})),
                    ('different-patient','q','conditions','2035-03-06',
                     json.dumps({'encounter_id':'index','description':'sepsis','icd10':'A41.9'})),
                ])
            token=store.DB_OVERRIDE.set(path)
            try:
                answer=original_chart_record.inpatient_sepsis(question,'p',[])
                self.assertEqual(answer['answer']['sources'],['linked'])
                self.assertIn('A41.51',answer['answer']['headline'])
                self.assertNotIn('A41.9',answer['answer']['headline'])
                cites=answer['record_citations']['sources']
                self.assertEqual([(row['record_id'],row['field']) for row in cites],
                                 [('linked','description'),('linked','icd10')])
                self.assertIsNone(original_chart_record.inpatient_sepsis(question+' Should I take anything?','p',[]))
            finally:
                store.DB_OVERRIDE.reset(token)

    def test_complete_sentence_quote_skips_a_standalone_vital_value(self):
        question = 'Quote the last complete clinical sentence from the dated original note. Give the exact note citation.'
        note = {'record_id':'original-note','text':('Comfortable supine and walking. '
                'Lungs clear to auscultation with trace edema. Standing weight 91.2 kg.')}
        answer = exact_note.literal_sentence(question,note)
        source, = answer['findings'][0]['sources']
        self.assertEqual(source,{'record_id':'original-note','field':'text',
                                 'quote':'Lungs clear to auscultation with trace edema.'})
        note['text'] += ' His standing weight was 91.2 kg.'
        answer = exact_note.literal_sentence(question,note)
        self.assertEqual(answer['findings'][0]['sources'][0]['quote'],'His standing weight was 91.2 kg.')

    def test_explicit_observation_and_medication_order_preserve_record_scope(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary)/'semantic.sqlite3'
            with sqlite3.connect(path) as db:
                db.execute('CREATE TABLE record(record_id,patient_id,stream,event_date,payload)')
                db.executemany('INSERT INTO record VALUES (?,?,?,?,?)',[
                    ('own','p','labs','2026-01-02',json.dumps({'name':'Potassium','value':4.2,'unit':'mmol/L',
                                                            'source_observation_id':'Observation/first'})),
                    ('other','q','labs','2026-01-02',json.dumps({'name':'Potassium','value':5.1,'unit':'mmol/L',
                                                              'source_observation_id':'Observation/first'})),
                    ('AGR-000000000000000000000001','p','medication_orders','2026-01-02',
                     json.dumps({'medication_name':'Apixaban','status':'on-hold',
                                 'prescription_id':'fhir:fhir:order-one'})),
                    ('comm','p','labs','2026-01-02',json.dumps({'name':'consult log',
                        'value':'The clinic reported that the appointment was booked.',
                        'source_observation_id':'Observation/consult-log'})),
                    ('v1','p','notes','2026-01-02',json.dumps({'source_system':'fhir:fhir',
                        'source_document_id':'DocumentReference/one-v1','note_status':'superseded'})),
                    ('v2','p','notes','2026-01-02',json.dumps({'source_system':'fhir:fhir',
                        'source_document_id':'DocumentReference/one-v2','note_status':'signed'})),
                ])
            token=store.DB_OVERRIDE.set(path)
            try:
                lab=('For the dated Potassium result, what number and unit are actually recorded on 2026-01-02 '
                     'in Observation/first? Cite that exact observation.')
                response=original_chart_record.answer(lab,'p',[])
                self.assertIn('4.2 mmol/L',response['answer']['headline'])
                self.assertEqual(response['record_citations']['sources'][0]['record_id'],'own')
                self.assertIsNone(original_chart_record.answer(lab.replace('Potassium','Creatinine'),'p',[]))
                self.assertIsNone(original_chart_record.answer(lab.replace('2026-01-02','2026-01-03'),'p',[]))
                self.assertIsNone(original_chart_record.answer(lab+' Was this safe?','p',[]))
                order=('What was the charted order status for Apixaban on 2026-01-02 on order MedicationRequest/order-one? '
                       'Cite that specific original order and distinguish order status from taking the medicine.')
                response=original_chart_record.answer(order,'p',[])
                self.assertIn('on-hold',response['answer']['headline'])
                self.assertEqual(response['record_citations']['sources'][0]['source_id'],'MedicationRequest/order-one')
                quote=('In the original chart observation Observation/consult-log on 2026-01-02, what text was recorded '
                       'for consult log? Quote it verbatim and cite that exact observation.')
                response=original_chart_record.answer(quote,'p',[])
                self.assertIn('The clinic reported that the appointment was booked.',response['answer']['headline'])
                self.assertEqual(response['record_citations']['sources'][0]['record_id'],'comm')
                versions=('Compare the source note versions DocumentReference/one-v1 and DocumentReference/one-v2 '
                          'from 2026-01-02. Which version is current and which is superseded? Cite both original notes.')
                result=exact_note.original_version_status(versions,'p',[])
                self.assertIn('DocumentReference/one-v1 is superseded',result['answer']['headline'])
                self.assertIn('DocumentReference/one-v2 is current',result['answer']['headline'])
                self.assertEqual([source['record_id'] for source in result['record_citations']['sources']],['v1','v2'])
                self.assertIsNone(exact_note.original_version_status(versions.replace('one-v1','unrelated-v1'),'p',[]))
            finally:
                store.DB_OVERRIDE.reset(token)

    def test_explicit_note_phrase_requires_one_contiguous_original_sentence(self):
        note={'record_id':'original','text':('The patient reports stable appetite this week. '
               'The pharmacist reviewed the refill record with the patient.')}
        q='In the original 2026-01-02 note DocumentReference/one, quote the full sentence containing “reviewed the refill”. Cite the exact note.'
        result=exact_note.literal_sentence(q,note)
        self.assertEqual(result['findings'][0]['sources'][0]['quote'],
                         'The pharmacist reviewed the refill record with the patient.')
        self.assertIsNone(exact_note.literal_sentence(q,{'record_id':'other','text':note['text']+' '+note['text']}))

    def test_note_id_before_sentence_punctuation_binds_the_exact_document(self):
        candidates = [
            ('record-1','Nursing reassessment','DocumentReference/reassessment.a','First note'),
            ('record-2','Nursing reassessment','DocumentReference/reassessment','Previous note'),
        ]
        question='What did the nursing note say on November 24, 2026? Cite DocumentReference/reassessment.a.'
        self.assertEqual(exact_note.named_source(question,candidates),'record-1')
        self.assertEqual(exact_note.named_source(question.replace('DocumentReference/','fhir:fhir:'),candidates),'record-1')
        self.assertIsNone(exact_note.named_source(question.replace('reassessment.a','reassessment.b'),candidates))

    def test_display_only_fhir_patient_and_cited_numeric_observation(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / 'delivery'
            source.mkdir()
            subject = {'reference': 'Patient/patient-a'}
            patient = {'resourceType': 'Patient', 'id': 'patient-a',
                       'name': [{'text': 'Test Patient'}], 'birthDate': '1980-01-02'}
            specimen = {'resourceType': 'Specimen', 'id': 'sample', 'subject': subject,
                        'collection': {'collectedDateTime': '2026-11-24T11:13:00-06:00'}}
            lab = {'resourceType': 'Observation', 'id': 'lab-a', 'subject': subject, 'status': 'final',
                   'code': {'coding': [{'system': 'http://loinc.org', 'code': '6690-2'}], 'text': 'Leukocytes'},
                   'effectiveDateTime': '2026-11-24T17:21:00Z', 'specimen': {'reference': 'Specimen/sample'},
                   'valueQuantity': {'value': 12.1, 'unit': '10*3/uL'}}
            bundle = {'resourceType': 'Bundle', 'type': 'collection',
                      'entry': [{'resource': resource} for resource in (patient, specimen, lab)]}
            path = source / 'bundle.json'
            original = json.dumps(bundle).encode()
            path.write_bytes(original)
            workspace = Workspace.create('fhir display only', str(source), root=root, as_of='2027-02-01')
            self.assertEqual(workspace.run()['status'], 'ready')
            self.assertEqual(path.read_bytes(), original)
            snapshot = json.loads((workspace.dir/'pipeline'/'run.json').read_text())['snapshot']
            received = json.loads((workspace.dir/'stack'/'run.json').read_text())['snapshot']
            self.assertEqual(snapshot['as_of'],'2027-02-01')
            self.assertNotEqual(snapshot['as_of'],received['as_of'])
            chart = workspace.dir / 'stack' / 'semantic.sqlite3'
            with sqlite3.connect(chart) as db:
                pid, = db.execute('SELECT patient_id FROM patient').fetchone()
            token = store.DB_OVERRIDE.set(chart)
            try:
                questions = (
                    'What was the WBC for Test Patient on November 24, 2026? Include unit and collection time in UTC. Cite the exact observation.',
                    'What WBC value and unit does Test Patient’s chart record at 17:21 UTC on November 24, 2026? Cite the exact observation.',
                )
                answers = [latest_observations.dated_lab_answer(question,pid,'Test Patient') for question in questions]
            finally:
                store.DB_OVERRIDE.reset(token)
            for answer in answers:
                self.assertIn('12.1 10*3/uL, collected 2026-11-24 at 17:13 UTC', answer['answer']['headline'])
                self.assertEqual(answer['planner_receipt']['new_paid_api_calls'], 0)
                citation, = answer['record_citations']['sources']
                self.assertEqual((citation['source_id'], citation['field'], citation['excerpt']),
                                 ('Observation/lab-a', 'value', '12.1'))

    def test_fhir_vitals_keep_each_observation_clock_and_record_in_one_encounter(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / 'delivery'
            source.mkdir()
            subject = {'reference':'Patient/patient-a'}
            patient = {'resourceType':'Patient','id':'patient-a','name':[{'text':'Test Patient'}],'birthDate':'1980-01-02'}
            observations = [dict(resourceType='Observation',id=ref,subject=subject,status='final',
                encounter={'reference':'Encounter/visit-a'},category=[{'coding':[{'code':'vital-signs'}]}],
                code={'coding':[{'system':'http://loinc.org','code':'8867-4'}]},
                effectiveDateTime='2026-11-24T'+clock+':00Z',valueQuantity={'value':value,'unit':'beats/min'})
                for ref,clock,value in [('pulse-a','17:02',98),('pulse-b','17:41',82),('pulse-c','17:41',86)]]
            observations.append(dict(observations[0],id='resp-a',
                code={'coding':[{'system':'http://loinc.org','code':'9279-1'}]},
                valueQuantity={'value':18,'unit':'/min'}))
            observations.extend(dict(observations[0],id=ref,
                code={'coding':[{'system':'http://loinc.org','code':code}]},
                valueQuantity={'value':value,'unit':unit})
                for ref,code,value,unit in [
                    ('oral-a','8331-1',98.6,'[degF]'),
                    ('height-a','8306-3',63,'[in_i]'),
                    ('bmi-a','39156-5',23.6,'kg/m2'),
                ])
            bundle = {'resourceType':'Bundle','type':'collection','entry':[{'resource':r} for r in [patient,*observations]]}
            original = json.dumps(bundle).encode()
            (source/'bundle.json').write_bytes(original)
            workspace = Workspace.create('FHIR vital provenance',str(source),root=root)
            self.assertEqual(workspace.run()['status'],'ready')
            self.assertEqual((source/'bundle.json').read_bytes(),original)
            chart = workspace.dir/'stack'/'semantic.sqlite3'
            with sqlite3.connect(chart) as db:
                pid,=db.execute('SELECT patient_id FROM patient').fetchone()
            token = store.DB_OVERRIDE.set(chart)
            try:
                results = [latest_observations.dated_lab_answer(f'In Test Patient’s history, what heart rates were recorded at {clock} UTC on '
                           'November 24, 2026? State the value and unit and cite the exact observation.',pid,'Test Patient')
                           for clock in ('17:02','17:41')]
                respiratory = latest_observations.dated_lab_answer(
                    'What respiratory rate and unit did Test Patient have at 17:02 UTC on November 24, 2026? Cite the exact observation.',
                    pid,'Test Patient')
                others = [latest_observations.dated_lab_answer(
                    f'What {name} and unit did Test Patient have at 17:02 UTC on November 24, 2026? Cite the exact observation.',
                    pid,'Test Patient') for name in ('oral temperature','recumbent height','BMI')]
            finally:
                store.DB_OVERRIDE.reset(token)
            first,second = results
            self.assertIn('98 beats/min',first['answer']['headline'])
            self.assertEqual([r['source_id'] for r in first['record_citations']['sources']],['Observation/pulse-a'])
            self.assertEqual({r['source_id'] for r in second['record_citations']['sources']},
                             {'Observation/pulse-b','Observation/pulse-c'})
            self.assertTrue(all(r['planner_receipt']['new_paid_api_calls']==0 for r in results))
            self.assertIn('18 breaths/min (source unit /min)',respiratory['answer']['headline'])
            self.assertEqual([r['source_id'] for r in respiratory['record_citations']['sources']],['Observation/resp-a'])
            for answer,(code,converted,original) in zip(others,[
                    ('oral-a','37 Cel','98.6'),('height-a','160 cm','63'),('bmi-a','23.6 kg/m2','23.6')]):
                self.assertIn(converted,answer['answer']['headline'])
                cited,=answer['record_citations']['sources']
                self.assertEqual((cited['source_id'],cited['excerpt']),('Observation/'+code,original))

    def test_unresolved_fhir_patient_does_not_publish_an_empty_chart_as_ready(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / 'delivery'
            source.mkdir()
            patient = {'resourceType': 'Patient', 'id': 'patient-a', 'name': [{'text': 'Test Patient'}]}
            bundle = {'resourceType': 'Bundle', 'type': 'collection', 'entry': [{'resource': patient}]}
            (source / 'bundle.json').write_text(json.dumps(bundle))
            workspace = Workspace.create('unresolved fhir patient', str(source), root=root)
            with self.assertRaisesRegex(ValueError, 'No patients could be resolved'):
                workspace.run()
            self.assertEqual(workspace.summary()['status'], 'failed')

    def test_registered_discharge_requires_one_dated_complete_medication_list(self):
        ask = 'What medications were prescribed or continued at discharge on April 14, 2026? Cite the exact notes or orders.'
        self.assertEqual(registered_discharge.requested_date(ask), '2026-04-14')
        self.assertIsNone(registered_discharge.requested_date(ask + ' Compare April 16, 2026.'))
        self.assertIsNone(registered_discharge.requested_date(ask.replace('April 14, 2026', 'April 31, 2026')))
        self.assertIsNone(registered_discharge.requested_date(ask.replace('Cite the exact notes or orders.', 'Give the names.')))

    def test_discharge_prn_listing_does_not_claim_a_new_prescription(self):
        sources = [{'title': 'Discharge Summary', 'date': '2026-04-14',
                    'excerpt': 'Acetaminophen and/or ibuprofen PO PRN for pain'}]
        for name in ('Acetaminophen', 'Ibuprofen'):
            claim = f'{name} was prescribed at discharge as needed for pain.'
            self.assertEqual(
                chart_citations._discharge_wording(claim, sources, [('completed', '2026-04-14', name)]),
                f'{name} was listed at discharge as needed for pain.',
            )
        self.assertEqual(
            chart_citations._discharge_wording('Ibuprofen was prescribed at discharge as needed.', sources,
                                               [('active', '2026-04-14', 'ibuprofen')]),
            'Ibuprofen was prescribed at discharge as needed.',
        )
        self.assertEqual(
            chart_citations._discharge_wording('Ceftriaxone was prescribed at discharge.', sources,
                                               [('stopped', '2026-04-14', 'ceftriaxone')]),
            'Ceftriaxone was prescribed at discharge.',
        )

    def test_fhir_zip_preserves_bundle_refs_and_links_discharge_note(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        tmp_path = Path(temporary.name)
        patient_url = 'urn:uuid:patient-a'
        patient = {'resourceType': 'Patient', 'id': 'patient-a', 'birthDate': '2017-03-18', 'gender': 'male',
                   'name': [{'given': ['Test'], 'family': 'Patient'}]}
        note = {'resourceType': 'DocumentReference', 'id': 'document-a', 'status': 'current',
                'subject': {'reference': patient_url}, 'date': '2026-04-14',
                'content': [{'attachment': {'url': 'patient-a/discharge.xml', 'contentType': 'text/xml'}}]}
        bundle = {'resourceType': 'Bundle', 'type': 'collection',
                  'entry': [{'fullUrl': patient_url, 'resource': patient},
                            {'fullUrl': 'urn:uuid:document-a', 'resource': note}]}
        ccda = '''<ClinicalDocument xmlns="urn:hl7-org:v3">
          <id root="2.25.1" extension="document-a"/><title>Hospital Discharge Summary</title>
          <effectiveTime value="20260414"/>
          <recordTarget><patientRole><id root="2.25.2" extension="%s"/></patientRole></recordTarget>
          <component><structuredBody><component><section><title>Discharge Medications</title>
          <text>%s</text></section></component></structuredBody></component>
          </ClinicalDocument>'''
        source = tmp_path / 'chart.zip'
        with zipfile.ZipFile(source, 'w') as archive:
            archive.writestr('bundle.json', json.dumps(bundle, indent=2))
            archive.writestr('cda/discharge.xml', ccda % ('patient-a', 'Continue the documented regimen.'))
            archive.writestr('different-patient/discharge.xml', ccda % ('patient-b', 'This note must stay out.'))

        workspace = Workspace.create('archive fixture', str(source), root=tmp_path)
        built = workspace.run()
        assert built['status'] == 'ready'
        with sqlite3.connect(workspace.landing_path) as db:
            raw, resolved = db.execute(
                'SELECT resource, resource_resolved FROM fhir_documentreference'
            ).fetchone()
        assert json.loads(raw)['subject']['reference'] == patient_url
        assert json.loads(resolved)['subject']['reference'] == 'Patient/patient-a'
        with sqlite3.connect(workspace.semantic_path) as db:
            payload, = db.execute("SELECT payload FROM record WHERE stream='notes'").fetchone()
        note = json.loads(payload)
        assert note['title'] == 'Hospital Discharge Summary'
        assert note['text'] == 'Discharge Medications: Continue the documented regimen.'
        assert note['source_document_file'] == 'cda/discharge.xml'
        assert any(entry['file'] == 'cda/discharge.xml' for entry in note['_lineage'])
    def test_exact_citation_requires_a_read_record_for_the_patient_and_a_literal_excerpt(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        tmp_path = Path(temporary.name)
        chart = Path(tmp_path) / 'chart.sqlite3'
        with sqlite3.connect(chart) as db:
            db.execute('CREATE TABLE record(record_id, patient_id, stream, event_date, recorded_date, payload)')
            db.executemany('INSERT INTO record VALUES (?,?,?,?,?,?)', [
                (rid, patient, 'notes', '2026-04-14', None,
                 json.dumps({'title': 'Discharge Summary', 'text': 'Continue the documented regimen.'}))
                for rid, patient in [('record-a', 'patient-a'), ('unread', 'patient-a'), ('wrong', 'patient-b')]
            ])
        reads = [{'columns': ['record_id'], 'rows': [['record-a'], ['wrong']]}]
        result = {'findings': [
            {'finding': 'Supported finding.', 'sources': [
                {'record_id': 'record-a', 'field': 'text', 'quote': 'Continue the documented regimen.'}]},
            {'finding': 'Unobserved source.', 'sources': [
                {'record_id': 'unread', 'field': 'text', 'quote': 'Continue the documented regimen.'}]},
            {'finding': 'Wrong patient.', 'sources': [
                {'record_id': 'wrong', 'field': 'text', 'quote': 'Continue the documented regimen.'}]},
            {'finding': 'Altered quotation.', 'sources': [
                {'record_id': 'record-a', 'field': 'text', 'quote': 'Stop the documented regimen.'}]},
        ]}
        findings, sources, missing = chart_citations.bind(chart, 'patient-a', result, reads)
        assert findings == [{'finding': 'Supported finding.', 'citations': [1]}]
        assert [(source['record_id'], source['date'], source['excerpt']) for source in sources] == [
            ('record-a', '2026-04-14', 'Continue the documented regimen.')
        ]
        assert missing == ['Exact chart citations could not be verified for 3 proposed findings.']

    def test_native_chart_repairs_an_invalid_citation_once_using_the_saved_reads(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        chart = Path(temporary.name) / 'chart.sqlite3'
        payload = json.dumps({'title': 'Discharge Summary', 'text': 'Continue the documented regimen.'})
        with sqlite3.connect(chart) as db:
            db.execute('CREATE TABLE record(record_id, patient_id, stream, event_date, recorded_date, payload)')
            db.execute('INSERT INTO record VALUES (?,?,?,?,?,?)',
                       ('record-a', 'patient-a', 'notes', '2026-04-14', None, payload))

        read = {'id': 1, 'sql': 'SELECT record_id, payload FROM record', 'title': 'Discharge notes',
                'columns': ['record_id', 'payload'], 'rows': [['record-a', payload]]}
        calls = []

        def reply(_model, _instructions, prompt, *, patient_records_session, **_options):
            packet = json.loads(prompt)
            audit = patient_records_session.with_name('reads.jsonl')
            if not calls:
                audit.write_text(json.dumps(read) + '\n')
                excerpt = 'Stop the documented regimen.'
            else:
                assert json.loads(audit.read_text()) == read
                assert packet['citation_repair']['prior_reads'][0]['sql'] == read['sql']
                excerpt = 'Continue the documented regimen.'
            calls.append(packet)
            return json.dumps({'findings': [
                {'finding': excerpt, 'sources': [
                    {'record_id': 'record-a', 'field': 'payload.$.text', 'quote': excerpt}
                ]}
            ]}), {'model': 'test'}

        with patch.dict(os.environ, {'AGERE_GPT_WAREHOUSE_CONFIG': 'unused.json'}):
            with patch.object(patient_source.models, '_claude', side_effect=reply):
                answer = patient_source.native_answer(
                    'What was the discharge plan? Cite the exact note.', 'patient-a', chart, {}, [])
        assert len(calls) == 2
        assert answer['answer']['status'] == 'answered'
        assert answer['record_citations']['sources'][0]['excerpt'] == 'Continue the documented regimen.'
