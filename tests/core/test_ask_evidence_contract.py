import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from clinical_core.agere.clinical import answer_release, ask_context, evidence_contract


class EvidenceContractTest(unittest.TestCase):
    def setUp(self):
        self.storage=TemporaryDirectory()
        self.addCleanup(self.storage.cleanup)
        self.path=Path(self.storage.name)/'semantic.sqlite3'
        self.question=('For patient AGP-123456789012, report claim headers for service dates '
                       'from 2030-05-01 through 2030-05-07 available by 2030-05-10. Cite exact source records.')
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                CREATE TABLE patient(patient_id TEXT);
                INSERT INTO patient VALUES ('AGP-123456789012'), ('AGP-123456789013');
                CREATE TABLE record(record_id TEXT, patient_id TEXT, available_date TEXT, payload TEXT);
                INSERT INTO record VALUES ('AGR-future','AGP-123456789012','2030-05-11','{}'),
                                          ('AGR-other','AGP-123456789013','2030-05-04','{}');
                CREATE TABLE retired_source_record(record_id TEXT, patient_id TEXT, available_date TEXT);
                INSERT INTO retired_source_record VALUES ('AGR-original','AGP-123456789012','2030-05-06');
            """)
        self.source={'source_digest':'received-version'}

    def test_bound_scope_and_findings_travel_to_fallback_and_release(self):
        with ask_context.request(None,self.question,source=self.source) as context:
            contract=context['evidence_contract']
            self.assertTrue(evidence_contract.check_scope(contract, cutoff='2030-05-11'))
            self.assertTrue(evidence_contract.check_scope(contract,start='2030-05-01',end='2030-05-08'))
            self.assertEqual(evidence_contract.fallback_cohort(contract,self.path,self.question,None),['AGP-123456789012'])
            self.assertFalse(ask_context.bind_execution_scope('claim_header', patient='AGP-123456789012',
                  start='2030-05-01',end='2030-05-07',cutoff='2030-05-10',evidence_grain='header'))
            checklist=ask_context.evidence_checklist('claims',{'grain':'header'},[
                {'request':'claim headers','status':'supported','evidence_ids':['AGR-original']}],cohort=['AGP-123456789012'])
            handoff=json.loads(ask_context.model_context(['AGP-123456789012']).split('\n',1)[1])
            self.assertEqual(handoff['evidence_contract']['id'],checklist['evidence_contract_id'])
            out=answer_release.finalize(self.question,{'answer':{'status':'answered','headline':'One received claim.',
                                        'sources':['AGR-original']}},context,record_database=self.path)
            self.assertEqual(out['answer']['status'],'answered')
            self.assertEqual(out['evidence_contract']['record_citations_resolved'],1)
            self.assertEqual(out['evidence_contract']['scope_status'],'checked')
            self.assertEqual(out['evidence_contract']['source_findings']['claims']['scope'],{'grain':'header'})

    def test_wrong_patient_and_late_source_are_withheld_everywhere(self):
        with ask_context.request(None,self.question,source=self.source) as context:
            for source in ('AGR-other','AGR-future'):
                with self.subTest(source=source):
                    out=answer_release.finalize(self.question,{'answer':{'status':'answered','headline':'Wrong scope',
                        'sources':[source]}, 'planner_receipt':{'private_rows':[source]}, 'action_context':{'id':source}},
                        context,record_database=self.path)
                    self.assertEqual(out['answer']['status'],'partial')
                    self.assertEqual(out['evidence_contract']['scope_status'],'conflict')
                    self.assertNotIn(source,json.dumps(out))
                    self.assertFalse(out['clinical_execution_authorized'])

    def test_population_comparisons_do_not_force_single_patient(self):
        question='Compare patient AGP-123456789012 with all patients in the cohort.'
        contract=evidence_contract.build(question,self.source)
        self.assertIsNone(evidence_contract.fallback_cohort(contract,self.path,question,None))

    def test_late_record_in_fallback_evidence_table_withholds_whole_answer(self):
        with ask_context.request(None,self.question,source=self.source) as context:
            table={'columns':['source_record_id','paid_dollars'],
                   'rows':[['AGR-original',100],['AGR-future',-100]]}
            self.assertTrue(evidence_contract.fallback_table_exceeds_cutoff(
                context['evidence_contract'],table['columns'],table['rows'],database=self.path))
            out=answer_release.finalize(self.question,{'answer':{'status':'answered',
                'headline':'Net $0','sources':[],'evidence_tables':[table]}},context,record_database=self.path)
            self.assertEqual(out['release_decision']['decision'],'evidence_scope_conflict')
            self.assertNotIn('AGR-future',json.dumps(out))
            self.assertNotIn('Net $0',json.dumps(out))

    def test_release_checks_available_date_even_without_a_record_id(self):
        with ask_context.request(None,self.question,source=self.source) as context:
            columns=['available_date','event_date','net']
            self.assertTrue(evidence_contract.fallback_table_exceeds_cutoff(
                context['evidence_contract'],columns,[('2030-05-11','2030-05-06',123)]))
            self.assertFalse(evidence_contract.fallback_table_exceeds_cutoff(
                context['evidence_contract'],columns,[('2030-05-10','2030-05-12',123)]))
