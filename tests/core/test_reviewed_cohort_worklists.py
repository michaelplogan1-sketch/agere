from contextlib import closing
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from clinical_core.agere.tiered import bottles, reviewed_cohorts


HF = ('On 2031-04-01, review the supplied HFrEF roster. For every patient with documented current HFrEF, '
      'which of the four GDMT pillars has documented absence, a hold, unknown medication coverage, '
      'a dose below the chart target, or unknown dose/target? Separate below-target dosing from a '
      'documented maximum tolerated dose below target. Show the full HFrEF denominator and one row per '
      'finding with the exact phenotype-note and medication-reconciliation record IDs, plus the signed '
      'reason record ID when available. Leave at-target pillars off the worklist.')
CKD = ('As of 2031-04-01, among the supplied reviewed CKD patients, who met the supplied nephrology '
       'referral policy but had no observed completed nephrology follow-up during the last 365 days? '
       'Show the full reviewed CKD denominator and one row per reviewed patient. Distinguish no recent '
       'referral, referred with no completed visit, scheduled without completion, completed outside visit, '
       'unknown outside coverage, unknown eligibility and does not meet policy. Cite the exact eligibility-review '
       'ID in each row and the exact referral or encounter ID when present. Use the recorded eligibility decision.')
SCHEMA = """
CREATE TABLE meta(key PRIMARY KEY,value);
INSERT INTO meta VALUES ('as_of','2031-04-01'),('version','reviewed-source-test');
CREATE TABLE record(record_id PRIMARY KEY,patient_id,stream,event_date,available_date);
CREATE TABLE hf_patient(patient_id PRIMARY KEY,phenotype,phenotype_source);
CREATE TABLE pillar(pillar PRIMARY KEY);
INSERT INTO pillar VALUES ('ARNI pathway'),('evidence-based beta blocker'),('MRA'),('SGLT2 inhibitor');
CREATE TABLE reviewed_therapy(patient_id,pillar,state,documented_target_fraction,max_tolerated_documented,source,reason_source);
CREATE TABLE ckd_policy_review(patient_id PRIMARY KEY,meets_reviewed_policy,outside_coverage_complete,eligibility_source);
CREATE TABLE most_recent_nephrology_source(patient_id PRIMARY KEY,order_date,status,visit_date,source,care_setting);
"""


class ReviewedCohorts(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.source = self.base/'semantic.sqlite3'
        self.db = sqlite3.connect(self.source)
        self.addCleanup(self.db.close)
        self.db.executescript(SCHEMA)
        self.bottles = bottles.Bottles(self.base/'bottles.sqlite3')
        self.addCleanup(self.bottles.db.close)
        env = patch.dict(os.environ, {'AGERE_TIERED_DB':str(self.source),'AGERE_BOTTLED':'on',
                                      'AGERE_EVALUATION':'off','AGERE_HOSTED':'0'})
        env.start()
        self.addCleanup(env.stop)

    def note(self, rid, pid, day='2031-03-20'):
        self.db.execute("INSERT INTO record VALUES (?,?,'notes',?,?)",(rid,pid,day,day))

    def test_hf_finding_and_original_source_ids_share_the_same_row(self):
        for pid, state in (('alpha','documented_current_hfref'),('history','history_only')):
            self.note(pid+'-review',pid)
            self.db.execute('INSERT INTO hf_patient VALUES (?,?,?)',(pid,state,pid+'-review'))
        self.note('alpha-therapy','alpha')
        self.note('alpha-reason','alpha')
        self.db.execute("INSERT INTO reviewed_therapy VALUES ('alpha','ARNI pathway','active',0.5,1,'alpha-therapy','alpha-reason')")
        self.db.commit()
        first = reviewed_cohorts.answer(HF,self.bottles)
        self.assertEqual(first['answer']['facts']['cohort_denominator'],1)
        row = next(row for row in first['answer']['table'] if row['pillar']=='ARNI pathway')
        self.assertEqual((row['finding'],row['phenotype_note_id'],row['medication_reconciliation_id'],row['signed_reason_id']),
                         ('documented_maximum_tolerated_below_target','alpha-review','alpha-therapy','alpha-reason'))
        self.assertEqual(len(first['answer']['table']),4)
        self.assertTrue(first['planner_receipt']['saved_bottle'])
        paraphrase = HF.replace('On 2031-04-01, review the supplied HFrEF roster. For every patient',
                               'On April 1, 2031, for each person').replace('Separate','Distinguish')
        replay = reviewed_cohorts.answer(paraphrase,self.bottles)
        self.assertEqual(replay['planner_receipt']['final_tier'],'bottles')
        self.assertEqual(replay['answer']['table'],first['answer']['table'])
        self.db.execute("UPDATE record SET patient_id='history' WHERE record_id='alpha-reason'")
        self.db.commit()
        corrupt = reviewed_cohorts.answer(HF,self.bottles)
        self.assertEqual((corrupt['answer']['status'],corrupt['answer']['table']),('partial',[]))
        self.assertIsNone(reviewed_cohorts.answer(HF+' Only show one clinic.',self.bottles))

    def test_ckd_bottle_rebinds_the_window_and_retains_unknowns_and_source_ids(self):
        for pid, eligible, coverage in [('outside',1,0),('unknown',1,0),('future',1,1),('unreviewed',None,1)]:
            self.note(pid+'-review',pid)
            self.db.execute('INSERT INTO ckd_policy_review VALUES (?,?,?,?)',(pid,eligible,coverage,pid+'-review'))
        self.note('outside-visit','outside')
        self.note('future-order','future')
        self.db.execute("INSERT INTO most_recent_nephrology_source VALUES ('outside','2030-06-01','attended','2030-06-15','outside-visit','outside')")
        self.db.execute("INSERT INTO most_recent_nephrology_source VALUES ('future','2031-03-10','scheduled','2031-04-05','future-order',NULL)")
        self.db.commit()
        first = reviewed_cohorts.answer(CKD,self.bottles)
        rows = {row['patient_id']:row for row in first['answer']['table']}
        self.assertEqual(first['answer']['facts']['cohort_denominator'],4)
        self.assertEqual((rows['outside']['finding'],rows['outside']['care_setting'],rows['outside']['referral_or_encounter_id']),
                         ('completed_nephrology_followup','outside','outside-visit'))
        self.assertEqual(rows['future']['finding'],'scheduled_without_completed_visit')
        self.assertEqual(rows['unreviewed']['finding'],'eligibility_unknown')
        paraphrase = CKD.replace('2031-04-01','April 1, 2031').replace('during the last 365 days','in the last 30 days')
        narrower = reviewed_cohorts.answer(paraphrase,self.bottles)
        self.assertEqual(narrower['planner_receipt']['final_tier'],'bottles')
        self.assertEqual(narrower['planner_receipt']['recipe']['params']['days'],30)
        rows = {row['patient_id']:row for row in narrower['answer']['table']}
        self.assertEqual(rows['outside']['finding'],'outside_followup_unknown')
        self.assertEqual(rows['outside']['referral_or_encounter_id'],'outside-visit')
        self.assertIsNone(self.bottles.match(CKD,statuses=('validated_native',)))
        self.assertIsNone(reviewed_cohorts.answer(CKD.replace('2031-04-01','2031-03-01'),self.bottles))
