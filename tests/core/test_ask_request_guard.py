from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from clinical_core.agere.clinical import request_guard as guard, ask_context, cost_telemetry
from clinical_core.agere.tiered import bottles, encounter_parts as slots, fhir_ed_episode as ed
from clinical_core.agere.gateway import BudgetLedger


class AskGuardTests(unittest.TestCase):
    def test_splits_same_type_and_unrecognized_question(self):
        q='When was a dose given and when is the next dose due? Who will call? Cite both records.'
        self.assertEqual(guard.parts(q),['When was a dose given','when is the next dose due','Who will call'])
        self.assertEqual(len(guard.parts('When was an order placed? When did it close?')),2)

    def test_original_part_cannot_disappear_at_handoff(self):
        receipt={'request':{'parts':['What was measured','Who is responsible'],
                  'source_requirements':[{'items':[{'part':0,'request':'What was measured'}]}]}}
        self.assertTrue(guard.missing_parts(receipt,{}))

    def test_warehouse_missing_second_statistic(self):
        receipt={'request':{'parts':['Give the mean and median','List the patients']}}
        self.assertEqual(len(guard.missing_parts(receipt,{'answer':{'headline':'Mean of 44'}})),2)

    def test_order_and_lab_are_not_interchangeable(self):
        self.assertEqual(slots.expected('both orders'),{'service'})
        r=ed.Record('r','labs','2037-01-04',dict(value=5,source_observation_id='Observation/result',
                    source_fhir_status='final',name='Calcium'))
        self.assertIn('missing magnesium',slots.obligations('Calcium and magnesium',slots.structured([r])))

    def test_clock_tie_cannot_prove_sequence(self):
        rows=[ed.Record(str(i),'labs','2037-01-04',dict(value=i,source_observation_id='Observation/'+str(i),
              event_time='2037-01-04T10:00:00Z',source_fhir_status='final',name='Glucose')) for i in (1,2)]
        self.assertIn('distinct event times',slots.obligations('Initial and repeat glucose',slots.structured(rows)))

    def test_no_learning_before_final_release_or_for_partial(self):
        with TemporaryDirectory() as root, closing((book:=bottles.Bottles(Path(root)/'book.sqlite')).db):
            with ask_context.request(None,'Which findings? When was the result?'):
                self.assertFalse(book.add('q',{},dict(ok=True),{})[0])
                self.assertEqual(len(guard.current().pending),1)
                guard.current().finish({'answer':{'status':'partial'}})
                self.assertFalse(guard.current().released)
                self.assertFalse(guard.current().pending)
                self.assertEqual(book.db.execute('SELECT count(*) FROM bottle').fetchone()[0],0)
            self.assertIsNone(guard.current())

    def test_no_model_only_bottle(self):
        with guard.request('A? B?') as state:
            state.finish({'answer':{'status':'answered'},'evidence_contract':{'completion_status':'verified'},
                          'planner_receipt':{'selection_requires_review':True}})
            self.assertFalse(state.released)

    def test_concurrent_attempts_share_one_generation_limit(self):
        with guard.request('q') as state:
            state.cap=1
            def run(i):
                try:
                    state.admit(str(i),'claude','small',.0001)
                    return 1
                except guard.LimitReached:
                    return 0
            with ThreadPoolExecutor(5) as pool:
                self.assertEqual(sum(pool.map(run,range(15))),1)
            self.assertEqual(state.denied,14)

    def test_budget_rejection_does_not_make_attempt_and_failed_calls_spend_permit(self):
        with TemporaryDirectory() as root, guard.request('question') as state:
            state.cap=.005
            journal=BudgetLedger(Path(root)/'meter.sqlite')
            with closing(journal.db):
                with self.assertRaises(guard.LimitReached):journal.reserve('over','claude','expensive',.01)
                journal.reserve('first','claude','tiny',.002)
                journal.finish('first',error='timeout')
                with self.assertRaises(guard.LimitReached):journal.reserve('again','claude','tiny',.001)
                self.assertEqual(journal.db.execute('select id from calls').fetchall(),[('first',)])

    def test_unknown_limits_fail_closed(self):
        with patch.dict('os.environ',AGERE_ASK_MAX_USD='nan'):
            with guard.request('test') as state, self.assertRaises(guard.LimitReached):
                state.admit('call','claude','small',.00001)

    def test_source_verb_does_not_swallow_a_clause(self):
        q='What rates did the analyst cite for July and who reviewed the result? Cite the review.'
        self.assertEqual(guard.parts(q),['What rates did the analyst cite for July','who reviewed the result'])
        self.assertEqual(slots.citation_hint(q),['the review'])
        self.assertEqual(guard.parts('Who signed? Cite the report. What changed?'),['Who signed','What changed'])
        self.assertEqual(guard.parts('What happened, and please cite the chart.'),['What happened'])

    def test_cannot_substitute_a_second_instruction_for_provider_note(self):
        def note(label):
            return slots.Candidate('note',None,'excerpt',[],label)
        sources=[note('ED discharge instructions'),note('After-visit summary')]
        hint='the physician note and discharge instructions'
        self.assertEqual(slots.missing_note_roles(hint,sources),['requested provider note'])
        self.assertFalse(slots.missing_note_roles(hint,sources+[note('ED provider note')]))
        self.assertIn('note',slots.expected('the after-visit summary'))

    def test_declined_destination_is_not_visit_type(self):
        from clinical_core.agere.tiered.fhir_request import requires_ed_visit
        self.assertFalse(requires_ed_visit('Which clinic did they visit rather than going to the ER?'))
        self.assertTrue(requires_ed_visit('At the ED, what was ordered instead of being sent to the other hospital?'))
        self.assertTrue(requires_ed_visit('What did the ED suggest instead of returning to the ED?'))

    def test_two_aggregates_in_separate_clauses(self):
        receipt={'request':{'parts':['What was the mean','What was the median']}}
        self.assertEqual(guard.missing_parts(receipt,{'answer':{'headline':'Mean 12'}}),
                         ['Missing statistic: median'])
        table=[{'mean_cost':12,'median_cost':6}]
        self.assertFalse(guard.missing_parts(receipt,{'answer':{'table':table}}))
