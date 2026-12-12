import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from clinical_core.agere.tiered import latest_observations as observed
from clinical_core.agere.tiered.chart_native import scalar_name


class LatestSourceObservations(unittest.TestCase):
    def test_omitted_year_resolves_only_one_complete_date_pair_for_the_analyte(self):
        q='What did my eGFR say on May 2 and May 12, and how much did it change?'
        with TemporaryDirectory() as folder:
            chart=Path(folder)/'chart.sqlite3'
            with sqlite3.connect(chart) as db:
                db.executescript("""
                    CREATE TABLE record(record_id,patient_id,stream,payload);
                    CREATE TABLE measurement(record_id,patient_id,concept,loinc,name,event_date,
                                             result_current,excluded_reason,result_status);
                    INSERT INTO record VALUES ('first','p','labs','{}'),('second','p','labs','{}'),
                                              ('other','q','labs','{}');
                    INSERT INTO measurement VALUES
                        ('first','p','egfr','33914-3','eGFR','2033-05-02',1,NULL,'final'),
                        ('second','p','egfr','33914-3','eGFR','2033-05-12',1,NULL,'final'),
                        ('other','q','egfr','33914-3','eGFR','2032-05-02',1,NULL,'final');
                """)
            token=observed.store.DB_OVERRIDE.set(chart)
            try:
                self.assertIn('2033-05-02 and 2033-05-12',observed.resolve_paired_dates(q,'p'))
                with sqlite3.connect(chart) as db:
                    db.execute("INSERT INTO record VALUES ('same-day','p','labs','{}')")
                    db.execute("INSERT INTO measurement VALUES ('same-day','p','egfr','33914-3','eGFR','2032-05-02',1,NULL,'final')")
                self.assertIsNone(observed.resolve_paired_dates(q,'p'))
            finally:
                observed.store.DB_OVERRIDE.reset(token)

    def test_unqualified_clock_is_the_original_clock_and_requires_consistent_offsets(self):
        question=('Can you pull the 08:15 and 11:45 high-sensitivity troponin T measurements from May 12, 2033 '
                  'and give me the signed change from first to second?')
        with TemporaryDirectory() as folder:
            chart=Path(folder)/'chart.sqlite3'
            with sqlite3.connect(chart) as db:
                db.executescript("""
                    CREATE TABLE record(record_id,patient_id,stream,payload);
                    CREATE TABLE measurement(record_id,patient_id,name,concept,loinc,event_date,event_time,
                         value,unit,result_status,result_current,excluded_reason,value_censor);
                """)
                for key,local_stamp,utc_stamp,value in [('earlier','08:15:00-05:00','13:15:00Z',12),
                                                        ('later','11:45:00-05:00','16:45:00Z',8)]:
                    db.execute("INSERT INTO record VALUES (?, 'p', 'labs', ?)",(key,json.dumps(
                        dict(source_observation_id='Observation/'+key,event_time='2033-05-12T'+local_stamp,value=value,unit='ng/L'))))
                    db.execute("""INSERT INTO measurement VALUES (?, 'p','High sensitivity troponin T', NULL,'67151-1',
                        '2033-05-12',?,?,'ng/L','final',1,NULL,NULL)""",(key,'2033-05-12T'+utc_stamp,value))
            token=observed.store.DB_OVERRIDE.set(chart)
            try:
                self.assertIsNone(observed.dated_lab_answer(question,'p'))
                result=observed.dated_lab_answer(question,'p',allow_recorded_clock=True)
                self.assertIn('-4 ng/L',result['answer']['headline'])
                self.assertIn('08:15 UTC-0500',result['answer']['headline'])
                self.assertEqual([item['source_id'] for item in result['record_citations']['sources']],
                                 ['Observation/earlier','Observation/later'])
                reversed_question=question.replace('08:15 and 11:45','11:45 and 08:15')
                self.assertIsNone(observed.dated_lab_answer(reversed_question,'p',allow_recorded_clock=True))
                with sqlite3.connect(chart) as db:
                    db.execute("""UPDATE record SET payload=json_set(payload,'$.event_time','2033-05-12T11:45:00-04:00')
                                WHERE record_id='later'""")
                self.assertIsNone(observed.dated_lab_answer(question,'p',allow_recorded_clock=True))
            finally:
                observed.store.DB_OVERRIDE.reset(token)

    def test_optional_units_do_not_broaden_the_supported_question(self):
        question = ("On 2028-06-13, what arterial pH and PaO2 were recorded? Give the units if applicable "
                    "and the recorded time in UTC. Cite both exact observations.")
        scope = observed.dated_lab_scope(question, None)
        self.assertEqual(scope, ('2028-06-13', False, [(None,'2744-1'),(None,'2703-7')]))
        self.assertIsNone(observed.dated_lab_scope(
            question.replace('units if applicable','units if this was after treatment'), None))

    def test_oral_temperature_cites_only_the_original_oral_observation(self):
        with TemporaryDirectory() as folder:
            chart = Path(folder)/'chart.sqlite3'
            with sqlite3.connect(chart) as db:
                db.executescript("""
                    CREATE TABLE record(record_id,patient_id,stream,payload);
                    CREATE TABLE measurement(record_id,patient_id,name,concept,loinc,event_date,event_time,
                         value,unit,result_status,result_current,excluded_reason,value_censor);
                """)
                for identifier,name,value in [('one','Temperature Oral',37.9),('two','Temperature Axillary',37.1)]:
                    db.execute("INSERT INTO record VALUES (?, 'p', 'vitals', ?)", (
                        'Observation/'+identifier,json.dumps({'id':identifier,'resourceType':'Observation',
                            'valueQuantity':{'value':value,'unit':'degC'}})))
                    db.execute("""INSERT INTO measurement VALUES (?, 'p', ?, 'temperature','8310-5',
                        '2028-06-13','2028-06-13T14:02:10Z',?,'degC','final',1,NULL,NULL)""",
                        ('Observation/'+identifier,name,value))
            key = observed.store.DB_OVERRIDE.set(str(chart))
            try:
                result = observed.dated_lab_answer("What oral temperature was recorded at 14:02 UTC on "
                    "June 13, 2028 in the selected chart? Cite the exact observation ID.",'p')
            finally:
                observed.store.DB_OVERRIDE.reset(key)
        self.assertEqual(result['answer']['status'],'answered')
        self.assertIn('37.9 degC',result['answer']['headline'])
        self.assertEqual([source['source_id'] for source in result['record_citations']['sources']], ['Observation/one'])

    def test_dated_scope_accepts_chart_paraphrase_and_current_observation_types(self):
        question = ("In the selected chart on 2028-06-13, what respiratory rate and oxygen saturation "
                    "were recorded at 14:02 UTC? Cite the exact observation IDs.")
        days, emergency, requested, clocks, delta, _ = observed._dated_scope(question, None)
        self.assertEqual((days, emergency, clocks, delta), (['2028-06-13'], False, ['14:02'], False))
        self.assertEqual({item[0] for item in requested}, {'respiratory_rate','spo2'})
        self.assertIsNone(observed._dated_scope(question.replace(' UTC', ' local time'), None))
        self.assertIsNone(observed._dated_scope(question + ' Why did oxygen fall?', None))

    def test_observation_change_requires_a_bound_direction(self):
        question = ("For Test Patient on 2028-03-03, compare weight at 06:01 and 14:11 UTC. "
                    "Give the signed change from morning to evening.")
        self.assertTrue(observed._dated_scope(question, 'Test Patient')[4])
        self.assertIsNone(observed._dated_scope(
            question.replace('morning to evening', 'evening to morning'), 'Test Patient'))

    def test_leukocyte_count_binds_the_original_laboratory_observation(self):
        question = ("What leukocyte count was recorded at 16:22 UTC on November 23, 2026 in "
                    "Test Patient’s chart? Give the unit and cite the exact observation.")
        self.assertEqual(observed._dated_scope(question,'Test Patient')[:4],
                         (['2026-11-23'],False,[('wbc','6690-2','leukocyte count')],['16:22']))

    def test_singular_leukocyte_value_binds_the_requested_time(self):
        question = ("What leukocyte value and unit were recorded for Maribel Easton at 16:22 UTC "
                    "on November 23, 2026? Cite the exact observation.")
        self.assertEqual(observed._dated_scope(question, 'Maribel Easton')[:4],
                         (['2026-11-23'], False, [('wbc', '6690-2', 'leukocyte')], ['16:22']))
        self.assertIsNone(observed._dated_scope(question.replace('leukocyte value', 'leukocyte differential'),
                                               'Maribel Easton'))

    def test_dated_ventilator_settings_and_blood_urea_nitrogen_use_source_codes(self):
        settings = ('What ventilator FiO2 and PEEP were recorded at 16:01 UTC on November 24, 2026? '
                    'Give the units and cite the exact observation for each.')
        self.assertEqual(observed._dated_scope(settings, None)[:4],
                         (['2026-11-24'], False, [(None, '3150-0', 'ventilator fio2'),
                                                   (None, '20077-4', 'peep')], ['16:01']))
        laboratory = ('What blood urea nitrogen result was recorded at 21:38 UTC on November 23, 2026? '
                      'Give the value and unit and cite the exact observation.')
        self.assertEqual(observed._dated_scope(laboratory, None)[:4],
                         (['2026-11-23'], False, [('bun', '3094-0', 'blood urea nitrogen')], ['21:38']))

    def test_ventilator_settings_use_exact_original_labels_without_loinc(self):
        with TemporaryDirectory() as folder:
            chart = Path(folder)/'chart.sqlite3'
            with sqlite3.connect(chart) as db:
                db.executescript("""
                    CREATE TABLE record(record_id,patient_id,stream,payload);
                    CREATE TABLE measurement(record_id,patient_id,name,concept,loinc,event_date,event_time,
                         value,unit,result_status,result_current,excluded_reason,value_censor);
                """)
                for identifier,name,clock,value,unit in [
                    ('set','Set tidal volume','16:01',350,'mL'),
                    ('measured','Exhaled tidal volume','16:01',330,'mL'),
                    ('plateau','Plateau pressure','16:01',27,'cm[H2O]'),
                    ('earlier','Plateau pressure','15:45',25,'cm[H2O]'),
                ]:
                    db.execute("INSERT INTO record VALUES (?, 'p', 'vitals', ?)", (
                        identifier,json.dumps({'id':identifier,'resourceType':'Observation',
                            'valueQuantity':{'value':value,'unit':unit}})))
                    db.execute("""INSERT INTO measurement VALUES (?, 'p', ?, NULL,NULL,
                        '2026-11-24',?, ?,?,'final',1,NULL,NULL)""",
                        (identifier,name,f'2026-11-24T{clock}:00Z',value,unit))
            token = observed.store.DB_OVERRIDE.set(str(chart))
            try:
                result = observed.dated_lab_answer('What set tidal volume and plateau pressure were recorded '
                    'at 16:01 UTC on November 24, 2026? Give the units and cite both exact observations.','p')
            finally:
                observed.store.DB_OVERRIDE.reset(token)
        self.assertEqual(result['answer']['status'],'answered')
        self.assertEqual({(row['value'],row['unit']) for row in result['answer']['table']},
                         {(350,'mL'),(27,'cm[H2O]')})
        self.assertEqual({source['source_id'] for source in result['record_citations']['sources']},
                         {'Observation/set','Observation/plateau'})
        self.assertEqual(result['planner_receipt']['new_paid_api_calls'],0)

    def test_quantity_in_citation_clause_keeps_all_named_observations(self):
        question = ('What set tidal volume, ventilator FiO2 and plateau pressure were recorded at 16:01 UTC '
                    'on November 24, 2026? Give the units and cite all three exact observations.')
        scope = observed._dated_scope(question, None)
        self.assertEqual({item[2] for item in scope[2]},
                         {'set tidal volume','ventilator fio2','plateau pressure'})
        self.assertEqual(scope[3], ['16:01'])
        self.assertIsNone(observed._dated_scope(question + ' Explain why the settings changed.', None))

    def test_dated_lab_scope_binds_one_patient_and_only_the_requested_observations(self):
        question = ("For Test Patient's November 24, 2026 ED encounter, what was the white blood cell count, "
                    "including unit and collection time in UTC? Cite the exact observation or the dated note that contains it.")
        self.assertEqual(observed.dated_lab_scope(question, 'Test Patient'), ('2026-11-24', True, [('wbc', None)]))
        self.assertIsNone(observed.dated_lab_scope(question, 'Another Patient'))
        self.assertIsNone(observed.dated_lab_scope(question + ' Explain the reason for the rise.', 'Test Patient'))
        self.assertIsNone(observed.dated_lab_scope(question.replace('24', '31'), 'Test Patient'))
        self.assertIsNone(observed.dated_lab_scope(question.replace('ED encounter', 'inpatient encounter'), 'Test Patient'))

    def test_dates_and_units_are_metadata_but_extra_work_goes_back_to_ask(self):
        self.assertEqual(observed.bind("What are my latest blood pressure and pulse readings? Please include the date and units for each."), ['blood pressure','pulse'])
        self.assertIsNone(observed.bind("What is my latest weight? Did the medication cause the change?"))
        self.assertIsNone(observed.bind("Compare my latest BP with my prior visit."))

    def test_all_ties_belong_to_selected_patient_and_source(self):
        with sqlite3.connect(':memory:') as db:
            db.execute("""CREATE TABLE measurement(record_id,patient_id,name,concept,loinc,event_date,event_time,
                       value,unit,result_status,result_current,excluded_reason,value_censor)""")
            for rid,person,clock,value,current in [('one','p','10:00:00Z',64,1),('two','p','10:00:00Z',65,1),
                      ('stale','p','11:00:00Z',77,0),('other','q','11:00:00Z',88,1)]:
                db.execute("INSERT INTO measurement VALUES(?,?,'Pulse',NULL,NULL,'2026-01-01',?,?,'/min','final',?,NULL,NULL)",
                           (rid,person,'2026-01-01T'+clock,value,current))
            self.assertEqual([x['record_id'] for x in observed.latest(db,'p','pulse')],['one','two'])
            self.assertEqual(observed.latest(db,'p','blood pressure'),[])

    def test_nested_array_keeps_the_clinical_field_name(self):
        self.assertEqual(scalar_name(0,'$.name[1].given'),'given')
        self.assertEqual(scalar_name(1,'$.report[0].text'),'text')
        self.assertEqual(scalar_name('family','$.name[0]'),'family')

    def test_machine_vital_label_keeps_exact_component_and_clock(self):
        q = ('What value and unit were recorded for blood_pressure_diastolic '
             'at 13:37 UTC on 2028-06-13? Cite the exact observation record.')
        found = observed._dated_scope(q,None)
        self.assertEqual(found[0],['2028-06-13'])
        self.assertEqual(found[2][0][0],'diastolic_bp')
        self.assertEqual(found[3],['13:37'])
        self.assertIsNone(observed._dated_scope(q.replace('UTC','on my device'),None))
