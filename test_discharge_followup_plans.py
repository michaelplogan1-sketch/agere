"""Discharge-plan routing, source attribution and conservative local enrichment."""
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from clinical_core.agere.clinical import analysis_graph, answer_shape, engine_suite, literal_check, local_compiler
from clinical_core.agere.clinical import discharge_followup, transitions_of_care
from clinical_core.agere.clinical import proposers

AS_OF = '2030-04-20'
QUERY = 'Show documented discharge follow-up plans'


class Plans(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.stack = Path(directory.name)
        self.db = sqlite3.connect(self.stack / 'semantic.sqlite3')
        self.addCleanup(self.db.close)
        self.db.executescript('''
            CREATE TABLE stay(patient_id,admit_date,discharge_date,type,organization_id,readmitted_30d,days_to_readmission,discharge_known);
            CREATE TABLE record(record_id,patient_id,stream,event_date,available_date,payload);
            CREATE TABLE visit(encounter_id,patient_id,type_concept,event_date,organization_id);
            CREATE TABLE clinical_note(record_id,patient_id,note_type,event_date,available_date,encounter_id);
            CREATE TABLE hie_document(record_id,patient_id,document_type,event_date,available_date,author_organization_id);
        ''')
        self.db.executemany('INSERT INTO stay VALUES(?,?,?,?,?,0,NULL,1)', [
            ('P-101', '2030-04-01', '2030-04-03', 'inpatient', 'H-A'),
            ('P-101', '2030-04-01', '2030-04-03', 'inpatient', 'H-B'),
            ('P-102', '2030-04-06', '2030-04-09', 'inpatient', 'H-A'),
        ])
        self.db.executemany('INSERT INTO visit VALUES(?,?,?,?,?)', [
            ('V-A', 'P-101', 'inpatient_admission', '2030-04-01', 'H-A'),
            ('V-C', 'P-102', 'inpatient_admission', '2030-04-06', 'H-A'),
        ])
        self.db.commit()

    def _record(self, rid, pid, stream, event, available, text):
        self.db.execute('INSERT INTO record VALUES(?,?,?,?,?,?)',
                        (rid, pid, stream, event, available, json.dumps({'text': text})))

    def _outside(self, rid, sender, text, *, available='2030-04-04'):
        day = '2030-04-04'
        self._record(rid, 'P-101', 'hie_documents', day, available,
                     'Admission date: 2030-04-01  Discharge date: 2030-04-03\n' + text)
        self.db.execute('INSERT INTO hie_document VALUES(?,?,?,?,?,?)',
                        (rid, 'P-101', 'Discharge summary', day, available, sender))
        self.db.commit()

    def _native(self, rid, visit, text, *, available=None):
        pid, date = ('P-101','2030-04-03') if visit == 'V-A' else ('P-102','2030-04-09')
        available = available or date
        self._record(rid, pid, 'notes', date, available, text)
        self.db.execute('INSERT INTO clinical_note VALUES(?,?,?,?,?,?)',
                        (rid, pid, 'discharge_summary', date, available, visit))
        self.db.commit()

    def _run(self):
        return transitions_of_care.execute(self.stack, None, {'focus':'plans'}, AS_OF)

    def test_plan_route_and_facility_binding_keep_outreach_separate_from_completion(self):
        self._outside('H1', 'H-A', 'Follow-up: PCP within 7 days; surgeon in 2 weeks.')
        self._outside('H2', 'H-B', 'Follow-up: PCP within 7 days; cardiology in 2 weeks.')
        self._outside('H3', 'H-A', 'Follow-up: hepatology in 1 week.', available='2030-04-30')
        self._outside('AMBIGUOUS', None, 'Follow-up: nephrology within 7 days.')
        self.db.execute("INSERT INTO visit VALUES('V-UNSCOPED','P-101','inpatient_admission','2030-04-01',NULL)")
        self._record('N-UNSCOPED', 'P-101', 'notes', '2030-04-03', '2030-04-03', 'Follow-up: neurology within 7 days.')
        self.db.execute("INSERT INTO clinical_note VALUES('N-UNSCOPED','P-101','discharge_summary','2030-04-03','2030-04-03','V-UNSCOPED')")
        self._native('N1', 'V-A', 'Follow-up with primary care within 7 days arranged; transitional care outreach requested.')
        graph, _ = engine_suite.compile_route(QUERY, {}, AS_OF)
        validated = analysis_graph.validate(graph, AS_OF)
        self.assertEqual(validated['nodes'][0]['operation'], transitions_of_care.OP)
        self.assertEqual(validated['nodes'][0]['parameters']['focus'], 'plans')
        self.assertEqual(literal_check.missing(QUERY, literal_check.executable_text(validated)), [])
        alternate = 'Who was supposed to follow up after discharge, with whom, and by when?'
        compiled, _ = local_compiler.compile(alternate, {}, AS_OF)
        self.assertEqual(compiled['nodes'][0]['parameters']['focus'], 'plans')
        self.assertTrue(transitions_of_care.is_plan_command(alternate))
        self.assertTrue(transitions_of_care.is_plan_command(QUERY + ' including deceased patients'))
        self.assertFalse(transitions_of_care.is_plan_command(QUERY + ' for heart failure patients'))
        self.assertEqual(answer_shape.requested(alternate)['shape'], 'table')
        self.assertEqual(analysis_graph.requested_shape(alternate), 'table')
        including_deceased = QUERY + ' including deceased patients'
        historical, _ = transitions_of_care.route(including_deceased, {}, AS_OF)
        self.assertEqual(literal_check.missing(including_deceased, literal_check.executable_text(historical)), [])
        report = self._run()
        a, b, unknown = sorted(report['table'], key=lambda r: (r['discharge_date'], r['organization']))
        self.assertEqual({p['destination'] for p in a['documented_followup_plans']},
                         {'primary care', 'surgery', 'transitional care'})
        self.assertEqual({p['destination'] for p in b['documented_followup_plans']}, {'primary care', 'cardiology'})
        self.assertNotIn('nephrology', a['followup_plan_summary'])
        outreach = next(p for p in a['documented_followup_plans'] if p['activity'] == 'outreach')
        self.assertEqual(outreach['documented_statuses'], ['requested'])
        self.assertIsNone(outreach['responsible_party'])
        self.assertIsNone(outreach['when'])
        self.assertEqual(outreach['evidence'][0]['record_id'], 'N1')
        self.assertFalse(a['contact_within_4d'])
        self.assertFalse(a['visit_within_7d'])
        self.assertEqual(unknown['documented_followup_status'], 'unknown')
        self.assertEqual(report['summary']['documented_followup']['discharges_with_outreach'], 1)

    def test_unit_departure_binds_only_to_the_matching_discharge_episode(self):
        text = 'Since leaving the unit, follow-up with cardiology in 8 days was arranged.'
        self._record('UPDATE', 'P-102', 'notes', '2030-04-11', '2030-04-11', text)
        self.db.execute("INSERT INTO clinical_note VALUES('UPDATE','P-102','post_acute_followup','2030-04-11','2030-04-11','V-C')")
        wrong = 'After leaving the medical unit, follow-up with neurology within 6 days was arranged.'
        self._record('UNLINKED', 'P-102', 'notes', '2030-04-11', '2030-04-11', wrong)
        self.db.execute("INSERT INTO visit VALUES('WRONG-VISIT','P-102','inpatient_admission','2030-04-06','OTHER-HOSPITAL')")
        self.db.execute("INSERT INTO clinical_note VALUES('UNLINKED','P-102','post_acute_followup','2030-04-11','2030-04-11','WRONG-VISIT')")
        self.db.commit()
        with patch.dict('os.environ', {'AGERE_DISCHARGE_FOLLOWUP_BOTTLE':'on'}):
            report = self._run()
        row = next(r for r in report['table'] if r['patient_id']=='P-102')
        plan, = row['documented_followup_plans']
        evidence, = plan['evidence']
        self.assertEqual((plan['destination'],plan['when']['date']),('cardiology','2030-04-19'))
        self.assertEqual((evidence['record_id'],evidence['scope'],evidence['quote']),
                         ('UPDATE','postdischarge_update',text))

    def test_empty_plan_scope_has_a_zero_result(self):
        report = transitions_of_care.execute(self.stack, ['P-MISSING'], {'focus':'plans'}, AS_OF)
        self.assertEqual(report['summary']['documented_followup']['discharges_with_documented_plans'], 0)
        self.assertIn('0 discharges with documented follow-up plans', transitions_of_care.headline(report))

    def test_typed_outpatient_followup_reaches_local_reader_without_a_discharge_phrase(self):
        text = 'Arrange orthopedic assessment before resuming weight bearing; additional imaging depends on examination.'
        self.db.execute("INSERT INTO visit VALUES('V-FU','P-102','primary_care_visit','2030-04-11','OFFICE')")
        self._record('OUTPATIENT-UPDATE', 'P-102', 'notes', '2030-04-11', '2030-04-11', text)
        self.db.execute("INSERT INTO clinical_note VALUES('OUTPATIENT-UPDATE','P-102','post_acute_followup',"
                        "'2030-04-11','2030-04-11','V-FU')")
        self.db.commit()
        proposal = {'with_whom': 'orthopedic assessment', 'when': 'before resuming weight bearing',
                    'responsible': '', 'condition': '', 'quote': text}
        with patch.object(discharge_followup.local_model, 'configured', return_value='runtime'), patch.object(
                discharge_followup.local_model, 'read', return_value=((proposal,), 'completed')) as reader:
            report = self._run()
        reader.assert_called_once_with('runtime', text)
        row = next(r for r in report['table'] if r['patient_id'] == 'P-102')
        plan, = row['documented_followup_plans']
        evidence, = plan['evidence']
        self.assertEqual(plan['destination'], 'orthopedics')
        self.assertEqual(plan['when'], {'kind': 'verbatim', 'wording': 'before resuming weight bearing'})
        self.assertIsNone(plan['responsible_party'])
        self.assertIsNone(plan['condition'])
        self.assertEqual(plan['readers'], ['medgemma2'])
        self.assertEqual((evidence['record_id'], evidence['scope'], evidence['quote']),
                         ('OUTPATIENT-UPDATE', 'postdischarge_update', text))

    def test_typed_followup_does_not_resolve_competing_stays_or_mismatched_dates(self):
        self.db.executemany('INSERT INTO visit VALUES(?,?,?,?,?)', [
            ('V-AMBIGUOUS', 'P-101', 'primary_care_visit', '2030-04-05', 'OFFICE'),
            ('V-DATES', 'P-102', 'primary_care_visit', '2030-04-11', 'OFFICE'),
            ('V-UNRELATED', 'P-102', 'primary_care_visit', '2030-04-10', 'OFFICE'),
        ])
        for rid, pid, day, visit, prefix in [
            ('AMBIGUOUS', 'P-101', '2030-04-05', 'V-AMBIGUOUS', ''),
            ('OTHER-STAY', 'P-102', '2030-04-11', 'V-DATES', 'Admission date: 2030-03-02, Discharge date: 2030-03-05. '),
            ('UNRELATED-VISIT', 'P-102', '2030-04-11', 'V-UNRELATED', ''),
        ]:
            self._record(rid, pid, 'notes', day, day, prefix + 'Arrange orthopedic assessment before resuming weight bearing.')
            self.db.execute('INSERT INTO clinical_note VALUES(?,?,?,?,?,?)', (rid, pid, 'post_acute_followup', day, day, visit))
        self.db.commit()
        with patch.object(discharge_followup.local_model, 'configured', return_value='runtime'), patch.object(
                discharge_followup.local_model, 'read') as reader:
            report = self._run()
        reader.assert_not_called()
        self.assertTrue(all(not row['documented_followup_plans'] for row in report['table']))

    def test_bottle_rebinds_new_condition_and_window_to_current_note(self):
        text = 'Usual practice reassessment if symptoms recur; a visit is requested within 4–6 days.'
        self._native('NEW-NOTE', 'V-A', text)
        with patch.dict('os.environ', {'AGERE_DISCHARGE_FOLLOWUP_BOTTLE':'on'}):
            report = self._run()
        row = next(r for r in report['table'] if r['organization']=='H-A' and r['patient_id']=='P-101')
        plan, = row['documented_followup_plans']
        evidence, = plan['evidence']
        self.assertEqual((plan['destination'],plan['condition']),('usual practice','if symptoms recur'))
        self.assertEqual((plan['when']['start'],plan['when']['end']),('2030-04-07','2030-04-09'))
        self.assertEqual(plan['documented_statuses'],['requested'])
        self.assertEqual(plan['readers'],['discharge_bottle'])
        self.assertEqual((evidence['record_id'],evidence['quote']),('NEW-NOTE',text))
        self.assertEqual(report['summary']['documented_followup']['bottle']['original_records_reused'],1)
        self.assertIsNone(discharge_followup._bottled('Orthopedics follow-up canceled.',
                          discharge_followup._destinations('Orthopedics follow-up canceled.')))

    def test_bottle_binds_direct_surgery_recommendation_and_outpatient_disposition(self):
        entries = [
            ('Recommend follow-up with surgery within 5 days.', 'surgery', 'within 5 days', None, 'recommended'),
            ('Visit disposition: back to usual practice for reassessment if dizziness returns.',
             'usual practice', None, 'if dizziness returns', 'documented_plan'),
        ]
        for source,role,when,condition,status in entries:
            plan = discharge_followup._bottled(source,discharge_followup._destinations(source))
            self.assertEqual((plan['destination'],plan['when'],plan['condition'],plan['status'],plan['quote']),
                             (role,when,condition,status,source))
        for other in ('Surgery scheduled in 5 days.', 'Recommend against follow-up with surgery within 5 days.',
                      'Visit disposition: returned to usual practice for reassessment.',
                      'Visit disposition: back to usual practice for emergency evaluation if dizziness returns.'):
            self.assertIsNone(discharge_followup._bottled(other,discharge_followup._destinations(other)))

    def test_checked_discharge_command_keeps_its_local_result(self):
        cascade = proposers.Cascade(None, None, QUERY)
        graph, _ = transitions_of_care.route(QUERY, {}, AS_OF)
        contract = {'kind': 'checked_graph', 'graph': graph, 'executed': {'answer': {'status': 'answered'}}}
        found = (contract, {})
        name = 'discharge_plan_reader'
        with patch.object(proposers.claim_verification, 'verify', side_effect=AssertionError('unneeded second planner')):
            with patch.object(cascade, 'finish', side_effect=lambda info, tier: info):
                accepted, _ = cascade.accept([name], name, found)
        self.assertIs(accepted, contract)
        with patch.object(cascade, 'runnable', side_effect=AssertionError('unneeded hosted review')):
            self.assertEqual(cascade.second_look(['backstop_agent'], name, found), (found, name))

    def test_grounded_model_adds_missing_plan_preserving_qualifier_and_unknown_owner(self):
        text = '  Primary follow up recommended around 2030-04-15.\n'
        self._native('N2', 'V-C', text)
        proposal = {'with_whom':'','when':'DATE_1','responsible':'Primary care',
                    'condition':'', 'quote':'Primary follow up recommended around DATE_1.'}
        with patch.object(discharge_followup.local_model, 'configured', return_value='runtime'), patch.object(
                discharge_followup.local_model, 'read', return_value=((proposal,), 'completed')) as reader:
            report = self._run()
        reader.assert_called_once()
        patient = next(r for r in report['table'] if r['patient_id'] == 'P-102')
        plan, = patient['documented_followup_plans']
        self.assertEqual(plan['readers'], ['medgemma2'])
        self.assertEqual(plan['destination'], 'primary care')
        self.assertEqual(plan['when'], {'kind':'approximate_date','date':'2030-04-15','wording':'around 2030-04-15'})
        self.assertIsNone(plan['responsible_party'])
        cite, = plan['evidence']
        self.assertEqual(cite['quote'], text[cite['start']:cite['end']])

    def test_rejects_unsupported_model_destination_and_keeps_rule_on_failure(self):
        self._native('N2', 'V-C', 'Cardiology review was recommended.')
        self._outside('H1', 'H-A', 'Follow-up: PCP within 7 days.')
        proposal = {'with_whom':'surgeon','when':'in 2 weeks','responsible':'cardiology',
                    'condition':'', 'quote':'Cardiology review was recommended.'}
        with patch.object(discharge_followup.local_model, 'configured', return_value='runtime'), patch.object(
                discharge_followup.local_model, 'read', return_value=((proposal,), 'completed')):
            report = self._run()
        rows = {r['patient_id']: r for r in reversed(report['table'])}
        self.assertEqual(rows['P-102']['documented_followup_status'], 'unknown')
        self.assertTrue(any(p['destination'] == 'primary care' for r in report['table'] for p in r['documented_followup_plans']))
        with patch.object(discharge_followup.local_model, 'configured', return_value='runtime'), patch.object(
                discharge_followup.local_model, 'read', return_value=((), 'deferred')):
            deferred = self._run()
        self.assertTrue(deferred['do_not_cache'])
        self.assertEqual(transitions_of_care.answer(deferred, {'coverage':'supported_observation'}, QUERY)['status'], 'partial')
        self.assertEqual(deferred['summary']['documented_followup']['discharges_with_documented_plans'], 1)


    def test_grounded_condition_and_range_span_instructions(self):
        text = 'Usual practice reassessment if symptoms persist; a visit is requested within 7–14 days.'
        self._native('N2', 'V-C', text)
        proposal = {'with_whom':'usual practice','when':'within 7–14 days','responsible':'',
                    'condition':'symptoms persist', 'quote':text}
        with patch.object(discharge_followup.local_model, 'configured', return_value='runtime'), patch.object(
                discharge_followup.local_model, 'read', return_value=((proposal,), 'completed')):
            report = self._run()
        patient = next(r for r in report['table'] if r['patient_id'] == 'P-102')
        plan, = patient['documented_followup_plans']
        self.assertEqual(plan['condition'], 'if symptoms persist')
        self.assertEqual(plan['when']['kind'], 'window')
        self.assertEqual((plan['when']['start'], plan['when']['end']), ('2030-04-16', '2030-04-23'))

    def test_rules_link_explicit_visit_window_to_the_only_destination(self):
        self._native('N2', 'V-C', 'Follow up: Usual practice reassessment if symptoms persist; a visit is requested within 7–14 days.')
        report = self._run()
        patient = next(r for r in report['table'] if r['patient_id'] == 'P-102')
        plan, = patient['documented_followup_plans']
        self.assertEqual(plan['condition'], 'if symptoms persist')
        self.assertEqual(plan['when']['kind'], 'window')
        self.assertEqual((plan['when']['start'], plan['when']['end']), ('2030-04-16', '2030-04-23'))
        self.assertEqual(plan['readers'], ['rules'])
