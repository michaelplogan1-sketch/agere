"""Exercise scoped pagination and demographic collision handling on synthetic records."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, mock
import json
import sqlite3
from clinical_core.agere import citation_pages as pages
from clinical_core.agere.ingest import identity


class TestIdentityBoundaries(TestCase):
    def demo(self, values):
        g=identity._Graph('2034-01-01')
        for k, mrn in values:
            g.key(k,identity._obs(3,1,'',first='Ray',last='Lane',dob='1980-02-10',sex='M',zip='90210'))
            if mrn:
                g.link(k, mrn, 1, 'source MR')
        return g

    def test_repeated_demographics_and_third_site_bridge(self):
        g=self.demo([('fhir:alpha:a','mrn:clinic:001'),('fhir:alpha:b','mrn:clinic:002'),
                     ('fhir:beta:z','mrn:other:301')])
        uf, _, _, _, blocked=identity._resolve(g)
        self.assertNotEqual(uf.find('fhir:alpha:a'),uf.find('fhir:alpha:b'))
        self.assertGreater(blocked['same_authority_distinct_mrn'],0)

    def test_explicit_key_migration_is_preserved(self):
        g=self.demo([('fhir:alpha:a','mrn:clinic:001'),('fhir:alpha:b','mrn:clinic:002')])
        g.link('fhir:alpha:a','mrn:clinic:002',1,'explicit identifier migration')
        uf, *_=identity._resolve(g)
        self.assertEqual(uf.find('fhir:alpha:a'),uf.find('fhir:alpha:b'))


class TestPageScope(TestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(pages._saved, {}, clear=True))
        root=Path(self.enterContext(TemporaryDirectory()))
        self.ws=SimpleNamespace(dir=root)
        (root/'pipeline').mkdir()
        self.db=sqlite3.connect(root/'pipeline/semantic.sqlite3')
        self.addCleanup(self.db.close)
        self.db.executescript("""CREATE TABLE record(record_id,stream,event_date,payload,patient_id,available_date);
            CREATE TABLE meta(key,value);INSERT INTO meta VALUES ('as_of','2030-01-10');""")
        refs=[]
        for i in range(1,6):
            key=f'AGR-{i:024x}'
            row=dict(source_table='notes',patient_id='p',identity_status='matched',synthetic=True,
                     text=f'Note {i}.',note_status='signed',source_document_title='Follow-up',
                     source_document_id=f'DocumentReference/x{i}')
            self.db.execute("INSERT INTO record VALUES(?,?,?,?,?,?)",
                            (key,'notes','2029-11-15',json.dumps(row),'p','2029-11-16'))
            refs.append(dict(number=i,record_id=key,source_id=row['source_document_id'],title='Follow-up',
                             date='2029-11-15',field='text',excerpt=row['text']))
        self.db.commit()
        self.refs=refs
        self.original=dict(status='answered',release_decision=dict(decision='verified_findings',source_digest='xyz'),
                           conversation=dict(id='conv'),evidence_contract=dict(id='abc',record_citations_resolved=5),
                           headline='Finding [1] [2] [3] [4] [5]',record_citations=dict(sources=refs,
                           findings=[dict(finding='Finding',citations=[1,2,3,4,5])]),
                           local_evidence_readers=[dict(operation='documented_followup',status='aggregated')])
        self.bound=pages.scope(self.ws,'conv',False)
        self.first=pages.compact(self.ws,self.original,2,self.bound)
        self.body=dict(cursor=self.first['citation_page']['next_cursor'],conversation_id='conv')

    def test_all_pages_repeatable_and_complete(self):
        records=self.first['record_citations']['sources'][:]
        code,b=pages.next_page(self.ws,self.body,False)
        self.assertEqual(code,200)
        records.extend(b['record_citations']['sources'])
        self.assertEqual(b['record_citations'],pages.next_page(self.ws,self.body,False)[1]['record_citations'])
        code,c=pages.next_page(self.ws,dict(self.body,cursor=b['citation_page']['next_cursor']),False)
        self.assertEqual(code,200)
        self.assertIsNone(c['citation_page']['next_cursor'])
        records.extend(c['record_citations']['sources'])
        self.assertEqual(self.refs,records)
        self.assertNotIn('Note 4',json.dumps(self.first))

    def test_token_scope_and_expiry(self):
        for body,role in [(dict(self.body,conversation_id='foreign'),False),(self.body,True),
                          (dict(self.body,cursor=self.body['cursor']+'0'),False)]:
            self.assertEqual(pages.next_page(self.ws,body,role)[0],410)
        with mock.patch.object(pages.time,'monotonic',return_value=10**20):
            self.assertEqual(pages.next_page(self.ws,self.body,False)[0],410)

    def test_changed_source_invalidates_cursor(self):
        self.db.execute("DELETE FROM record")
        self.db.commit()
        self.assertEqual(pages.next_page(self.ws,self.body,False)[0],410)

    def test_partial_answers_are_never_paginated(self):
        a=dict(self.original,status='partial')
        self.assertIs(pages.compact(self.ws,a,2,self.bound),a)
