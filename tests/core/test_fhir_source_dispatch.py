"""Episode timing and dated note authority take precedence over generic clause count."""
from unittest import TestCase
from clinical_core.agere.tiered import encounter_parts, fhir_request as compiler


def route(text,day=None):
    return compiler.specialist(text,encounter_parts.requests(text),compiler.plan(text),day)


class FhirSourceDispatch(TestCase):
    def test_acute_availability_is_an_episode_question(self):
        for text in ('At the first ED assessment what was the concern, and was the ultrasound available then? Cite the initial ED note.',
                     'Which medicines were given in the ED, and what route was used? Cite the administrations.',
                     'What did the final MRI show and when was it available? Cite the report.'):
            self.assertIs(route(text),compiler.ed,text)

    def test_dated_source_can_resolve_colliding_encounters(self):
        for text in ('Did the August 20, 2030 clinic note change the medication, and what monitoring was requested? Cite the note.',
                     'What did the August 20, 2030 prescription say to take and what if I miss a meal? Cite the prescription.'):
            self.assertIs(route(text,'2030-08-20'),compiler.visit,text)

    def test_compound_and_relation_proofs_keep_their_authorities(self):
        for text in ('Which dose was given in the ED, and what was the magnesium? Cite the administration and lab.',
                     'What did the ER provider diagnose and how long should I use the brace? Cite the provider note and discharge instructions.',
                     'How often is she currently taking insulin? Cite the visit note.',
                     'What did Observation/x and the note say? Cite both.'):
            self.assertIsNone(route(text,'2030-08-20'),text)

    def test_registered_longitudinal_or_dated_source(self):
        for text in ('What is my most recent hemoglobin result? Include the date and units. Cite the source observation.',
                     'In the morning nursing note from November 24, 2026, how did she walk and what trends were handed off to the team? Cite the note.'):
            self.assertTrue(compiler.chart_wide(text, '2026-11-24'))
            self.assertIsNone(compiler.answer(text,patient='synthetic'))
        self.assertFalse(compiler.chart_wide('What did the doctor find? Cite the report and the note.', '2026-11-24'))

    def test_zero_groups_do_not_request_a_timestamp(self):
        from clinical_core.agere.clinical.request_guard import missing_parts
        result={'answer':{'table':[{'group':'a','patients':10},{'group':'b','patients':0}]}}
        parts=['Count patients','Show both groups even when zero']
        self.assertFalse(missing_parts({'request':{'parts':parts}},result))
        parts.append('When did the data arrive?')
        self.assertEqual(missing_parts({'request':{'parts':parts}},result),['Unresolved timing: '+parts[-1]])

    def test_relative_onset_and_conditional_precautions(self):
        from clinical_core.agere.clinical.request_guard import missing_parts
        def check(question,text):
            return missing_parts({'request':{'parts':['Read the note',question]}},{'answer':{'headline':text}})
        self.assertFalse(check('When did it begin?', 'The previous evening.'))
        self.assertFalse(check('When to seek help?', 'Seek care for a new symptom.'))
        self.assertTrue(check('When did it begin?', 'The patient was advised to call for worsening symptoms.'))
        self.assertTrue(check('When to contact the office?', 'Contact the office.'))
