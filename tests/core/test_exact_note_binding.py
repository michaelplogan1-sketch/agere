import unittest

from clinical_core.agere.tiered import exact_note, note_extraction


class ExactNoteTitle(unittest.TestCase):
    rows = [('lab','Ambulatory billing summary','DocumentReference/billing','Encounter billing'),
            ('cardio','Cardiology consult · Congestion with preserved EF','DocumentReference/consult','Interval course'),
            ('care','Care management · Discharge planning','DocumentReference/care','Baseline and supports')]

    def test_unique_requested_word_preserves_the_complete_cited_statement(self):
        passage='Home support: transportation remains available (confirmed by the caregiver); appointments still need scheduling.'
        note={'record_id':'matched-note','text':'Interview: Spoke at 14:00. '+passage+'\nOther notes are dated separately.'}
        question=('In the original 2026-09-18 note DocumentReference/transfer-v2, what did the author document about confirmed? '
                  'Include the specific finding or instruction and cite the exact note.')
        result=exact_note.literal_finding(question,note)
        self.assertEqual(result['findings'][0]['sources'],[{'record_id':'matched-note','field':'text','quote':passage}])
        self.assertIsNone(exact_note.literal_finding(question,{**note,'text':note['text']+' Transfer was confirmed Monday.'}))
        self.assertIsNone(exact_note.literal_finding(question+' Predict whether he will attend.',note))

    def test_mobility_uses_the_qualified_assessment_instead_of_a_short_summary(self):
        assessment='Ambulated in the hall with a steady gait, without an assist device or dizziness.'
        note={'record_id':'therapy','text':assessment+' The discharge summary states she was ambulating independently.'}
        question=('The original 2026-09-18 note DocumentReference/therapy-v2 refers to ambulate. '
                  'What finding or instruction did it record on that point? Cite the exact note.')
        findings=exact_note.documented_mobility(question,note)['findings']
        self.assertEqual([item['finding'] for item in findings],['“'+assessment+'”'])
        self.assertEqual(findings[0]['sources'],[{'record_id':'therapy','field':'text','quote':assessment}])
        self.assertIsNone(exact_note.documented_mobility(question+' Which prescription did she receive?',note))

    def test_local_handoff_binds_both_requested_facts(self):
        note = {'record_id':'handoff','text':'Bedside assessment and actions\n'
                'Oral intake and assisted transfers tracked. Updated electrolyte panel was sent to the admitting team.'}
        question = ('In the November 24, 2026 shift nursing handoff note, what was tracked at bedside and '
                    'what lab update was sent to the admitting team? Cite the exact note.')
        result = note_extraction.answer(question,note,[{'id':'1:2','text':note['text'].splitlines()[1]}],None,None)
        self.assertEqual(result['missing'],[])
        self.assertEqual([finding['finding'] for finding in result['findings']],
                         ['Oral intake and assisted transfers tracked.','Updated electrolyte panel was sent to the admitting team.'])
        self.assertFalse(note_extraction.requested_quotes(question+' What value was recorded?',note,None,None))

    def test_bedside_assessment_can_use_chart_identity_and_quote_both_findings(self):
        note = {'text':'Bedside assessment and actions\nNo new home medications reported. Patient is waiting with her daughter.'}
        question = ('In the November 24, 2026 note with the Bedside assessment and actions section, what did it say about '
                    'new home medications and who was waiting with her? Cite the exact note.')
        self.assertEqual(note_extraction.requested_quotes(question,note,None,None),
                         ('No new home medications reported','Patient is waiting with her daughter'))

    def test_explicit_title_distinguishes_candidates(self):
        self.assertEqual(exact_note.named_source('What did the cardiology consult document?',self.rows),'cardio')
        self.assertEqual(exact_note.named_source('What did the cardiology consult document?',iter(self.rows)),'cardio')
        self.assertIsNone(exact_note.named_source('What did the consult document?',self.rows))
        self.assertIsNone(exact_note.named_source('Compare the cardiology consult and the care management note.',self.rows))
        self.assertIsNone(exact_note.named_source('What did the cardiology consult document?',
                          [*self.rows,('other','Cardiology consult · Follow-up','DocumentReference/other','Interval course')]))

    def test_explicit_original_id_disambiguates_matching_titles(self):
        self.assertEqual(exact_note.named_source('Use DocumentReference/care for the discharge plan.',self.rows),'care')
        self.assertIsNone(exact_note.named_source('Use DocumentReference/care-copy for the discharge plan.',self.rows))

    def test_nursing_title_and_bedside_heading_resolve_the_note_together(self):
        nurse = ('bedside','Morning nursing note','DocumentReference/morning','Bedside assessment and actions\nWalked with assistance.')
        handoff = ('handoff','Nursing shift report','DocumentReference/handoff','Bedside handoff')
        unrelated = ('other','Hospital medicine progress','DocumentReference/other','Bedside assessment and actions')
        rows = [*self.rows,nurse,handoff,unrelated]
        question = 'What information about temperature and intake was recorded in the nursing bedside assessment note?'
        self.assertEqual(exact_note.named_source(question,rows),'bedside')
        self.assertIsNone(exact_note.named_source(question,rows+[('second',*nurse[1:])]))
        self.assertIsNone(exact_note.named_source(question.replace('nursing ',''),rows))
        self.assertIsNone(exact_note.named_source(question,[handoff,unrelated]))
        self.assertIsNone(exact_note.named_source(question+' Use DocumentReference/missing.',rows))

    def test_quote_from_named_document_works_without_a_date_and_ignores_same_day_notes(self):
        import json
        from pathlib import Path
        import sqlite3
        from tempfile import TemporaryDirectory

        ask = "Quote the last complete clinical sentence from original note DocumentReference/care. Give the exact note citation."
        with TemporaryDirectory() as root:
            path = Path(root)/'chart.sqlite3'
            with sqlite3.connect(path) as db:
                db.execute('CREATE TABLE record(record_id, patient_id, event_date, recorded_date, stream, payload)')
                for rid, title, text in [('chosen','care','First section. Follow up is scheduled next week.\nUnsigned heading'),
                                         ('distraction','other','Completely different observations were documented.')]:
                    db.execute("INSERT INTO record VALUES (?, 'p', '2028-01-02', '2028-01-02', 'notes', ?)",
                        (rid,json.dumps({'source_document_id':'DocumentReference/'+title,'text':text})))
            result = exact_note.answer(ask, 'p', path)
        self.assertEqual(result['answer']['status'],'answered')
        self.assertIn('Follow up is scheduled next week.',result['answer']['headline'])
        self.assertEqual(result['record_citations']['sources'][0]['source_id'],'DocumentReference/care')
