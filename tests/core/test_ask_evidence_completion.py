"""Normal Ask releases verified fields and escalates only uncovered note parts."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from unittest.mock import patch

from clinical_core.agere.clinical import answer_release, ask_context
from clinical_core.agere.tiered import exact_note, latest_observations, medgemma_evidence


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

    def test_named_reconciliation_sources_are_distinct_from_comparing_notes(self):
        self.note['text']='Reconciliation sources\nReviewed the patient’s medication list and fill history.'
        with closing(sqlite3.connect(self.chart)) as db:
            db.execute('UPDATE record SET payload=? WHERE record_id=?',
                       (json.dumps({'source_document_id':self.note['source_id'],'text':self.note['text']}),
                        self.note['record_id']))
            db.commit()
        request=('In the original note DocumentReference/home, which sources did pharmacy compare '
                 'to reconcile home medications? Cite the original note.')
        self.assertTrue(exact_note.explicitly_named(request))
        self.assertFalse(exact_note.explicitly_named('Compare the original note DocumentReference/home with the prior note.'))
        self.assertFalse(exact_note.explicitly_named(request+' Compare it with another note.'))
        with (ask_context.request(None,request,source={'chart':'fixture'}) as context,
              patch.object(exact_note.models,'_claude') as hosted):
            result=exact_note.resolve_note_parts(request,self.note,'p',self.chart,self.reads,[],False)
            result=answer_release.finalize(request,result,context,record_database=self.chart)
        self.assertEqual(result['evidence_contract']['completion_status'],'verified')
        self.assertIn('medication list and fill history',result['answer']['headline'])
        hosted.assert_not_called()

    def test_handoff_counts_explicitly_shared_trends_and_all_marked_trend_rows(self):
        self.note['text'] = (
            'Bedside assessment and actions\nWalked with assistance. '
            'Recorded overnight temperature trend and current intake for the team.\n\n'
            'Bedside trend for handoff\nOxygen saturation increased from 96% to 97%.\n'
            'Respiratory rate fell from 19 to 17 per minute.')
        with closing(sqlite3.connect(self.chart)) as db:
            db.execute('UPDATE record SET payload=? WHERE record_id=?',
                       (json.dumps({'source_document_id':self.note['source_id'],'text':self.note['text']}),
                        self.note['record_id']))
            db.commit()
        q = ('From the original note DocumentReference/home, how was the patient mobilized, '
             'and what trends were handed off to the team? Cite the exact note.')
        with (ask_context.request(None,q,source={'chart':'fixture'}) as context,
              patch.object(exact_note.models,'_claude') as hosted,
              patch.object(medgemma_evidence,'checked') as local):
            result = exact_note.resolve_note_parts(q,self.note,'p',self.chart,self.reads,[],False)
            result = answer_release.finalize(q,result,context,record_database=self.chart)
        for fact in ('Walked with assistance','overnight temperature trend and current intake',
                     'increased from 96% to 97%','fell from 19 to 17'):
            self.assertIn(fact,result['answer']['headline'])
        parts = result['evidence_contract']['source_findings']['named_note_parts']['items']
        self.assertEqual([item['evidence_fields'] for item in parts],[['text'],['text']])
        hosted.assert_not_called()
        local.assert_not_called()
        self.assertEqual(exact_note.handoff_trends('Why was the team told about these trends?',self.note),[])
        from clinical_core.agere.clinical.evidence_contract import note_parts
        natural = 'In the morning nursing note from November 24, 2026, how did she walk and what trends were handed off to the team? Cite the note.'
        self.assertEqual([part['request'] for part in note_parts(natural)],
                         ['how did she walk', 'what trends were handed off to the team'])

    def test_date_ordinals_respect_order_of_mention_and_scope(self):
        start = 'Read my two hemoglobin measurements dated 2021-05-13 and 2024-07-23.'
        suffix = ' Give both readings and their units. Did the second value rise or fall? Cite both original observations.'
        bind = latest_observations._dated_scope
        self.assertTrue(bind(start+suffix, None).compare)
        self.assertIsNone(bind(start.replace('2021-05-13 and 2024-07-23','2024-07-23 and 2021-05-13')+suffix,None))
        self.assertIsNone(bind(start+suffix+' What caused the decline?',None))

    def test_lab_display_variants_keep_distinct_event_clocks_and_extra_requests(self):
        bind=latest_observations.bind
        dated=latest_observations.dated_lab_scope
        self.assertEqual(bind('Find my latest sodium. Give the recorded date, measurement and unit. Cite the original observation.'),
                         ['sodium'])
        self.assertIsNone(bind('Find my latest sodium. Give the specimen received date. Cite the original observation.'))
        self.assertIsNone(bind('Find my latest sodium. Give the recorded date and recommend an intervention.'))
        self.assertEqual(dated('Read the original sodium measurement dated 2029-01-01. Cite the observation.',None),
                         ('2029-01-01',False,[('sodium',None)]))


if __name__=='__main__':
    main()
