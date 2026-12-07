import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from clinical_core.agere.clinical import ask_context
from clinical_core.agere.pilot_exhibit import PilotExhibit
from clinical_core.agere.tiered import app


class ChartContinuation(unittest.TestCase):
    def test_timeout_retains_original_snapshot_rows_and_one_user_reply(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chart = root / 'chart.sqlite3'
            with sqlite3.connect(chart) as db:
                db.execute('CREATE TABLE patient(patient_id TEXT)')
                db.execute("INSERT INTO patient VALUES('SYN-DEMO')")
            atlas = root / 'atlas.html'
            atlas.write_text('study')
            def asset(file):
                return {'file':file.name,'sha256':hashlib.sha256(file.read_bytes()).hexdigest()}
            manifest = root / 'manifest.json'
            manifest.write_text(json.dumps({'kind':'agere-synthetic-pilot/1','chart':asset(chart),'atlas':asset(atlas)}))
            pilot = PilotExhibit(manifest,runtime=root)
            cohort = ['SYN-DEMO']
            question = 'What information was recorded about my visit?'
            sql = 'SELECT patient_id FROM patient'
            def interrupted(stack, query, cohort):
                with sqlite3.connect(chart.as_uri()+'?mode=ro',uri=True) as db:
                    rows = db.execute(sql).fetchall()
                ask_context.query_result(sql, {}, ['patient_id'], rows, cohort)
                raise TimeoutError('reader timeout')
            def asks_for_date(stack, query, cohort):
                interrupted_row = [[cohort[0]]]
                ask_context.query_result(sql,{},['patient_id'],interrupted_row,cohort)
                return {'answer':{'status':'clarify','headline':'Which visit do you mean?'},
                        'clarification_checkpoint':{'calls':[],'pause':{'request':{
                            'slot':'intended_reading','question':'Which visit do you mean?',
                            'options':[{'id':'may','label':'May','meaning':'Use the appointment in May.'},
                                       {'id':'june','label':'June','meaning':'Use the appointment in June.'}]}}}}
            with patch.object(app,'_single',side_effect=asks_for_date):
                card = pilot.ask({'question':question})['clarification']
            self.assertEqual(card['question'],'Which visit do you mean?')
            pick = {'conversation_id':card['conversation_id'],'clarification_id':card['id'],'response':{'option_id':'may'}}
            with patch.object(app,'_single',side_effect=interrupted):
                pause = pilot.ask({'question':question})
            self.assertEqual(pause['status'],'unfinished')
            pending = pause['clarification']
            payload = {'conversation_id':pending['conversation_id'],'clarification_id':pending['id'],
                       'response':{'text':'Use the appointment in May.'}}
            with self.assertRaises(ValueError):
                pilot.ask({**payload,'conversation_id':'chart-another'})
            def recovered(stack, query, cohort):
                self.assertEqual(ask_context.current()['original_question'],question)
                self.assertEqual(ask_context.current()['source'],{'chart_sha256':pilot.identity})
                self.assertIn('appointment in May',query)
                self.assertEqual(ask_context.completed_query(sql,{},cohort),(['patient_id'],[['SYN-DEMO']]))
                return {'answer':{'status':'answered','headline':'The original chart is open.'}}
            with patch.object(app,'_single',side_effect=recovered) as resolved:
                self.assertEqual(pilot.ask(pick)['status'],'answered')
                pilot.ask(pick)
                self.assertEqual(resolved.call_count,1)
            with patch.object(app,'_single',side_effect=recovered) as step:
                result=pilot.ask(payload)
                self.assertEqual(result['status'],'answered')
                self.assertEqual(pilot.ask(payload),result)
                self.assertEqual(step.call_count,1)

    def test_single_call_requires_the_whole_snapshot_and_bound_citations(self):
        from clinical_core.agere.tiered import complete_chart
        with sqlite3.connect(':memory:') as db:
            db.executescript("""CREATE TABLE patient(patient_id); INSERT INTO patient VALUES('p');
                CREATE TABLE meta(key,value); INSERT INTO meta VALUES('as_of','2030-05-01');
                CREATE TABLE record(record_id,patient_id,payload,stream,event_date);
                INSERT INTO record VALUES('r','p','{"text":"Observed note"}','notes','2030-04-01');""")
            prepared = complete_chart.packet(db,'p')
            self.assertIn('Observed note', prepared[0])
            step={'seconds':1,'usd':0.01,'model':'example'}
            with patch.object(complete_chart.models,'_claude',return_value=('{"status":"answered","answer":"Observed note","sources":["r"]}',step)) as transport:
                answer=complete_chart.answer('What was recorded?',prepared,['p'])
                self.assertEqual(answer['answer']['evidence_tables'][0]['rows'],[['r','notes','2030-04-01']])
                self.assertEqual(transport.call_count,1)
            with patch.object(complete_chart.models,'_claude',return_value=('{"status":"answered","answer":"Example","sources":["wrong"]}',step)) as transport:
                result=complete_chart.answer('What was recorded?',prepared,['p'])
                self.assertEqual(result['answer']['headline'],'Example')
                table=result['answer']['evidence_tables'][0]
                self.assertIn('Complete chart',table['title'])
                self.assertNotIn('wrong',str(table['rows']))
                self.assertEqual(transport.call_count,1)
            db.execute("UPDATE record SET payload=?", (json.dumps({'text':'x'*20000}),))
            self.assertIsNone(complete_chart.packet(db,'p'))
            db.execute("UPDATE record SET payload=?", (json.dumps({'text':'abc','text_chars':19}),))
            self.assertIsNone(complete_chart.packet(db,'p'))
            db.execute("UPDATE record SET payload='{}',patient_id='other'")
            self.assertIsNone(complete_chart.packet(db,'p'))
