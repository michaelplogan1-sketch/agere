import hashlib
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from clinical_core.agere.clinical import chart_follow_through as follow


class ChartFollowThrough(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.chart = self.make_chart('synthetic-1', 'DocumentReference/transfer-note-v2')

    def make_chart(self, patient, reference, *, signed=True, later=False):
        path = self.directory / f'{patient}.sqlite3'
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript("""
                CREATE TABLE record(record_id, patient_id, stream, event_date, payload);
                CREATE TABLE appointment(appointment_id, patient_id, scheduled_date);
            """)
            note = {'encounter_id': 'fixture-enc', 'source_document_id': reference,
                    'note_type': 'discharge_summary', 'note_status': 'signed' if signed else 'superseded',
                    'text': 'Discharge Date: 2026-08-05\n\nFollow-up:\n'
                            'Follow up with Dr. Sandhu at Maple Primary Care within 4 days.\n\nSigned.'}
            db.executemany('INSERT INTO record VALUES (?,?,?,?,?)', [
                ('fixture-row', patient, 'notes', '2026-08-06', json.dumps(note)),
                ('original-stay', patient, 'encounters', '2026-08-04',
                 json.dumps({'encounter_id': 'fixture-enc', 'status': 'completed'})),
            ])
            if later:
                db.execute("INSERT INTO appointment VALUES ('visit-from-source',?, '2026-08-08')", (patient,))
        return SimpleNamespace(chart=path, patient=patient, registered=True, reference=reference,
                               identity=hashlib.sha256(path.read_bytes()).hexdigest(),
                               continuations=self.directory/'chart-conversations'/patient)

    def start(self, chart=None):
        chart = chart or self.chart
        return follow.advance(chart, {'chart_source_sha256': chart.identity, 'action': 'start',
                                     'reference': chart.reference})

    def event(self, task, action, chart=None, request_id=None):
        chart = chart or self.chart
        return follow.advance(chart, {'chart_source_sha256': chart.identity, 'action': action,
                                     'task_id': task['id'], 'revision': task['revision'],
                                     'request_id': request_id or f'test-revision-{task["revision"]}'})

    def open_conversation(self):
        return self.event(self.event(self.start(), 'allow'), 'open_conversation')

    def test_independent_mock_attendance_references_the_booked_slot(self):
        started = self.start()
        self.assertEqual(self.start(), started)
        self.assertEqual(started['plan']['due_date'], '2026-08-09')
        self.assertEqual(started['plan']['reference'], self.chart.reference)
        with self.assertRaises(ValueError):
            self.event(started, 'book_mock_slot')
        reply = self.event(self.event(started, 'allow'), 'open_conversation')
        requested = self.event(reply, 'request_booking')
        booked = self.event(requested, 'book_mock_slot')
        self.assertEqual(self.event(requested, 'book_mock_slot'), booked)
        self.assertNotIn('outcome', booked['events'][-1])
        attended = self.event(booked, 'receive_mock_attendance')
        self.assertEqual(attended['stage'], 'attendance_confirmed')
        self.assertEqual(attended['events'][-1]['outcome']['appointment_id'],
                         booked['events'][-1]['appointment']['id'])
        self.assertFalse(attended['external_dispatch_performed'])
        with self.assertRaises(ValueError):
            self.event(requested, 'report_barrier')

    def test_patient_report_needs_a_separate_acknowledged_handoff(self):
        reply = self.open_conversation()
        reported = self.event(reply, 'report_outside_visit')
        self.assertEqual(reported['stage'], 'outside_reported')
        self.assertNotIn('outcome', reported['events'][-1])
        handoff = self.event(reported, 'request_team_review')
        self.assertEqual(handoff['stage'], 'handoff_requested')
        self.assertEqual(self.event(handoff, 'acknowledge_team_handoff')['stage'], 'handed_off')

    def test_clinical_concern_stops_booking_and_requires_acknowledgment(self):
        handoff = self.event(self.open_conversation(), 'raise_clinical_issue')
        self.assertEqual(handoff['stage'], 'handoff_requested')
        self.assertNotIn('book_mock_slot', {a['id'] for a in handoff['next_actions']})
        self.assertEqual(self.event(handoff, 'acknowledge_team_handoff')['stage'], 'handed_off')

    def test_wrong_patient_and_opt_out(self):
        task = self.open_conversation()
        other = self.make_chart('synthetic-2', 'DocumentReference/other-note-v3')
        with self.assertRaises(PermissionError):
            self.event(task, 'request_booking', other)
        stopped = self.event(task, 'opt_out')
        self.assertEqual(stopped['stage'], 'opted_out')
        with self.assertRaises(PermissionError):
            self.start()

    def test_permission_expiry_and_corrected_chart_block_progress(self):
        task = self.event(self.start(), 'allow')
        with patch.object(follow, 'datetime', wraps=follow.datetime) as clock:
            clock.now.return_value = follow.datetime.fromisoformat(task['permission_expires_at'])
            with self.assertRaises(PermissionError):
                self.event(task, 'open_conversation')
        with closing(sqlite3.connect(self.chart.chart)) as db, db:
            db.execute("UPDATE record SET payload=json_set(payload,'$.note_status','superseded') WHERE stream='notes'")
        with self.assertRaisesRegex(ValueError, 'source changed'):
            self.event(task, 'open_conversation')
        self.chart.identity = hashlib.sha256(self.chart.chart.read_bytes()).hexdigest()
        with self.assertRaisesRegex(ValueError, 'current source binding'):
            self.event(task, 'open_conversation')
        with self.assertRaisesRegex(ValueError, 'requires source review'):
            self.start()

    def test_superseded_or_already_scheduled_plan_does_not_open_a_task(self):
        for chart in (self.make_chart('source-old', 'DocumentReference/corrected-v1', signed=False),
                      self.make_chart('source-booked', 'DocumentReference/other-booked-v2', later=True)):
            with self.subTest(chart=chart.patient), self.assertRaisesRegex(ValueError, 'requires source review'):
                self.start(chart)

    def test_bottle_rebinds_abbreviation_and_adjacent_clinic_on_new_values(self):
        for text, clinic, timing in (
            ('F/u w/ Dr. Green at Beech Family Health in 3 wks for review.', 'Beech Family Health', 'in 3 wks'),
            ('Follow up with Dr. Rios within 6 days. Walnut Internal Medicine. Ride offered.',
             'Walnut Internal Medicine', 'within 6 days'),
        ):
            source = 'Follow-up:\n' + text
            with self.subTest(text=text):
                self.assertIsNone(follow._plan(source, '2026-07-02', bottle=False))
                plan = follow._plan(source, '2026-07-02', bottle=True)
                self.assertEqual((plan['reader'], plan['clinic'], plan['timing']), (follow.BOTTLE, clinic, timing))
                self.assertIn(plan['quote'], source)

    def test_condition_and_nonadjacent_clinic_need_review(self):
        for text in (
            'Follow up with Dr. Rios within 6 days. Symptoms improved. Walnut Internal Medicine.',
            'Follow up with Dr. Green at Beech Family Health within 2 days if symptoms recur.',
            'Prior follow-up with Dr. Rios within 6 days. Walnut Internal Medicine.',
        ):
            self.assertIsNone(follow._plan('Follow-up:\n'+text, '2026-07-02', bottle=True))

    def test_conflicting_date_and_prearranged_follow_up_remain_citable(self):
        with closing(sqlite3.connect(self.chart.chart)) as db, db:
            text = ('Discharge Date: 2026-08-05\n\nFollow-up already arranged.\n\n'
                    'Follow-up:\nFollow up with Dr. Sandhu at Maple Primary Care tomorrow, 2026-08-07.')
            db.execute("UPDATE record SET payload=json_set(payload,'$.text',?) WHERE stream='notes'", (text,))
        self.chart.identity = hashlib.sha256(self.chart.chart.read_bytes()).hexdigest()
        plan, answer = follow.answer(self.chart, 'Simulate follow-up from the discharge note.')
        self.assertIn('tomorrow, 2026-08-07', plan['quote'])
        self.assertIn('disagrees with the relative timing', answer)
        self.assertEqual(plan['arranged']['quote'], 'Follow-up already arranged')
        self.assertFalse(follow.bookable(plan))
        with self.assertRaisesRegex(ValueError, 'requires source review'):
            self.start()

    def test_abbreviated_hours_and_untimed_instructions_keep_their_source_wording(self):
        short = 'Follow-up:\nPatient to see Dr. Duarte at Maple Pediatrics w/in 72 hrs.'
        plan = follow._plan(short, '2026-08-05', bottle=True)
        self.assertEqual((plan['due_date'], plan['timing']), ('2026-08-08', 'w/in 72 hrs'))
        untimed = 'Follow-up:\nFollow up with Dr. Duarte at Maple Pediatrics. Bring a medication list.'
        plan = follow._plan(untimed, '2026-08-05', bottle=True)
        self.assertEqual(plan['quote'], 'Follow up with Dr. Duarte at Maple Pediatrics')
        self.assertIsNone(plan['due_date'])


if __name__ == '__main__':
    unittest.main()
