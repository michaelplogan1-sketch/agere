"""Request-scoped SQL and reader results can be reused without retransmitting chart rows."""
import json
import sqlite3
import unittest
from unittest.mock import patch

from clinical_core.agere.clinical import ask_context
from clinical_core.agere.tiered import evidence_delivery, note_selection, store, takeover


class ScopedObservationJoin(unittest.TestCase):
    def test_complete_selection_survives_clarification_and_preserves_unknown(self):
        question = 'Which of the notes mention transportation?'
        selected = [[str(i), '2028-06-01'] for i in range(102)]
        selection = {'sql':'SELECT record_id,event_date FROM document', 'columns':['record_id','event_date'], 'rows':selected}
        docs = {'0':{'text':'No transportation issues reported.', 'source':'clinical_note'},
                '1':{'text':'No concerns reported.', 'source':'clinical_note'}}
        with sqlite3.connect(':memory:') as db, patch.object(store,'texts',return_value=docs):
            summary, _, _ = note_selection.apply({'mode':'match_words','statement':'transportation'},selection,db,question)
            relation = summary.pop('_relation')
            self.assertEqual(summary['rows'], [[102,1,1,100]])
            sql, params = evidence_delivery.bind_result_tables(
                'SELECT s.event_date, r.label, COUNT(*) FROM ask_result_1 s JOIN ask_reading_1 r USING(record_id) GROUP BY s.event_date,r.label ORDER BY r.label',
                [selection], {1:relation})
            values = db.execute(sql,params).fetchall()
            self.assertEqual(values, [('2028-06-01',None,100),('2028-06-01','no',1),('2028-06-01','yes',1)])
            with ask_context.request(None,question,source='snapshot') as state:
                ask_context.query_result(selection['sql'],{},selection['columns'],selected,['A'])
                saved = json.loads(json.dumps(state))
            with ask_context.request(None,question,saved,source='snapshot'):
                self.assertIsNone(ask_context.completed_query(selection['sql'],{},['B']))
                self.assertEqual(ask_context.completed_query(selection['sql'],{},['A'])[1],selected)
            preview=takeover.observation_packet([{'sql':sql,'params':params,'rows':[list(v) for v in values],'columns':['date','label','count']}])
            self.assertNotIn('No transportation issues',json.dumps(preview))
            self.assertIn('server_bound_bytes',json.dumps(preview))
            with self.assertRaises(store.RecipeError):
                evidence_delivery.bind_result_tables('SELECT * FROM ask_reading_1',[],{})
            with self.assertRaises(store.RecipeError):
                evidence_delivery.bind_result_tables('WITH ask_result_1 AS (SELECT 0) SELECT * FROM ask_result_1',[selection],{})

