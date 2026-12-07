import time
import unittest
from pathlib import Path
from unittest.mock import patch

from clinical_core.agere.clinical import ask_context
from clinical_core.agere.tiered import finding_session, investigation_tools, takeover


class FindingSessionTest(unittest.TestCase):
    def test_unread_source_is_repaired_without_repeating_existing_read(self):
        question = "Which conditions were recorded? What was the last lab?"
        tables = [dict(sql="SELECT value FROM lab", columns=["value"], rows=[[16]], source="lab")]
        def query(action):
            self.assertEqual(action["sql"], "SELECT code FROM condition")
            tables.append(dict(sql=action["sql"], columns=["code"], rows=[["example"]]))

        lab = dict(parts=[2],text="The last lab was 16.",tables=[1],sources=["lab"])
        diagnosis = dict(parts=[1],text="The chart records example.",tables=[1],sources=["condition"],display=[1])
        def analyst(model, system, prompt, **kw):
            root = Path(kw["investigation_session"])
            def call(name, **args):
                return investigation_tools.call(root,name,args)
            review = call("deliver", findings=[lab,diagnosis],open=[])
            self.assertEqual(review["status"],"continue")
            self.assertIn("does not include condition",review["needs"][0])
            reads=call("query",queries=["SELECT code FROM condition"])
            self.assertEqual(reads[0]["sources_read"],["condition"])
            self.assertEqual(review["rejected"][0]["finding"],2)
            final=call("deliver",replace=[2],findings=[dict(diagnosis,tables=[2],display=[2])],open=[])
            self.assertEqual(final["status"],"accepted")
            return "done",dict(model=model,usd=.001,tokens=20,provider_turns=4)

        with ask_context.request(None,question,source={"snapshot":"test"}), patch.object(finding_session.models,"_claude",side_effect=analyst) as transport:
            answer=finding_session.solve(question,schema={"lab":"lab(value)","condition":"condition(code)"},
                       guide="",results=tables,inherited=0,prepared=tables[:1],steps=[],documents=[],passages={},
                       packet=takeover.observation_packet,execute=query,open_records=lambda ids:[],may_ask=True,
                       started=time.monotonic(),deadline=time.monotonic()+15,max_steps=4,context={},notes=[])
            self.assertEqual(transport.call_count,1)
            self.assertEqual(answer["model_query_count"],1)
            self.assertFalse(answer["missing_output"])
            self.assertEqual(answer["evidence_tables"][0]["rows"],[["example"]])
            self.assertIn("last lab was 16",answer["text"])
            self.assertTrue(ask_context.current()["observations"][-1]["evidence"]["complete"])

    def test_independent_review_repairs_a_plausible_wrong_record_grain(self):
        question = 'How many encounters were recorded, and how many distinct patients had one?'
        rows = [dict(sql='SELECT count(*) encounters, count(DISTINCT patient_id) people FROM visit_group',
                     columns=['encounters', 'people'], rows=[[13, 10]], source='visit_group')]
        wrong = dict(parts=[1], text='There were 13 encounters for 10 patients.', tables=[1], sources=['visit_group'])
        corrected = dict(parts=[1], text='There were 18 encounters for 10 patients.', tables=[2],
                         sources=['encounter'], display=[2])

        def execute(action):
            rows.append(dict(sql=action['sql'], columns=['encounters', 'people'], rows=[[18, 10]]))

        def review(findings, results, passages):
            if findings[0]['tables'] == [1]:
                return {'decision': 'repair', 'issues': [
                    {'finding': 1, 'request': 'How many encounters were recorded', 'reason': 'Use encounter rows.'}]}
            return {'decision': 'accept', 'issues': []}

        def analyst(model, system, prompt, **kwargs):
            root = Path(kwargs['investigation_session'])
            first = investigation_tools.call(root, 'deliver', {'findings': [wrong], 'open': []})
            self.assertEqual(first['rejected'][0]['finding'], 1)
            investigation_tools.call(root, 'query', {
                'queries': ['SELECT count(*) encounters, count(DISTINCT patient_id) people FROM encounter']})
            final = investigation_tools.call(root, 'deliver', {'replace': [1], 'findings': [corrected], 'open': []})
            self.assertEqual(final['status'], 'accepted')
            return 'done', dict(model=model, usd=.001, tokens=20)

        with ask_context.request(None, question, source={'snapshot':'test'}), patch.object(
                finding_session.models, '_claude', side_effect=analyst):
            answer = finding_session.solve(
                question, schema={'visit_group':'visit_group(patient_id)', 'encounter':'encounter(patient_id)'},
                guide='', results=rows, inherited=0, prepared=rows[:1], steps=[], documents=[], passages={},
                packet=takeover.observation_packet, execute=execute, open_records=lambda ids: [], may_ask=True,
                started=time.monotonic(), deadline=time.monotonic()+15, max_steps=4, context={}, notes=[],
                review_delivery=review)
        self.assertEqual(answer['evidence_tables'][0]['rows'], [[18, 10]])
        self.assertEqual([review['decision'] for review in answer['delivery_reviews']], ['repair', 'accept'])
        self.assertFalse(answer['missing_output'])

    def test_unavailable_review_withholds_unreviewed_claim(self):
        question = 'How many patients were contacted?'
        rows = [dict(sql='SELECT count(*) FROM outreach', columns=['count'], rows=[[24]], source='outreach')]
        proposal = dict(parts=[1], text='24 patients were contacted.', tables=[1], sources=['outreach'])

        def analyst(model, system, prompt, **kwargs):
            response = investigation_tools.call(Path(kwargs['investigation_session']), 'deliver',
                                                {'findings':[proposal], 'open':[]})
            self.assertEqual(response['status'], 'review_unavailable')
            return 'done', dict(model=model, usd=.001, tokens=20)

        with ask_context.request(None, question, source={'snapshot':'test'}), patch.object(
                finding_session.models, '_claude', side_effect=analyst):
            answer = finding_session.solve(
                question, schema={'outreach':'outreach(patient_id)'}, guide='', results=rows, inherited=0,
                prepared=rows[:1], steps=[], documents=[], passages={}, packet=takeover.observation_packet,
                execute=lambda action: None, open_records=lambda ids: [], may_ask=True,
                started=time.monotonic(), deadline=time.monotonic()+15, max_steps=4, context={}, notes=[],
                review_delivery=lambda *args: {'decision':'unavailable','issues':[]})
        self.assertIn('Independent review', answer['missing_output'])
        self.assertNotIn('24', answer['text'])
