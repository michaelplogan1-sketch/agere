import sqlite3
import unittest

from clinical_core.agere.tiered import subject_evidence


class SubjectEvidence(unittest.TestCase):
    def test_bulk_reader_keeps_original_note_ids_and_overlapping_episode_links(self):
        from clinical_core.agere.tiered import selected_reading, store
        question="Whose notes document a reason they are not on an ARNI? Did they fill the same class?"
        table={'sql':'select record_id,patient_id,discharge_date from document join visits using(patient_id)',
               'columns':['record_id','patient_id','discharge_date'],
               'rows':[[str(i//2),'p',str(i)] for i in range(14)]}
        self.assertTrue(selected_reading.candidate(question,table))
        self.assertEqual(len(selected_reading.originals(table)),7)
        self.assertEqual(set(selected_reading.therapy_subjects(question)),{'arni'})
        self.assertFalse(selected_reading.candidate(question,dict(table,sql=table['sql']+' LIMIT 14')))
        self.assertFalse(selected_reading.candidate("How many notes are there?",table))
        table['rows'].append(['0','different patient','x'])
        with self.assertRaises(store.RecipeError):
            selected_reading.originals(table)

    def test_dispensing_matches_patient_class_and_each_index_discharge(self):
        from clinical_core.agere.tiered import selected_reading
        with sqlite3.connect(':memory:') as db:
            db.execute('CREATE TABLE fill(patient_id TEXT,drug_class TEXT,fill_date TEXT,fill_id TEXT)')
            db.executemany('INSERT INTO fill VALUES(?,?,?,?)',[
                ('p','arni','2029-02-15','matched'),('p','arb','2029-02-15','wrong-class'),
                ('other','arni','2029-02-15','other-person'),('p','arni','2029-06-01','outside')])
            selection={'columns':['record_id','patient_id','discharge_date'],'rows':[
                ['n','p','2029-02-01'],['n','p','2029-04-01']]}
            relation={'rows':[['n','yes','arni','explicit source wording','p','gap_reason']]}
            q='Did anyone fill that same class within 30 days after discharge?'
            out=selected_reading.linked_dispensings(q,selection,relation,{'arni':True},db)
            self.assertEqual(out['observed_same_class_fills'],1)
            self.assertEqual([row[-2] for row in out['rows']],['matched',None])
        self.assertFalse(selected_reading.therapy_subjects('Notes giving a reason they are not on an MRA or a statin'))
        self.assertTrue(selected_reading.targeted_rubric(selected_reading.therapy_subjects(
            'Notes giving a reason they are not on an MRA')).subjects['mra'].search('aldosterone antagonist'))

    def test_ambiguous_followup_keeps_note_and_discharge_and_actual_decision(self):
        from clinical_core.agere.tiered import selected_reading
        with sqlite3.connect(':memory:') as db:
            db.execute('CREATE TABLE fill(patient_id,drug_class,fill_date,fill_id)')
            db.executemany('INSERT INTO fill VALUES(?,?,?,?)',[
                ('p','mra','2029-03-01','later'),('p','arb','2029-03-01','wrong'),
                ('other','mra','2029-03-01','wrong-person')])
            table={'columns':['record_id','patient_id','discharge_date','note_date'],
                   'rows':[['n','p','2029-01-01','2029-02-01']]}
            findings={'rows':[['n','yes','mra','did not increase spironolactone','p','deferred']]}
            result=selected_reading.linked_dispensings('Was that class still dispensed in the 30 days after?',
                        table,findings,{'mra':True},db)
            self.assertEqual(result['distinct_fills_by_anchor'],{'note':1,'discharge':0})
            self.assertEqual({r[4] for r in result['rows']},{'deferred'})

    def test_original_medication_decision_preserves_negation_and_uncertainty(self):
        import re
        from clinical_core.agere.tiered import medication_decisions as decisions
        drug=re.compile(r'\bfurosemide\b',re.I)
        self.assertEqual(decisions.classify('Did not increase furosemide because dose is unclear.',drug),'deferred')
        self.assertEqual(decisions.classify('Assessment: worsening swelling; increase furosemide for 3 days.',drug),'dose_increased')
        self.assertIsNone(decisions.classify('If swelling worsens, consider increase furosemide.',drug))
        self.assertIsNone(decisions.classify('Increase metoprolol; furosemide continued.',drug))

    def test_unclear_original_is_distinct_from_failed_or_missing_reader(self):
        import json,re
        from unittest.mock import patch
        from clinical_core.agere.tiered import indexed_note_review as reader, selected_reading
        rubric=selected_reading.change_rubric({'mra':re.compile('spironolactone',re.I)})
        text='Whether to restart spironolactone is unclear.'
        docs={'n0':('original',{'text':text})}
        with patch.object(reader.models,'_claude',return_value=(json.dumps({'n0_0_mra':['source_indeterminate',text]}),{})):
            result,_=reader.resolve_group(rubric,docs,['n0'])
        self.assertEqual(result['original']['decision'],'source_indeterminate')
        self.assertTrue(rubric.valid_cached(text,result['original']))
        self.assertFalse(rubric.valid_cached('different wording',result['original']))
        with patch.object(reader.models,'_claude',return_value=('{}',{})):
            result,_=reader.resolve_group(rubric,docs,['n0'])
        self.assertNotIn('original',result)

    def test_system_one_attributed_passage_contains_the_original_text(self):
        from unittest.mock import patch
        from clinical_core.agere.tiered import selected_reading,attributed_passages as reading
        from clinical_core.agere.clinical import system_one
        rubric=selected_reading.targeted_rubric(selected_reading.therapy_subjects('Cannot take an MRA'))
        text='Spironolactone was discontinued due to an adverse effect.'
        seen=[]
        def judge(subject,fields,evidence,**kw):
            seen.append(system_one._evidence(evidence,'2030-01-01'))
            return {'steps':[],'judgments':{k:{'decided_by':'test','label':'possible' if k.startswith('n') else 'intolerance'} for k in fields}}
        with patch.object(system_one,'judge_fields',side_effect=judge):
            result,_=reading.review_batch(rubric,'question',{'r1':{'text':text,'event_date':'2029-01-01'}},'2030-01-01','ledger')
        self.assertEqual(seen[-1][0]['text'],text)
        self.assertEqual(seen[-1][0]['note_id'],'r1')
        self.assertEqual(result['r1']['findings'][0]['quote'],text)

    def test_class_language_and_cache_follow_the_actual_source_words(self):
        from clinical_core.agere.tiered import selected_reading,medication_decisions
        q='What changes to a loop diuretic or ACE inhibitor did the notes document?'
        now=selected_reading.requested_changes(q);old=selected_reading.requested_changes(q,prior_vocabulary=True)
        rubric=selected_reading.change_rubric(now,old)
        written='Begin IV loop treatment with measured urine output.'
        self.assertEqual(medication_decisions.classify(written,now['loop_diuretic']),'started')
        self.assertEqual(rubric.source_revision(written),rubric.version)
        self.assertEqual(rubric.source_revision('Continued oral furosemide.'),'source-attributed-medication-change/2')
        self.assertEqual(rubric.source_revision('Continued IV loop therapy.'),rubric.version)
        self.assertIsNone(now['loop_diuretic'].search('Loop recorder placed.'))

    def test_passage_id_binds_a_named_positive_without_regenerating_the_quote(self):
        import json,re
        from unittest.mock import patch
        from clinical_core.agere.tiered import indexed_note_review as reader,selected_reading
        rubric=selected_reading.change_rubric({'mra':re.compile('spironolactone',re.I)})
        text='Today we started spironolactone.'
        docs={'n0':('original',{'text':text})}
        with patch.object(reader.models,'_claude',return_value=(json.dumps({'n0_0_mra':'started'}),{})):
            checked,_=reader.resolve_group(rubric,docs,['n0'])
        self.assertEqual(checked['original']['findings'],[{'kind':'started','subject':'mra','quote':text}])

    def test_program_rates_keep_people_months_independent_of_discharge_counts(self):
        from clinical_core.agere.tiered import population_query as pq
        with sqlite3.connect(':memory:') as db:
            db.execute('create table enrollment(patient_id,attribution_payer_id,attribution_month)')
            db.execute('create table discharges(visit_group_id,patient_id,attribution_payer_id,attribution_month,principal_icd10)')
            db.executemany('insert into enrollment values(?,?,?)',[('a','m','2028-01'),('a','m','2028-02'),('b','n','2028-01')])
            db.executemany('insert into discharges values(?,?,?,?,?)',[('s1','a','m','2028-01','I50.2'),('s2','a','m','2028-01','I50.1'),('s3','a','m','2028-02','A41')])
            pop=pq.Population('test',dict(first_month='2028-01',last_month='2028-06',payer0='m',payer1='n'),
                              {'monthly_roster':'select * from enrollment','monthly_discharged_stay':'select * from discharges'},{},{},'')
            packet=pq.discharge_rates('By quarter, principal I50 discharges per 1000 person-months',pop,db)[0]
            self.assertEqual(packet['rows'],[['m','2028-Q1',2,2,1,1000.0],['m','2028-Q2',0,0,0,None],
                                             ['n','2028-Q1',1,0,0,0.0],['n','2028-Q2',0,0,0,None]])

    def test_diagnosis_provenance_matches_requested_basis(self):
        from clinical_core.agere.tiered.population_query import recorded_diagnosis_filter
        cols={'is_diagnosis','diagnosis_basis'}
        self.assertIn('ehr_problem_list',recorded_diagnosis_filter('recorded diabetes diagnosis',cols,'r'))
        self.assertEqual(recorded_diagnosis_filter('include recorded diabetes diagnosis or laboratory-derived evidence',cols,'r'),'')

    def test_no_document_catalog_returns_control_to_the_registered_source_reader(self):
        from clinical_core.agere.tiered import store
        with sqlite3.connect(':memory:') as db:
            self.assertEqual(store.texts(['observation-a'],db),{})
            db.execute('create table document(record_id,source,event_date)')
            db.execute("insert into document values('note','clinical_note','2026-01-01')")
            db.execute('create table record(record_id,payload)')
            db.execute("""insert into record values('note','{"text":"Source words"}')""")
            self.assertEqual(store.texts(['note'],db)['note']['text'],'Source words')

    def test_absence_belongs_to_the_selected_person_and_missing_source_stays_unknown(self):
        with sqlite3.connect(':memory:') as db:
            db.execute('create table patient(patient_id)')
            db.execute("insert into patient values ('selected')")
            db.execute('create table prescription(record_id,patient_id,drug_name,ordered_date,fill_status)')
            db.execute("insert into prescription values('other-order','other','x','2030-01-01','filled')")
            entries=subject_evidence.collect('Compare the note, prescription orders, dispensings, and lab results.',db,'selected')
            self.assertEqual(len(entries),1)
            self.assertEqual(entries[0]['rows'],[])
            self.assertEqual(entries[0]['params'],{'patient':'selected'})

    def test_large_relation_returns_complete_grouped_register_instead_of_partial_items(self):
        with sqlite3.connect(':memory:') as db:
            db.execute('create table patient(patient_id)')
            db.execute("insert into patient values ('selected')")
            db.execute('create table fill(fill_id,patient_id,drug_name,fill_date)')
            db.executemany("insert into fill values(?,'selected','x','2030-01-01')",[(i,) for i in range(37)])
            entries=subject_evidence.collect('Compare the note, prescription orders, pharmacy fills and lab results.',db,'selected')
            self.assertEqual(entries[0]['columns'],['drug_name','first_event','last_event','source_rows'])
            self.assertEqual(entries[0]['rows'],[['x','2030-01-01','2030-01-01',37]])
            self.assertTrue(entries[0]['input_only'])

    def test_zero_subset_counts_require_a_bound_membership_denominator(self):
        from clinical_core.agere.tiered.population_query import Population
        base={'columns':['eligible_people'],'rows':[[0]],'bound':True}
        population=Population('panel',{}, {'eligible_members':'select patient_id from member_month'}, {},base,'')
        self.assertIn('zero',population.empty_membership_proof())
        self.assertIn('undefined',population.empty_membership_proof())
        base['rows']=[[None]]
        self.assertIsNone(population.empty_membership_proof())
        base['rows']=[[0]]
        base['bound']=False
        self.assertIsNone(population.empty_membership_proof())
