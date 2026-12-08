"""Restart the compose worker between two governed synthetic pharmacy queries."""

import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from clinical_core.agere.clinical import (
    conversation, query_checkpoints, request_plan, request_program, semantic_analyst, shared_planner, sql_query,
)
from clinical_core.agere.deliverables import answer_context
def analysis(question, sql):
    return {'steps': [{'name': 'computed', 'purpose': question, 'sql': sql}], 'final': 'computed',
            'returns': 'table', 'requirements': [{'quote': question, 'applied_in': ['computed'], 'how': sql}],
            'unresolved': []}


def audit(spec):
    return {'equivalent': True, 'issues': [], 'nodes': [
        {'id': node['id'], 'equivalent': True, 'issues': []} for node in spec['nodes']]}



CLAUSES = (
    'Show net payer-paid pharmacy spend after reversals by month in 2029',
    'count pharmacy claim transactions including reversals by month in 2029',
)
QUESTION = ', and '.join(CLAUSES)
COHORT = ['A', 'B']
KEY = 'c' * 32


def program():
    sql = ("SELECT substr(event_date, 1, 7) AS month, {metric} FROM pharmacy_claim_event "
           "WHERE event_date >= '2029-01-01' AND event_date < '2030-01-01' GROUP BY 1 ORDER BY 1")
    return {'nodes': [
        {'id': 'spend', 'quote': CLAUSES[0], 'inputs': [],
         'analysis': analysis(CLAUSES[0], sql.format(metric='SUM(payer_paid_delta_cents) AS net_paid_cents'))},
        {'id': 'transactions', 'quote': CLAUSES[1], 'inputs': [],
         'analysis': analysis(CLAUSES[1], sql.format(metric='COUNT(*) AS transactions'))},
    ], 'unresolved': []}


def fixture(path):
    path.mkdir()
    with sqlite3.connect(path / 'semantic.sqlite3') as db:
        db.executescript("""
            CREATE TABLE meta(key, value);
            INSERT INTO meta VALUES ('source_digest','synthetic-pharmacy-checkpoint'),
              ('version','fixture'), ('as_of','2030-05-27');
            CREATE TABLE patient(patient_id TEXT PRIMARY KEY);
            INSERT INTO patient VALUES ('A'), ('B'), ('OUTSIDE');
            CREATE TABLE pharmacy_claim_event(
              record_id TEXT PRIMARY KEY, patient_id TEXT, event_date TEXT, payer_paid_delta_cents INTEGER);
            INSERT INTO pharmacy_claim_event VALUES
              ('p1','A','2029-01-02',12000), ('r1','A','2029-01-04',-12000),
              ('p2','A','2029-01-08',8000), ('p3','B','2029-01-11',4000),
              ('p4','A','2029-02-10',3000), ('p5','B','2029-02-15',6000),
              ('other','OUTSIDE','2029-01-11',999999), ('older','A','2028-12-31',50000);
        """)
    save_request(path, COHORT)


def save_request(path, cohort):
    parent = answer_context.capture(path, 'Save the pharmacy review cohort', {
        'answer': {'status': 'answered', 'answer_type': 'patient_set', 'patient_ids': cohort},
    })
    request = {'question': QUESTION, 'conversation_id': 'pharmacy-checkpoint',
               'answer_context_id': parent['id'], 'checkpoint_id': KEY}
    (path / 'request.json').write_text(json.dumps(request))


def worker(path, crash):
    stack = SimpleNamespace(path=path, allow_live=False, shared_request_planning=True)
    stack.compose = lambda q, **kwargs: shared_planner.compose(stack, q, **kwargs)
    request = json.loads((path / 'request.json').read_text())
    spec = program()
    # Supply a reviewed plan fixture for the natural-language question. The
    # ordinary compose handler resolves the cohort and the planner runs the real SQL.
    cohort = answer_context.load(path, request['answer_context_id'])['patient_ids']
    contract = request_program.prepare(request_plan.Catalog.load(path), QUESTION, spec, population=cohort)
    interpretation = {'execution_accepted': True, 'semantic_review': audit(spec),
                      'review': 'authored_review_fixture', 'attempts': []}
    actual_execute, checked_execute = sql_query._execute_validated, sql_query.execute

    def trace_execute(*args):
        result = actual_execute(*args)
        with (path / 'sql-trace.jsonl').open('a') as trace:
            trace.write(json.dumps({'query': args[1]['query'], 'population': args[4]}) + '\n')
        return result

    def interrupt_after_checkpoint(*args, **kwargs):
        result = checked_execute(*args, **kwargs)
        if crash and 'SUM(payer_paid_delta_cents)' in args[1]['query']:
            os.kill(os.getpid(), signal.SIGKILL)
        return result

    with (patch.object(shared_planner, 'checked_interpret', return_value=(contract, interpretation)),
          patch.object(sql_query, '_execute_validated', side_effect=trace_execute),
          patch.object(sql_query, 'execute', side_effect=interrupt_after_checkpoint)):
        result = conversation.handle_compose(stack, request)
    print(json.dumps(result))


class PharmacyQueryCheckpoint(unittest.TestCase):
    def run_worker(self, path, mode='finish'):
        environment = {**os.environ, 'AGERE_QUERY_CHECKPOINTS': 'on', 'AGERE_SQL_ENGINE': 'sqlite',
                       'AGERE_SQL_SHADOW': '', 'PYTHONDONTWRITEBYTECODE': '1'}
        return subprocess.run([sys.executable, '-m', 'tests.core.test_pharmacy_query_checkpoint', str(path), mode],
                              capture_output=True, text=True, timeout=30, env=environment)

    def outcome(self, process):
        self.assertEqual(process.returncode, 0, process.stderr)
        return json.loads(process.stdout)

    def trace(self, path):
        return [json.loads(line) for line in (path / 'sql-trace.jsonl').read_text().splitlines()]

    def test_compound_pharmacy_query_survives_a_worker_kill(self):
        with tempfile.TemporaryDirectory() as directory:
            baseline, resumed = (Path(directory) / name for name in ('baseline', 'resume'))
            fixture(baseline)
            fixture(resumed)
            uninterrupted = self.outcome(self.run_worker(baseline))

            killed = self.run_worker(resumed, 'kill')
            self.assertEqual(killed.returncode, -signal.SIGKILL, killed.stderr)
            completed = self.trace(resumed)
            self.assertEqual(len(completed), 1)
            self.assertIn('SUM(payer_paid_delta_cents)', completed[0]['query'])
            self.assertEqual(completed[0]['population'], COHORT)

            recovered = self.outcome(self.run_worker(resumed))
            self.assertEqual(recovered['query_checkpoint'], {'id': KEY, 'executed_queries': 1, 'reused_queries': 1})
            self.assertEqual(self.trace(resumed), self.trace(baseline))
            self.assertEqual(len(self.trace(resumed)), 2)
            self.assertTrue(recovered['planner_receipt']['interpretation']['exact_contract_cache_hit'])
            self.assertEqual(recovered['answer']['status'], 'answered')
            self.assertEqual(recovered['cohort_transform']['input_patient_ids'], COHORT)
            self.assertEqual(recovered['new_paid_api_calls'], 0)
            sections = lambda r: {s['id']: s['answer']['table'] for s in r['answer']['sections']}
            self.assertEqual(sections(recovered), sections(uninterrupted))
            self.assertEqual(sections(recovered), {
                'spend': [{'month': '2029-01', 'net_paid_cents': 12000}, {'month': '2029-02', 'net_paid_cents': 9000}],
                'transactions': [{'month': '2029-01', 'transactions': 4}, {'month': '2029-02', 'transactions': 2}],
            })

    def test_resume_after_source_change_refuses_the_old_checkpoint(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'resume'
            fixture(path)
            killed = self.run_worker(path, 'kill')
            self.assertEqual(killed.returncode, -signal.SIGKILL, killed.stderr)
            completed = self.trace(path)
            with sqlite3.connect(path / 'semantic.sqlite3') as db:
                db.execute("UPDATE pharmacy_claim_event SET payer_paid_delta_cents=10 WHERE record_id='p5'")
            failed = self.run_worker(path)
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn('Warehouse changed since the checkpoint', failed.stderr)
            self.assertEqual(self.trace(path), completed)

    def test_resume_id_cannot_be_reassigned_to_another_saved_cohort(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'resume'
            fixture(path)
            killed = self.run_worker(path, 'kill')
            self.assertEqual(killed.returncode, -signal.SIGKILL, killed.stderr)
            completed = self.trace(path)
            save_request(path, ['OUTSIDE'])
            changed = self.run_worker(path)
            self.assertNotEqual(changed.returncode, 0)
            self.assertIn('Checkpoint belongs to a different compose request', changed.stderr)
            self.assertEqual(self.trace(path), completed)

    def test_checkpoint_requires_offline_opt_in(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'warehouse'
            fixture(path)
            request = json.loads((path / 'request.json').read_text())
            stack = SimpleNamespace(path=path, allow_live=False)
            with patch.dict(os.environ, {'AGERE_QUERY_CHECKPOINTS': 'off'}):
                with self.assertRaisesRegex(ValueError, 'opt-in, offline synthetic service'):
                    conversation.handle_compose(stack, request)
            stack.allow_live = True
            with patch.dict(os.environ, {'AGERE_QUERY_CHECKPOINTS': 'on'}):
                with self.assertRaisesRegex(ValueError, 'opt-in, offline synthetic service'):
                    conversation.handle_compose(stack, request)
            self.assertFalse((path / 'query-checkpoints').exists())

    def test_normal_ask_scope_and_origin(self):
        from clinical_core.agere.service import local_ask_origin

        self.assertTrue(local_ask_origin({'Host':'127.0.0.1:8885','Origin':'http://127.0.0.1:8885'},8885))
        self.assertFalse(local_ask_origin({'Host':'127.0.0.1:8885','Origin':'https://public.example'},8885))
        self.assertFalse(local_ask_origin({'Host':'127.0.0.1:8885'},8885))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'warehouse'
            fixture(path)
            request = json.loads((path / 'request.json').read_text())
            stack = SimpleNamespace(path=path, allow_live=True)

            def compose(*args, **kwargs):
                sql_query.execute(path, {'query':'SELECT COUNT(*) FROM patient','returns':'count'},
                                  target=path/'semantic.sqlite3')
                return {'answer':{'status':'answered'},'new_paid_api_calls':0}

            with patch.object(conversation, '_handle_compose', side_effect=compose):
                first = conversation.handle_compose(stack, request, local_checkpoint=True)
                self.assertEqual(first['query_checkpoint']['executed_queries'], 1)
                retry = conversation.handle_compose(stack, request, local_checkpoint=True)
                self.assertEqual(retry['query_checkpoint']['reused_queries'], 1)
                changed_prior = {'resolved_question':'A different saved turn'}
                with patch.object(conversation, 'prior_context', return_value=changed_prior):
                    with self.assertRaisesRegex(ValueError, 'different compose request'):
                        conversation.handle_compose(stack, request, local_checkpoint=True)

    def test_normal_recipe_checkpoint_binds_temporary_cohort(self):
        from clinical_core.agere.tiered import store
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'warehouse'
            fixture(path)
            with (store.bind_stack(path), query_checkpoints.resume(path, KEY, {'question':QUESTION}) as checkpoint):
                query = 'SELECT COUNT(*) FROM patient'
                with sqlite3.connect(path/'semantic.sqlite3', factory=store.RecipeConnection) as db:
                    db.execute('CREATE TEMP TABLE cohort(patient_id TEXT PRIMARY KEY)')
                    db.execute("INSERT INTO cohort VALUES ('A')")
                    db.execute('CREATE TEMP VIEW patient AS SELECT * FROM main.patient WHERE patient_id IN (SELECT patient_id FROM cohort)')
                    self.assertEqual(store.run(query, db=db)[1], [[1]])
                    self.assertEqual(store.run(query, db=db)[1], [[1]])
                    db.execute("INSERT INTO cohort VALUES ('B')")
                    self.assertEqual(store.run(query, db=db)[1], [[2]])
            self.assertEqual((checkpoint.executed, checkpoint.reused), (2, 1))

    def test_time_dependent_sql_executes_again(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'warehouse'
            fixture(path)
            warehouse = semantic_analyst.SemanticWarehouse(path / 'semantic.sqlite3')
            try:
                with query_checkpoints.resume(path, KEY, {'question': QUESTION}) as checkpoint:
                    with patch.object(semantic_analyst, 'bounded_query', wraps=semantic_analyst.bounded_query) as query:
                        warehouse.query("SELECT date('now') AS sampled_today")
                        warehouse.query("SELECT date('now') AS sampled_today")
                    self.assertEqual(query.call_count, 2)
                    self.assertEqual(checkpoint.reused, 0)
            finally:
                warehouse.close()

    def test_semantic_analyst_reuses_successful_sql_across_connections(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'analyst'
            fixture(path)
            source = path / 'semantic.sqlite3'
            sql = "SELECT SUM(payer_paid_delta_cents) FROM pharmacy_claim_event WHERE patient_id = 'A'"
            warehouse = semantic_analyst.SemanticWarehouse(source)
            try:
                with query_checkpoints.resume(path, KEY, {'question': QUESTION}):
                    first = warehouse.query(sql)
            finally:
                warehouse.close()
            restarted = semantic_analyst.SemanticWarehouse(source)
            try:
                with (query_checkpoints.resume(path, KEY, {'question': QUESTION}) as checkpoint,
                      patch.object(semantic_analyst, 'bounded_query', side_effect=AssertionError('SQL was repeated'))):
                    self.assertEqual(restarted.query(sql), first)
                self.assertEqual(checkpoint.reused, 1)
            finally:
                restarted.close()


if __name__ == '__main__':
    if len(sys.argv)==3 and sys.argv[2] in ('kill','finish'):
        worker(Path(sys.argv[1]), sys.argv[2]=='kill')
    else:
        unittest.main()
