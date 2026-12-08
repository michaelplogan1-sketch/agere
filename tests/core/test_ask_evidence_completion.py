"""Normal Ask releases verified fields and escalates only uncovered note parts."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from unittest.mock import patch

from clinical_core.agere.clinical import answer_release, ask_context
from clinical_core.agere.tiered import exact_note, medgemma_evidence


class AskEvidenceCompletionTest(TestCase):
    def setUp(self):
        directory=TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.chart=Path(directory.name)/'chart.sqlite3'
        self.note={'record_id':'AGR-123','source_id':'DocumentReference/home','date':'2029-01-01',
                   'title':'Home baseline','text':'Lives with partner. Partner can bring current bottles and the weight log.'}
        with closing(sqlite3.connect(self.chart)) as db:
            db.execute('CREATE TABLE record(record_id,patient_id,event_date,recorded_date,available_date,stream,payload)')
            for record,source,content in ((self.note['record_id'],self.note['source_id'],self.note['text']),
                                          ('AGR-456','DocumentReference/other','Lives with a sibling.')):
                db.execute('INSERT INTO record VALUES (?,?,?,?,?,?,?)',
                           (record,'p','2029-01-01','2029-01-01','2029-01-01','notes',
                            json.dumps({'source_document_id':source,'text':content})))
            db.commit()
        self.reads=[{'id':1,'sql':'SELECT record_id FROM record',
                     'columns':['record_id'],'rows':[(self.note['record_id'],)]}]

    def test_resolves_two_independent_facts_before_any_escalation(self):
        question=('According to the single note DocumentReference/home, who lives with the patient '
                  'and what two items could that person bring? Cite the exact note.')
        with (ask_context.request(None,question,source={'chart':'fixture'}) as context,
              patch.object(exact_note.models,'_claude') as hosted,
              patch.object(medgemma_evidence,'checked') as local):
            result=exact_note.resolve_note_parts(question,self.note,'p',self.chart,self.reads,[],False)
            result=answer_release.finalize(question,result,context,record_database=self.chart)
        self.assertEqual(result['answer']['status'],'answered')
        self.assertEqual(result['evidence_contract']['completion_status'],'verified')
        self.assertIn('Lives with partner',result['answer']['headline'])
        self.assertIn('current bottles and the weight log',result['answer']['headline'])
        hosted.assert_not_called()
        local.assert_not_called()

    def test_escalates_only_the_open_part_and_retains_verified_evidence_on_timeout(self):
        question=('According to the single note DocumentReference/home, who lives with the patient '
                  'and who is the emergency contact? Cite the exact note.')
        with (ask_context.request(None,question,source={'chart':'fixture'}) as context,
              patch.dict('os.environ',{'AGERE_TIERED_LOCAL':'off'}),
              patch.object(exact_note.models,'_claude',side_effect=TimeoutError) as hosted,
              patch.object(medgemma_evidence,'checked',return_value=None) as local):
            result=exact_note.resolve_note_parts(question,self.note,'p',self.chart,self.reads,[],False)
            result=answer_release.finalize(question,result,context,record_database=self.chart)
        hosted.assert_called_once()
        local.assert_called_once()
        self.assertEqual(local.call_args.args[0],'who is the emergency contact')
        sent=json.loads(hosted.call_args.args[2])
        self.assertEqual(sent['unresolved_parts'],[{'id':'note:2','request':'who is the emergency contact'}])
        self.assertEqual(result['answer']['status'],'partial')
        self.assertIn('Lives with partner',result['answer']['headline'])
        self.assertEqual(result['evidence_contract']['open_requirements'],['who is the emergency contact'])

    def test_exact_reference_is_enforced_even_when_same_patient_row_was_cited(self):
        question='Who lives with the patient in DocumentReference/home? Cite the exact note.'
        answer={'answer':{'status':'answered','headline':'Lives with a sibling.','sources':['AGR-456']}}
        with ask_context.request(None,question,source={'chart':'fixture'}) as context:
            checked=answer_release.finalize(question,answer,context,record_database=self.chart)
        self.assertEqual(checked['answer']['status'],'partial')
        self.assertEqual(checked['evidence_contract']['completion_status'],'partial')
        self.assertIn('exact source citations',checked['answer']['missing'][0])


if __name__=='__main__':
    main()
