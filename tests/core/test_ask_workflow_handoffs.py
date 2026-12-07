"""Offline regression fixtures for Ask. No provider or warehouse benchmark is invoked."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from clinical_core.agere.clinical import ask_context, hba1c_cohort
from clinical_core.agere.clinical.workflow_contract import analysis_clause, artifact_request
from clinical_core.agere.tiered import bound_evidence as bound


class AskHandoffs(unittest.TestCase):

    def test_nested_count_cannot_count_the_whole_roster_for_the_last_gap(self):
        from clinical_core.agere.tiered import member_gap_review as gaps
        sql = gaps.count_query(1,1)
        with sqlite3.connect(':memory:') as db:
            db.executescript("""CREATE TABLE roster_conditions(patient_id,icd10);
                INSERT INTO roster_conditions VALUES ('A','N18.4'),('A','N18.4'),('B','N18.4'),('C','N18.4'),('D','X');
                CREATE TABLE roster_fill_history(patient_id,drug_class,fill_date,supply_end);
                INSERT INTO roster_fill_history VALUES ('A','s','2025-01-01','2025-02-01');
                CREATE TABLE roster_visit_history(patient_id,status,attending_specialty,event_date,available_date);
                INSERT INTO roster_visit_history VALUES ('B','completed','N','2025-01-12','2025-01-20');""")
            params={'condition_cutoff':'2025-01-31','gap_visit_start':'2025-01-01','gap_code0':'N18.4',
                    'gap_class':'s','gap_specialty0':'N'}
            self.assertEqual(db.execute(sql,params).fetchall(), [(3,2,1)])
            wrong=sql.replace('FROM fill_gap EXCEPT','FROM qualified EXCEPT')
            wrong_rows=db.execute(wrong,params).fetchall()
            self.assertEqual(wrong_rows,[(3,2,2)])
            table={'rows':wrong_rows,'analysis_sql':wrong,'params':params,
                   'nested_member_gaps':{'icd10':['N18.4'],'specialties':['N'],'drug_class':'s'}}
            self.assertFalse(gaps.review('Nested counts',table,'2025-01-31',[])['accepted'])

    def test_prescription_completion_does_not_take_an_additional_intent(self):
        from clinical_core.agere.tiered.chart_packets import order_fields_only
        example='What prescription instructions were recorded and was it dispensed?'
        self.assertTrue(order_fields_only(example))
        self.assertFalse(order_fields_only(example+' Can I stop taking it?'))
        self.assertFalse(order_fields_only(example+' What did the pharmacist recommend?'))

    def test_written_calendar_date_must_be_present_as_a_whole(self):
        from clinical_core.agere.tiered.narrative import observed_dates
        dates = observed_dates('5/28/2019 through 5/27/2020, plus ambiguous 5/6/2022')
        self.assertEqual(dates, {'2019-05-28','2020-05-27'})

    def test_terminology_edition_is_not_a_patient_count(self):
        from clinical_core.agere.tiered.narrative import finding_numbers
        self.assertEqual(finding_numbers('ICD-10 identified 2 members.'), {'2'})
        self.assertEqual(finding_numbers('ICD-10 identified 10 members.'), {'10'})

    def test_calendar_boundaries_use_only_executed_date_comparisons(self):
        from clinical_core.agere.tiered import narrative
        result = {'sql':"""WITH unused AS (SELECT * FROM visit WHERE event_date='2025-05-05')
            SELECT count(*) FROM visit WHERE event_date BETWEEN '2028-11-01' AND :cutoff
            AND status != '2029-10-29' /* not a date filter: 2029-10-28 */""",
            'params':{'cutoff':'2029-10-31','unused':'2029-10-30'}}
        self.assertEqual(narrative.query_boundary_dates(result), {'2028-11-01','2029-10-31'})
        written = '8 visits from 2028-11-01 to 2029-10-31, snapshot 2030-05-27. A claimed visit on 2029-11-01.'
        self.assertEqual(narrative.unsupported_dates(written, ['2030-05-27'], [result]), ['2029-11-01'])
        self.assertEqual(narrative.finding_numbers(narrative.ISO_DAY.sub(' ',written)), {'8'})
        monthly = {'sql':'SELECT count(*) FROM roster WHERE attribution_month=:month', 'params':{'month':'2029-10'}}
        self.assertEqual(narrative.unsupported_dates('2029-10 roster, claimed 2028-10',[],[monthly]), ['2028-10'])

    def test_order_summary_requires_one_order_and_explicit_source_exclusion(self):
        from clinical_core.agere.tiered import chart_packets
        with sqlite3.connect(':memory:') as db:
            db.executescript("""CREATE TABLE meta(key,value);
                INSERT INTO meta VALUES ('version','epic-smart-patient-r4/1'),('coverage','Orders. Fills were not requested.');
                CREATE TABLE record(patient_id,stream);
                INSERT INTO record VALUES ('A','prescriptions');
                CREATE TABLE medication(patient_id,record_id,event_date,drug_name,status,source_stream);
                INSERT INTO medication VALUES ('A','rx1','2022-04-11','Drug A','active','prescriptions');
                CREATE TEMP TABLE chart_order_directions(patient_id,record_id,event_date,line,instructions,times_of_day);
                INSERT INTO chart_order_directions VALUES ('A','rx1','2022-04-11',0,'Take one tablet daily.','["09:00:00"]');""")
            def summary():
                tables = chart_packets.fhir_chart_evidence('What prescription instructions were recorded and was it dispensed?',db,'A')
                return [t['computed_report'] for t in tables if 'computed_report' in t]
            def run(sql, params, connection):
                cursor = connection.execute(sql,params)
                return [col[0] for col in cursor.description], cursor.fetchall()
            with patch.object(bound.store,'run',side_effect=run):
                self.assertIn('Take one tablet daily.',summary()[0])
                self.assertIn('09:00',summary()[0])
                db.execute("UPDATE meta SET value='Orders and fills.' WHERE key='coverage'")
                self.assertEqual(summary(),[])
                db.execute("UPDATE meta SET value='Fills were not requested.' WHERE key='coverage'")
                db.execute("INSERT INTO medication SELECT patient_id,'rx2',event_date,'Drug B',status,source_stream FROM medication")
                self.assertEqual(summary(),[])

    def test_navigation_retains_source_fields_without_optional_links(self):
        import sqlite3
        from clinical_core.agere.tiered import chart_native
        with sqlite3.connect(':memory:') as db:
            db.execute('CREATE TABLE chart_field(stream,field_name,is_passage)')
            db.execute("INSERT INTO chart_field VALUES ('observations','weight',0)")
            self.assertIn('weight',chart_native.navigation(db,'weight'))
            db.executescript("""CREATE TABLE link(field,stream,target_record_id);
                CREATE TABLE record(record_id,stream);
                INSERT INTO record VALUES ('e1','encounters');
                INSERT INTO link VALUES ('encounter_ref','observations','e1');""")
            self.assertIn('encounter_ref',chart_native.navigation(db,'weight'))

    def test_fhir_instant_preserves_displayed_clock_hour(self):
        from clinical_core.agere.tiered import narrative
        source = narrative._numbers('2021-02-04T21:43:49Z')
        self.assertFalse(narrative.finding_numbers('21:43 UTC') - source)
        self.assertEqual(narrative.finding_numbers('23:43 UTC') - source, {'23'})
        self.assertNotIn('21', narrative._numbers('observedT21:43'))
    def test_downstream_brief_remains_bound(self):
        question = 'Count the sepsis readmissions, then create an executive summary and an interactive HTML command center.'
        step = artifact_request(question)
        self.assertEqual((step['template'],step['generation'],step['unresolved']),('command','frontier',[]))
        self.assertIn('executive summary',step['quote'])
        self.assertEqual(analysis_clause(question),'Count the sepsis readmissions')
        self.assertEqual(artifact_request('Count visits and prepare a short report')['generation'],'saved_report')
        self.assertIsNone(artifact_request('What did the report say?'))
        self.assertIsNone(artifact_request('Count visits and do not create a dashboard'))
        extra='Count visits and create a dashboard for patients with diabetes'
        self.assertEqual(analysis_clause(extra),extra)

    def test_retains_partial_specialist_rows_without_a_completion_claim(self):
        def reader(db):
            first = bound.packet(db,'First finding','SELECT value FROM observed',{})
            first['computed_report'] = 'Only the first part was computed'
            raise ValueError('Second source missing')
        with patch.object(bound.store,'run',return_value=(['value'],[[7]])),ask_context.request(None,'compound') as ctx:
            available=bound.collect_packets(reader,None)
        self.assertEqual(available[0]['rows'],[[7]])
        self.assertNotIn('computed_report',available[0])
        self.assertIn('Second source missing',str(ctx['observations']))

    def test_native_threshold_and_review_membership(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)
            with sqlite3.connect(path/'semantic.sqlite3') as db:
                db.executescript("""
                    CREATE TABLE meta(key,value);
                    INSERT INTO meta VALUES('as_of','2030-05-27'),('source_digest','unit'),('version','1');
                    CREATE TABLE patient(patient_id,pcp_clinician_id,birth_date);
                    INSERT INTO patient VALUES('A','D','1960-01-02'),('B','D','1961-01-02'),('C','D','1960-01-02');
                    CREATE TABLE death(patient_id,death_date);
                    CREATE TABLE measurement(patient_id, record_id, event_date, available_date, value_canonical REAL,
                        result_status,concept,unit_canonical);
                    INSERT INTO measurement VALUES
                        ('A','R1','2030-01-01','2030-01-02',9.1,'final','hba1c','%'),
                        ('B','R2','2030-01-01','2030-01-02',9.0,'final','hba1c','%'),
                        ('C','R3','2030-01-01','2030-01-02',9.2,'final','hba1c','%'),
                        ('C','R4','2030-01-01','2030-01-02',8.8,'final','hba1c','%');
                """)
            q='Find all patients with an A1c greater than 9, then spin up an agent for outreach, home A1c testing and a handoff to their PCP.'
            result=hba1c_cohort.try_ask(SimpleNamespace(path=path),q)
            self.assertEqual(result['answer']['patient_ids'],['A'])
            self.assertEqual(result['answer']['table'][0]['a1c_record_id'],'R1')
            self.assertEqual(result['answer']['source_counts']['same_day_threshold_conflict'],1)
            self.assertEqual(result['workflow'][0]['program'],'home_a1c')
            self.assertEqual(result['new_paid_api_calls'],0)
            self.assertIsNone(hba1c_cohort.request('Find all patients with an A1c above 9 last February'))

    def test_patient_question_keeps_source_dates_and_record_types(self):
        q='How has my blood pressure been the last few years, what medications was I on and did my A1c improve?'
        with sqlite3.connect(':memory:') as db:
            db.executescript("""
                CREATE TABLE measurement(patient_id,event_date,record_id,concept,value REAL,unit,
                    excluded_reason,result_current,value_canonical REAL,unit_canonical,result_status);
                INSERT INTO measurement VALUES
                    ('A','2028-06-01','BP','systolic_bp',132,'mmHg',NULL,1,132,'mmHg','final'),
                    ('A','2028-06-01','BP','diastolic_bp',81,'mmHg',NULL,1,81,'mmHg','final'),
                    ('A','2029-01-01','R1','hba1c',9,'%',NULL,1,9,'%','final'),
                    ('A','2030-01-02','R2','hba1c',8,'%',NULL,1,8,'%','final');
                CREATE TABLE medication(patient_id,drug_name,evidence,status,event_date,record_id);
                INSERT INTO medication VALUES('A','Drug A','ordered','active','2029-02-01','RX1');
                CREATE TABLE fill(patient_id,drug_name,fill_date,fill_id,record_ids);
                INSERT INTO fill VALUES('A','Drug A','2029-02-07','F1','["FR1"]');
            """)
            def execute(sql,params,database):
                cursor=database.execute(sql,params)
                return [c[0] for c in cursor.description],cursor.fetchall()
            with patch.object(bound.store,'run',side_effect=execute),patch.object(bound.store,'as_of',return_value='2030-05-27'):
                records=bound.chart_tables(q,db,'A')
        self.assertEqual(records[0]['rows'][0][1:],(132,81,'BP'))
        self.assertEqual(records[1]['rows'][0][-1],-1)
        self.assertEqual(records[2]['rows'][0][-2:],('RX1','RX1'))
        self.assertIn('FR1',records[3]['rows'][0][-1])
        self.assertEqual(records[0]['params']['start'],'2027-05-27')

    def test_tomorrow_does_not_advance_to_a_different_clinic_day(self):
        q='Which of my CKD patients tomorrow have no SGLT2i or nephrology follow-up?'
        self.assertTrue(bound.needs_clinician_identity(q))
        named=q+' Clinician WH-CLIN-3-primary-0.'
        self.assertFalse(bound.needs_clinician_identity(named))
        with patch.object(bound.store,'as_of',return_value='2030-05-27'),patch.object(bound,'packet',return_value={'rows':[]}) as query,patch.object(bound,'ckd_evidence',return_value={'rows':[]}):
            evidence=bound.next_clinic(named,None)
        self.assertIn("scheduled_date=date(:cutoff,'+1 day')",query.call_args.args[2])
        self.assertIsNone(query.call_args.args[3]['months'])
        self.assertTrue(evidence[-1]['outstanding'])
