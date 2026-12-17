"""Local synthetic exhibit and a read-only view of its one registered chart."""
import hashlib
import json
import os
import sqlite3
import secrets
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace


def chart_caveats(answer):
    """Return substantive limits delivered with this chart's answer."""
    internal = ('The frontier model took over', 'Code checked that every number', 'Code read ',
                'The conversational model ', 'The scoped planner ', 'The warehouse planner ')
    return list(dict.fromkeys(s.strip() for s in [*(answer.get('missing') or []), *(answer.get('limitations') or [])]
                              if isinstance(s,str) and s.strip() and not s.startswith(internal)))


class PilotExhibit:
    def __init__(self, manifest, *, runtime=None, registered_charts=None):
        manifest = Path(manifest).resolve()
        spec = json.loads(manifest.read_text())
        if spec.get('kind') != 'agere-synthetic-pilot/1':
            raise ValueError('A registered synthetic exhibit is required')
        self.title = spec.get('title') or 'Ask my chart'
        self.description = spec.get('description') or 'This demo opens one synthetic patient’s record. Ask about a lab, a hospital stay, a claim or what a note says. Every answer uses this chart.'
        self.example = spec.get('example') or 'When was I discharged after my last recorded inpatient admission in Q1 2035? Please give both dates.'
        for name in ('chart', 'atlas'):
            path = (manifest.parent / spec[name]['file']).resolve()
            if (not path.is_relative_to(manifest.parent) or
                    hashlib.sha256(path.read_bytes()).hexdigest() != spec[name]['sha256']):
                raise ValueError(f'Exhibit {name} identity changed')
            setattr(self, name, path)
        with closing(sqlite3.connect(self.chart.as_uri() + '?mode=ro', uri=True)) as db:
            patients = db.execute('SELECT patient_id FROM patient LIMIT 2').fetchall()
            if len(patients) != 1 or not isinstance(patients[0][0],str):
                raise ValueError('The exhibit requires a physically isolated synthetic chart')
            self.patient = patients[0][0]
            binding = (registered_charts or {}).get(str(self.chart), {})
            registered = binding.get('patient') == self.patient and binding.get('sha256') == spec['chart']['sha256']
            self.patient_name = binding.get('display_name') if registered else None
            if not registered and not self.patient.startswith('SYN-'):
                raise ValueError('This chart subject must be in the operator’s synthetic source registry')
            tables = {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
            version_subjects = 'SELECT record_id,patient_id FROM record'
            if 'retired_source_record' in tables:
                version_subjects += ' UNION ALL SELECT record_id,patient_id FROM retired_source_record'
            for name in sorted(tables):
                if name == 'meta':
                    continue
                table = '"' + name.replace('"', '""') + '"'
                columns = {r[1] for r in db.execute(f'PRAGMA table_info({table})')}
                if 'patient_id' in columns:
                    invalid = db.execute(f'SELECT 1 FROM {table} WHERE patient_id IS NOT ? LIMIT 1', (self.patient,)).fetchone()
                elif registered and name in ('clinician','organization','drug_class_vocabulary','normalization_check'):
                    # Immutable operator-approved dictionaries are shared across the isolated charts.
                    continue
                elif registered and name in ('link','prescription_fill'):
                    left,right = ('record_id','target_record_id') if name=='link' else ('order_record_id','fill_record_id')
                    invalid = db.execute(f'''WITH subjects AS ({version_subjects}) SELECT 1 FROM {table} edge
                          LEFT JOIN subjects a ON a.record_id=edge.{left} AND a.patient_id=?
                          LEFT JOIN subjects b ON b.record_id=edge.{right} AND b.patient_id=?
                          WHERE a.record_id IS NULL OR b.record_id IS NULL LIMIT 1''',(self.patient,self.patient)).fetchone()
                else:
                    invalid = db.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone()
                if invalid:
                    raise ValueError('The exhibit holds data outside the selected chart')
            self.projected_chart = registered and {'name','unit','loinc','record_id','patient_id'} <= {
                row[1] for row in db.execute('PRAGMA table_info(measurement)')} and not db.execute(
                "SELECT 1 FROM record WHERE stream NOT IN ('patients','vitals','labs','prescriptions','medications','fills') LIMIT 1"
            ).fetchone()
            self.complete_packet = None
            if registered:
                from .tiered import complete_chart
                previous_limit = db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, complete_chart.MAX_PACKET_BYTES)
                try:
                    self.complete_packet = complete_chart.packet(db, self.patient)
                except (ValueError, TypeError, KeyError, IndexError, sqlite3.Error):
                    # Another supported chart representation may require normal scoped tools.
                    self.complete_packet = None
                finally:
                    db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, previous_limit)
        self.identity = spec['chart']['sha256']
        self.registered = registered
        self.continuations = Path(runtime or Path.cwd()) / 'chart-conversations' / self.identity

    def ask(self, body):
        from .clinical import clarification
        if 'chart_source_sha256' in body:
            body = dict(body)
            if body.pop('chart_source_sha256') != self.identity:
                raise ValueError('The open chart has changed. Reopen your chart before continuing.')
        if hashlib.sha256(self.chart.read_bytes()).hexdigest() != self.identity:
            raise ValueError('The registered synthetic chart changed. Reopen its validated snapshot.')
        if set(body) == {'question'}:
            question = body['question']
            if not isinstance(question, str) or not 1 <= len(question.strip()) <= 2000:
                raise ValueError('Enter one chart question of at most 2,000 characters')
            if self.follow_through_enabled:
                from .clinical import chart_follow_through
                if chart_follow_through.QUESTION.search(question):
                    return self._follow_through_answer(question)
            return self._answer(question, None, None, None)
        if set(body) != {'conversation_id','clarification_id','response'} or not self.continuations.is_dir():
            raise ValueError('Send a chart question or its saved continuation')
        conversation = body['conversation_id']
        if not isinstance(conversation, str) or not conversation.startswith('chart-'):
            raise ValueError('This continuation belongs to another conversation')
        ident = body['clarification_id']
        row, reply, prior = clarification.claim(self.continuations, conversation, ident, body['response'])
        if prior is not None:
            from .clinical import answer_release
            decision = prior.get('release_decision') or answer_release.assess(
                row['question'], prior, row['checkpoint'].get('chart_context'))
            from .clinical.answer_check import checked_public
            return checked_public(row['question'], {**prior, 'release_decision':decision},
                                  row['checkpoint'].get('chart_context'), cached=True)
        try:
            checkpoint = row['checkpoint']
            slot = checkpoint['pause']['request']['slot']
            selection = checkpoint['chart_choices'][reply['option']['id']] if slot=='chart_source_choice' else None
            result = self._answer(row['question'], row['checkpoint']['chart_context'], reply, conversation,
                                  slot=slot, chart_selection=selection)
        except Exception as exc:
            clarification.finish(self.continuations, ident, error=exc)
            raise
        clarification.finish(self.continuations, ident, result=result)
        return result

    @property
    def follow_through_enabled(self):
        return self.registered and os.environ.get('AGERE_SYNTHETIC_CHART_FOLLOW_THROUGH') == 'on'

    def follow_through(self, body):
        if not self.follow_through_enabled:
            raise PermissionError('The synthetic follow-through exercise is disabled.')
        from .clinical.chart_follow_through import advance
        return advance(self, body)

    def _follow_through_answer(self, question):
        from .clinical import answer_check, chart_follow_through, cost_telemetry
        budget = cost_telemetry.start(question)
        try:
            plan, headline = chart_follow_through.answer(self, question)
        except Exception as exc:
            budget.finish(error=str(exc))
            raise
        usage = budget.finish()
        rows = [] if not plan else [{key: plan[key] for key in (
            'reference', 'record_id', 'source_date', 'clinician', 'clinic', 'timing',
            'timing_anchor', 'timing_anchor_type', 'quote')}]
        result = {'question': question, 'patient': self.patient, 'source_sha256': self.identity,
                  'status': 'answered' if plan else 'partial', 'answer': headline, 'rows': rows,
                  'route': plan['reader'] if plan else 'synthetic_follow_through_review',
                  'usage': usage, 'model_calls': usage.get('api_calls'),
                  'known_usd': usage.get('known_owned_api_estimate_usd'), 'pricing_complete': usage.get('usd_known')}
        result = answer_check.checked_public(question, result)
        if plan and result['status'] == 'answered':
            citation = {
                'number': 1, 'record_id': plan['record_id'], 'source_id': plan['reference'],
                'date': plan['source_date'], 'title': 'Signed discharge summary',
                'field': 'text', 'excerpt': plan['quote'], 'start': plan['start'],
                'end': plan['start'] + len(plan['quote']),
            }
            result['record_citations'] = {'sources': [citation], 'findings': [
                {'finding': 'Documented follow-up instruction', 'citations': [1]}]}
            if arranged := plan['arranged']:
                result['record_citations']['sources'].append({
                    **citation, 'number': 2, 'excerpt': arranged['quote'], 'start': arranged['start'],
                    'end': arranged['start'] + len(arranged['quote']),
                })
                result['record_citations']['findings'].append({'finding': 'Follow-up already arranged', 'citations': [2]})
            if chart_follow_through.bookable(plan):
                result['follow_through'] = {'reference': plan['reference'], 'synthetic': True,
                                            'qualification': plan['reader']}
        return result

    def _answer(self, question, saved, reply, conversation, *, slot=None, chart_selection=None):
        from .clinical import answer_release, ask_context, clarification, cost_telemetry
        from .tiered import app, chart_packets, complete_chart, models, store, warehouse_gpt
        from subprocess import TimeoutExpired

        budget = cost_telemetry.start(question)
        token = store.DB_OVERRIDE.set(self.chart)
        waiting = False
        shared_trace = []
        try:
            with clarification.interaction('interactive'), ask_context.request(None, question, saved, source={'chart_sha256':self.identity}) as context:
                ask_context.remember('selected_patient_chart', {'patient_id': self.patient, 'viewer': 'synthetic_patient_demo'}, cohort=[self.patient])
                if reply:
                    context['intents'].append({'slot':slot,'reply':reply})
                details = []
                for item in context['intents']:
                    if item['slot']=='chart_source_choice':
                        continue
                    response = item['reply']
                    option = response.get('option') or {}
                    scope = response.get('text') or (option.get('meaning') if option.get('id') != 'continue' else None)
                    if scope:
                        details.append(scope)
                query = question if not details else question+'\nPatient clarification of scope: '+'\n'.join(details)
                app._budget(fresh=True)
                try:
                    selected = (reply.get('option') or {}).get('id') if reply and slot=='prescription_order' else None
                    if chart_selection:
                        from .tiered import chart_task_evidence
                        choice = chart_task_evidence.ChartSourceChoice(question,self.patient,chart_selection)
                        if any(key.startswith('report:') for key in chart_selection):
                            result = chart_task_evidence.diagnostic_report(query,self.patient,shared_trace,choice)
                        else:
                            result = chart_task_evidence.lab(query,self.patient,self.patient_name,choice)
                        if not result:
                            result = choice.unresolved('The selected source did not verify all requested findings.')
                        elif result['answer']['status']=='answered':
                            result['question']=question
                            answer_release.bind_computation(question,result,result['planner_receipt']['final_tier'],[self.patient])
                    elif (slot=='chart_interpretation' and (reply.get('option') or {}).get('id')=='continue'
                            and warehouse_gpt.subscription_planner(first_line=True)
                            and warehouse_gpt.registered_scope([self.patient],personal=True)):
                        from .tiered import patient_source
                        result = patient_source.answer(query,self.patient,self.chart)
                    else:
                        result = chart_packets.finish_order(question,self.patient,selected) if not details or selected else None
                    if not result:
                        from .tiered import chart_citations, latest_observations, original_chart_record, primary_findings, patient_parts, patient_events
                        if self.registered:
                            from .tiered import chart_task_evidence, fhir_ed_episode, fhir_request, fhir_visit_evidence
                            from .tiered import evidence_first
                            prior_state = evidence_first.before_native()
                            choice = chart_task_evidence.ChartSourceChoice(question,self.patient)
                            result = (fhir_request.answer(query,self.patient)
                                      or fhir_ed_episode.answer(query,self.patient)
                                      or original_chart_record.answer(query,self.patient,shared_trace)
                                      or chart_task_evidence.lab(query,self.patient,self.patient_name,choice)
                                      or original_chart_record.inpatient_sepsis(query,self.patient,shared_trace)
                                      or chart_task_evidence.answer(query,self.patient,self.chart,shared_trace,choice)
                                      or fhir_visit_evidence.answer(query,self.patient))
                            if result is None and not details:
                                from .tiered import research_intent

                                if research_intent.enabled():
                                    result = research_intent.chart(query,self.patient,shared_trace)
                            if not reply and not details and not chart_selection:
                                result = evidence_first.recover(query, result, prior_state, self.chart.parent,
                                                                patient=self.patient, allow_live=False)
                        if not result and chart_citations.requested(query) and warehouse_gpt.registered_scope([self.patient],personal=True):
                            from .tiered import exact_note, patient_source
                            explicit_note = exact_note.explicitly_named(query)
                            result = exact_note.original_version_status(query,self.patient,shared_trace)
                            if not result and explicit_note:
                                result = exact_note.answer(query,self.patient,self.chart,shared_trace)
                            if not result and not explicit_note and self.registered and os.environ.get('AGERE_REGISTERED_DISCHARGE','off')=='on':
                                from .clinical import shared_planner
                                try:
                                    result = shared_planner.compose(None,query,registered_chart=(self.chart,self.patient,self.identity,shared_trace))
                                except (ValueError, sqlite3.Error) as exc:
                                    shared_trace.append({'component':'shared_planner','status':'declined','error_type':type(exc).__name__})
                            if not result:
                                if shared_trace:
                                    shared_trace.append({'component':'patient_source_tools','status':'fallback'})
                                if not explicit_note:
                                    if not any(step.get('local_note_pass') for step in shared_trace):
                                        result = exact_note.answer(query,self.patient,self.chart,shared_trace)
                                    result = result or patient_source.answer(query,self.patient,self.chart)
                            if result is None and explicit_note:
                                msg = 'The requested finding could not be verified in the named original note.'
                                result = primary_findings.deliver(query,[self.patient],'dated_original_note',{},None,
                                    msg,[],'The request was bound to a named original in the selected chart.',unmet=[msg])
                            if result is None:
                                raise TimeoutError('The cited patient chart investigation did not complete.')
                        elif not result:
                            result = primary_findings.answer(query, self.patient) or patient_events.answer(query,self.patient)
                        multipart = bool(patient_parts.checklist(query))
                        if not result and multipart and warehouse_gpt.registered_scope([self.patient],personal=True):
                            if self.complete_packet:
                                result = complete_chart.answer(query,self.complete_packet,[self.patient])
                            else:
                                from .tiered import patient_source
                                result = patient_source.answer(query,self.patient,self.chart)
                            if not result:
                                # Keep verified partial evidence and the full original request in the continuation.
                                raise TimeoutError('The patient chart investigation did not complete.')
                        if not result and not self.registered:
                            result = latest_observations.answer(query, self.patient)
                    if (not result and not self.complete_packet and warehouse_gpt.subscription_planner(first_line=True)
                            and warehouse_gpt.registered_scope([self.patient],personal=True)):
                        from contextlib import closing
                        with closing(store.connect(cohort=[self.patient])) as db:
                            limited=complete_chart.laboratory_packet(query,db,self.patient)
                        if limited:
                            result=complete_chart.answer(query,limited,[self.patient],selection='Complete original laboratory records supplied')
                    if (not result and not self.complete_packet and self.projected_chart
                            and warehouse_gpt.subscription_planner(first_line=True)
                            and warehouse_gpt.registered_scope([self.patient],personal=True)):
                        from .tiered import chart_series, patient_source
                        result = chart_series.answer(query,self.patient,code_only=not chart_series.order_comparison(query))
                        if not result:
                            result = patient_source.answer(query,self.patient,self.chart)
                    if not result and not self.complete_packet:
                        from .tiered import chart_series
                        result = chart_series.answer(query,self.patient)
                    series_pending = any(item['kind']=='dated_chart_scope' for item in ask_context.scoped_observations([self.patient]))
                    if not result and not self.complete_packet and not series_pending:
                        from .tiered import event_facts
                        result = event_facts.answer(query,self.patient)
                    if not result and not self.complete_packet and not series_pending:
                        from .tiered import capability_router
                        result = capability_router.dispatch(query, person=self.patient)
                    if (not result and self.complete_packet and warehouse_gpt.subscription_planner(first_line=True)
                            and warehouse_gpt.registered_scope([self.patient], personal=True)):
                        result = complete_chart.answer(query, self.complete_packet, [self.patient])
                    elif not result:
                        result = app._single(SimpleNamespace(path=None, allow_live=True), query, cohort=[self.patient])
                except (TimeoutError, TimeoutExpired, models.ProviderUnavailable, models.ProviderLimit):
                    result = None
                if not result:
                    waiting = True
                    result = app._not_answered(question, 'The chart reader did not finish this request.')
            usage = budget.finish(result=result)
        except Exception as exc:
            budget.finish(error=str(exc))
            raise
        finally:
            store.DB_OVERRIDE.reset(token)
        result = answer_release.finalize(question, {**result, 'release_interrupted': waiting}, context,
                                         record_database=self.chart)
        if (result.get('planner_receipt') or {}).get('source_read_recipe'):
            from .tiered import evidence_first
            token = store.DB_OVERRIDE.set(self.chart)
            try:
                evidence_first.after_release(result)
            finally:
                store.DB_OVERRIDE.reset(token)
        answer = result['answer']
        visible = {'question': question, 'patient': self.patient, 'source_sha256': self.identity,
                'status': answer['status'], 'answer': answer.get('headline'), 'rows': answer.get('table') or [], 'evidence_tables':answer.get('evidence_tables') or [], 'caveats': chart_caveats(answer),
                'route': result.get('planner_receipt', {}).get('final_tier'),
                'tool_selection': next((o['evidence'] for o in reversed(context['observations']) if o['kind']=='capability_dispatch'),None), 'usage': usage, 'model_calls': usage.get('api_calls'), 'known_usd': usage.get('known_owned_api_estimate_usd'),
                'pricing_complete': usage.get('usd_known'), 'execution_path':ask_context.execution_path(result,context)}
        from .clinical.chart_order_context import add_order_context
        add_order_context(self.chart,self.patient,visible)
        checkpoint = result.get('clarification_checkpoint')
        visible['release_decision'] = result['release_decision']
        for key in ('local_evidence_readers','escalation_budget'):
            if result.get(key):visible[key]=result[key]
        if receipt := result.get('planner_receipt', {}).get('research_intent_receipt'):
            visible['research_intent_receipt'] = receipt
        if 'evidence_contract' in result:
            visible['evidence_contract'] = result['evidence_contract']
        if 'record_citations' in result:
            visible['record_citations'] = result['record_citations']
        if 'interpretation_references' in answer:
            visible['interpretation_references'] = answer['interpretation_references']
        if shared_trace:
            visible['chart_route_trace'] = shared_trace
        if waiting or checkpoint:
            self.continuations.mkdir(exist_ok=True, parents=True)
            conversation = conversation or 'chart-'+secrets.token_hex(16)
            if waiting:
                prompt = {'slot':'patient_chart_scope','question':'Would you like to continue the original question or specify a date, visit, or document?',
                          'options':[{'id':'continue','label':'Continue original question','meaning':'Keep the original scope.'}]}
                checkpoint = {'calls':[],'pause':{'request':prompt},'chart_context':context}
                visible.update(status='unfinished',answer='The chart reader stopped before it could deliver an answer. Your question and the evidence already found are saved.')
            checkpoint = {**checkpoint, 'chart_context':context}
            visible['clarification'] = clarification.publish(self.continuations, conversation, question,
                {'clarification_checkpoint':checkpoint})['clarification']
        from .clinical.answer_check import checked_public
        return checked_public(question, visible, context)

