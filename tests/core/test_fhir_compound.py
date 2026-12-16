"""Counterexamples for clause coverage, partial escalation and workflow reuse."""
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from clinical_core.agere.tiered import bottles, fhir_request as compiler, fhir_workflow as recipes, store
from clinical_core.agere.clinical import evidence_contract
from clinical_core.contracts import digest

Record=compiler.ed.Record


class CompoundTests(TestCase):
    def test_no_citation_hint_and_unrecognized_extra(self):
        needs=compiler.plan('What was the potassium? What dose of magnesium was administered?')
        self.assertEqual([n.kind for n in needs],['lab','administration'])
        needs=compiler.plan('What was the sodium? Who paid the bill?')
        self.assertEqual(needs[-1].kind,'unassigned')

    def test_does_not_infer_a_current_order_from_note_or_lab(self):
        needs=compiler.plan('Which test was ordered? Who will review it? Cite the order and note.')
        self.assertEqual([n.authority for n in needs],['ServiceRequest','DocumentReference'])
        v=compiler.visit.Visit('question','p',{})
        r=Record('r','notes','2036-02-02',dict(source_document_id='DocumentReference/n',
                 note_status='signed',text='Ordered a glucose test.'))
        compiler.resolve(v,needs[0],r,[r])
        self.assertFalse(v.sources)

    def test_retry_only_missing_report_and_preserve_other_evidence(self):
        q='What was the hemoglobin? What did the ultrasound show? Cite the lab and report.'
        a=Record('v','encounters','2035-07-07',{'type':'emergency'})
        l=Record('l','labs',a.day,dict(name='Hemoglobin',source_observation_id='Observation/l',
                                        value=11,unit='g/dL',source_fhir_status='final'))
        r=Record('r','diagnostic_test_reports',a.day,dict(name='US abdomen',source_fhir_status='final',
                    source_fhir_reference='DiagnosticReport/r',conclusion='Normal size.'))
        v=compiler.visit.Visit(q,'p',{})
        with patch.object(compiler.relations,'scans',wraps=compiler.relations.scans) as retry:
            for need in compiler.plan(q):
                compiler.resolve(v,need,a,[l,r])
            self.assertEqual([c.args[1].kind for c in retry.call_args_list],['report'])
        self.assertEqual([x['source_id']for x in v.sources],['Observation/l','Observation/l','DiagnosticReport/r'])
        self.assertFalse(v.unmet)
        self.assertIn('[3]',v.lines[-1])

    def test_time_tie_and_missing_intervention_cannot_prove_change(self):
        q='What were the calcium levels before and after replacement? When was it given? Cite both labs and MAR.'
        need=compiler.plan(q)[0]
        self.assertEqual(need.count,2)
        for later in ('12','14'):
            rows=[Record(str(i),'labs','2032-02-04',dict(name='Calcium',value=i,unit='mg/dL',
                  event_time=f'2032-02-04T{h}:00:00Z',source_fhir_status='final',source_observation_id=f'Observation/{i}'))
                  for i,h in enumerate(('12',later))]
            v=compiler.visit.Visit(q,'p',{})
            compiler.resolve(v,need,rows[0],rows)
            self.assertFalse(v.sources)
            self.assertTrue(v.unmet)

    def test_issued_date_is_not_inferred_from_collection(self):
        need=compiler.Need('lab','when was it reported','sodium',1,compiler.qualifiers('lab','when was it reported'))
        self.assertEqual(compiler.uncovered(need,[dict(source_id='Observation/l',field='value',excerpt='141')]),
                         ['source_fhir_issued_time'])

    def test_note_ranker_only_sees_the_unresolved_narrative(self):
        q='What was my BP? Who will review the results? Cite the vitals and visit note.'
        need=next(n for n in compiler.plan(q) if n.kind=='note')
        self.assertNotIn('bp',need.request)
        note=Record('n','notes','2031-03-17',dict(source_document_id='DocumentReference/n',
            note_status='signed',text='No reported chest pain. The renal clinic will review the results.'))
        v=compiler.visit.Visit(q,'p',{})
        with patch.object(compiler.visit,'extract_note',return_value=['No reported chest pain.']) as rank:
            compiler.resolve(v,need,note,[note])
            self.assertEqual(rank.call_args.args[0],need.request)
        self.assertEqual(v.steps[-1]['requested'],['owner'])
        self.assertEqual(v.sources[0]['excerpt'],'The renal clinic will review the results.')

    def test_missing_visible_claim_blocks_release_even_with_intact_ids(self):
        need=dict(id='lab_0',concept='sodium',resource_type='Observation',minimum_sources=1)
        src=dict(record_id='r',source_id='Observation/1',excerpt='140',field='value',number=1)
        finding=dict(finding='Sodium 140.',citations=[1])
        check=dict(**need,status='resolved',citation_numbers=[1],evidence_ids=['r'],source_ids=['Observation/1'],
                   citation_digest=digest([src]),finding_digest=digest([finding]))
        receipt=dict(request=dict(source_requirements=[dict(operation=compiler.OP,items=[need],scope={})]),
                     source_findings={compiler.OP:dict(scope={},items=[check])})
        data=dict(record_citations=dict(sources=[src],findings=[finding]),answer=dict(headline='Sodium 140. [1]'))
        with patch.object(evidence_contract,'_records',return_value=[('r',)]):
            self.assertFalse(evidence_contract._unmet_source_requirements(receipt,data,None))
            data['answer']['headline']='See the chart.'
            self.assertTrue(evidence_contract._unmet_source_requirements(receipt,data,None))

    @patch.dict('os.environ',{'AGERE_BOTTLED':'on'})
    @patch.object(store,'data_version',lambda:None)
    @patch.object(store,'schema_version',return_value='test1')
    def test_recipe_reexecutes_after_change_and_rejects_another_source(self,version):
        with TemporaryDirectory() as d,bottles.bind(Path(d)/'recipes.sqlite3'):
            path=Path(d)
            source=path/'semantic.sqlite3'
            need=compiler.Need('lab','value','sodium')
            def release(binding,status):
                case=dict(planner_receipt=dict(fhir_retrieval=binding),answer=dict(status='answered'),
                    evidence_contract=dict(completion_status=status,source_findings={compiler.OP:dict(
                        scope=dict(patient='subject1'),items=[dict(id='lab_0',status='resolved')])}))
                recipes.after_release(case,path)
            with patch.object(store,'path',return_value=source), closing(sqlite3.connect(source))as db:
                db.execute('CREATE TABLE record(record_id,stream,event_date,payload,patient_id)')
                db.execute("""INSERT INTO record VALUES('R','labs','2036-10-01',
                  '{"source_system":"fhir:test","source_table":"labs","value":123}','subject1')""")
                def fetch():
                    return recipes.retrieve(db,[need],'subject1',path)
                rows,cold=fetch()
                self.assertIsNone(cold['id'])
                release(cold,'partial')
                self.assertIsNone(fetch()[1]['id'])
                release(cold,'verified')
                db.execute("UPDATE record SET payload=json_set(payload,'$.value',127)")
                updated,warm=fetch()
                self.assertIsNotNone(warm['id'])
                self.assertNotEqual(updated,rows)
                self.assertIn('127',updated[0][-1])
                with patch.object(store,'path',return_value=path/'elsewhere'/'semantic.sqlite3'):
                    self.assertIsNone(recipes.retrieve(db,[need],'subject1',path/'elsewhere')[1]['id'])
                version.return_value='test2'
                self.assertIsNone(fetch()[1]['id'])
