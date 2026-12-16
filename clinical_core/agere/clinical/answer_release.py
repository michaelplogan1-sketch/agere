"""Record a pre-send assessment without modifying the response or buying a model call."""
import re

from ...contracts import digest


# These signals inspect public output, not planner intent. A term match alone
# never certifies correctness or causes a historical answer to be withheld.
_VISIBLE_OUTPUT = (
    ('money', r'\b(?:paid (?:dollars|in total)|paid amounts?|owed in total|out.of.pocket|spending|paid dollars)\b',
     r'\$\s*[\d,]+|\b[\d,.]+\s*(?:dollars?|usd)\b|(?:paid|responsibility|spending|cost)[_ \w]{0,30}(?:dollars|cents)'),
    ('quotation', r'\b(?:(?:please |give (?:me |us )?|include |provide )quot(?:e|es|ations?)|excerpts?|verbatim|own words|original wording)\b',
     r'[“"][^“”"\n]{5,}[”"]|source_words|verbatim|original_excerpt|exact_quote'),
    ('date', r'\b(?:latest|earliest|first|last) (?:claim |visit |dispensing |available |recorded |service )?dates?\b',
     r'\b(?:19|20)\d{2}[-/]\d{1,2}[-/]\d{1,2}\b|\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]* \d{1,2}'),
)

def inspect_outputs(clauses, answer, context):
    # Serialize cell values separately to avoid mistaking JSON syntax for a quotation.
    tables = [*(answer.get('evidence_tables') or []), {'rows': answer.get('table') or []}]
    parts = [str(answer.get('headline') or '')]
    for table in tables:
        if isinstance(table, dict):
            parts.extend(str(column) for column in table.get('columns') or [])
            for row in table.get('rows') or []:
                if isinstance(row, dict):
                    parts.extend(str(value) for pair in row.items() for value in pair)
                elif isinstance(row, (list,tuple)):
                    parts.extend(str(value) for value in row)
    visible = ' '.join(parts)
    checked_note_source = any(item.get('kind') == 'read_only_query'
                              and item['evidence'].get('complete')
                              and re.search(r'\b(?:clinical_note|document|hie_document)\b', item['evidence'].get('sql', ''), re.I)
                              for item in context.get('observations') or [])
    allows_empty = bool(re.search(r'if (?:there are )?no (?:such |matching )?notes', ' '.join(clauses), re.I))
    explains_empty = bool(re.search(r'no (?:matching )?notes? (?:matched|found)|no note excerpts|zero matching notes', visible, re.I))
    return [{'clause':clause, 'kind':kind, 'output_marker_seen':bool(re.search(marker, visible, re.I)),
             'conditional_empty_explained':kind=='quotation' and allows_empty and checked_note_source and explains_empty}
            for clause in clauses for kind, request, marker in _VISIBLE_OUTPUT if re.search(request, clause, re.I)]


def assess(question, result, context=None):
    """A shadow signal. A planner's asserted completeness is not independent evidence."""
    context = context or {}
    original = context.get('original_question') or question or ''
    answer = result.get('answer') or {}
    if not isinstance(answer, dict):
        answer = {'headline': answer, 'status': result.get('status'),
                  'table': result.get('rows'), 'evidence_tables': result.get('evidence_tables')}
    tables = answer.get('evidence_tables') or []
    status = answer.get('status')
    missing = [v for v in answer.get('missing') or [] if isinstance(v, str) and v.strip()]
    obs = context.get('observations') or []
    sources = [item for item in obs if item.get('kind') in
               ('read_only_query', 'complete_chart', 'note_passages', 'reading_relation', 'opened_document')]
    clauses = [s.strip() for s in re.split(r'(?<=[?!])\s+|\s*;\s*|(?<=\.)\s+(?=[A-Z])', original) if s.strip()]
    bound = [field.get('request', '') for item in obs if item.get('kind') == 'available_answer_fields'
             for field in item['evidence'].get('fields', []) if field.get('observations')]
    # Track precisely which original phrases have an explicit evidence binding. Unbound prose
    # can still be correct, including qualified negative findings and valid calculations.
    findings = [{'clause': clause, 'bound_phrases': [phrase for phrase in dict.fromkeys(bound)
                 if phrase and phrase.casefold() in clause.casefold()]} for clause in clauses]
    clarification = result.get('clarification') or (result.get('clarification_checkpoint') or {}).get('pause', {}).get('request') or {}
    prompt = str(clarification.get('question', ''))
    checks = inspect_outputs(clauses, answer, context)
    if status in ('unfinished','failed','error') or result.get('release_interrupted'):
        decision = 'unfinished'
    elif clarification.get('slot') == 'chart_interpretation':
        decision = 'resume_analysis'
    elif clarification or status == 'clarify':
        schema = re.search(r'\b(?:which|what)\b.{0,70}\b(?:field|column|table|warehouse code)\b', prompt, re.I)
        decision = 'inspect_source' if schema else 'clarify_intent'
    elif status in ('partial','unanswered','not_answered','no_answer') or missing:
        decision = 'repair_open_findings'
    elif not answer.get('headline') and not (answer.get('table') or tables):
        decision = 'unfinished'
    elif any(not check['output_marker_seen'] and not check['conditional_empty_explained'] for check in checks):
        decision = 'inspect_delivery'
    else:
        decision = 'delivered_for_review'
    return {'version': 1, 'mode':'shadow', 'decision':decision, 'question_digest':digest(original),
            'source_digest':digest(context['source']) if context.get('source') is not None else None,
            'public_output_checks':checks, 'requested_findings':findings, 'open_findings':missing, 'observed_source_steps':len(sources),
            'visible_evidence_tables':len(tables)}


def bind_primary_finding(question, result, operation, finding, wording, people=None):
    """Keep the primary source values together in both the first sentence and the evidence table."""
    answer = result['answer']
    lead = wording.format_map(finding)
    summary = dict(title='Primary finding', columns=list(finding), rows=[list(finding.values())])
    answer.update(headline=lead+'\n\n'+answer['headline'], evidence_tables=[summary, *answer['evidence_tables']])
    bind_computation(question, result, operation, people)


def bind_computation(question, result, operation, people=None):
    """Bind code-rendered, verified findings to this request. Model text cannot create a binding."""
    from copy import deepcopy
    from . import ask_context
    state = ask_context.current()
    if not state or not state.get('source'):
        return
    answer = result['answer']
    view = {name:deepcopy(answer[name]) for name in ('headline','table','evidence_tables','status','limitations') if name in answer}
    binding = dict(original=digest(state['original_question']), effective=digest(question),
                   source=digest(state['source']), operation=operation, view=view)
    key = digest(binding)
    ask_context.remember('verified_output', dict(key=key, **binding), cohort=people)
    result['planner_receipt']['verified_output'] = key


def finalize(question, result, context, *, record_database=None):
    from . import evidence_contract
    from .answer_check import checked_public

    rendered = _render(question, result, context or {})
    scoped = evidence_contract.protect(rendered, context, database=record_database)
    checked=checked_public(question, scoped, context)
    from . import request_guard
    guard=request_guard.current()
    if guard:
        guard.finish(checked)
        checked['escalation_budget']=guard.receipt()
    return checked


def _render(question, result, context):
    """Render checked facts from their original rows on both entry points, or withhold a mismatched binding."""
    from copy import deepcopy
    receipt = result.get('planner_receipt') or {}
    key = receipt.get('verified_output')
    if not key:
        if receipt.get('handoff_policy') == 'scoped_read_only_analyst':
            review = next((o['evidence'] for o in reversed(context.get('observations', []))
                           if o['kind'] == 'analyst_finding_review'), None)
            if review:
                if (not review.get('complete') and not result.get('clarification_checkpoint')
                        and not result.get('clarification') and not result.get('workflow')):
                    from ..tiered import routine_counts
                    recovered = routine_counts.recover(question,context.get('observations',[]))
                    if recovered is not None:
                        sealed = recovered['planner_receipt'].get('verified_output')
                        if sealed:
                            return _render(question,{**result,'answer':recovered['answer'],'graph':recovered['graph'],
                                'planner_receipt':{**receipt,'verified_output':sealed,'recovered_from_complete_sql':True}},context)
                from .answer_check import materialize
                result = materialize(question,result,review,context)
                from .finding_presentation import present
                result={**result,'answer':present(question,result['answer'],review,context)}
                notes=next((o['evidence'] for o in reversed(context.get('observations',[])) if o['kind']=='scheduled_note_coverage'),None)
                if notes:
                    answer=dict(result['answer'])
                    answer['headline']=(f"Original note review completed for {notes['reviewed']} of {notes['selected']} eligible notes.\n\n"+answer['headline'])
                    if notes['excerpts']:
                        table=dict(title='Original chart excerpts selected in the previsit review',columns=notes['columns'],rows=notes['excerpts'])
                        answer['evidence_tables']=[table,*answer.get('evidence_tables',[])]
                        answer['show_evidence_with_answer']=True
                    schedule=notes.get('schedule')
                    if schedule:
                        answer['evidence_tables']=[schedule,*answer.get('evidence_tables',[])]
                        answer['show_evidence_with_answer']=True
                    if notes['reviewed']<notes['selected']:
                        if schedule:
                            people=len({row[0] for row in schedule['rows']})
                            positive=len({row[0] for row in schedule['rows'] if row[2]})
                            answer['headline']=(f"Of {people} scheduled patients, {positive} had an original note with confirmed wording. "
                                f"The review reached a decision for {notes['reviewed']} of {notes['selected']} eligible notes. "
                                f"{notes['selected']-notes['reviewed']} remain unresolved. The patient table gives the latest supported "
                                "finding, the original words and where an unresolved note could change the result.")
                            answer['evidence_tables']=[schedule]+([table] if notes['excerpts'] else [])
                        reason='Some eligible original notes remain unresolved. An absence of documentation is unconfirmed.'
                        answer.update(status='partial',missing=[*answer.get('missing',[]),reason])
                        review={**review,'complete':False,'open':[*review.get('open',[]),reason]}
                    result={**result,'answer':answer}
                assessment = assess(question, result, context)
                decision = 'source_reads_bound' if review['complete'] else 'partial_findings'
                return {**result, 'release_decision':{**assessment,'mode':'enforced','decision':decision,
                        'supported_findings':len(review['findings']),'open_findings':review['open']}}
        # A code-rendered table can answer every numeric item and still omit a
        # directly requested limit on what an observational comparison establishes.
        from ..tiered.evidence_delivery import interpretation_limit
        answer=result.get('answer') or {}
        if isinstance(answer,dict) and answer.get('status') in ('answered','partial') and answer.get('table'):
            for clause in re.split(r'[?;.!]',question):
                if not re.search(r'\b(?:whether|does|can|could|would|do)\b.{0,65}\b(?:show\w*|prov\w*|establish\w*|demonstrat\w*)\b',clause,re.I):
                    continue
                limit=interpretation_limit(question,{'clause':clause.strip(),'kind':'causation'})
                text=answer.get('headline') or ''
                if limit and not re.search(r'(?:cannot|can.not|does not|do not|cannot by itself|can.t).{0,65}(?:caus|why)',text,re.I):
                    result={**result,'answer':{**answer,'headline':text+' '+limit}}
                    break
        return {**result,'release_decision':assess(question,result,context)}
    evidence = next((o['evidence'] for o in reversed(context.get('observations',[]))
                     if o['kind']=='verified_output' and o['evidence']['key']==key),{})
    binding = {k:v for k,v in evidence.items() if k!='key'}
    if (digest(binding)!=key or evidence.get('original')!=digest(context.get('original_question')) or
            evidence.get('source')!=digest(context.get('source')) or
            evidence.get('effective')!=digest(result.get('question') or question)):
        answer={'status':'partial','answer_type':'text','headline':'The requested findings could not be verified against the selected records.',
                'table':[],'evidence_tables':[],'missing':['A matching source and question are required to calculate these findings.']}
        return {**result,'answer':answer,'release_decision':{'mode':'enforced','decision':'source_binding_unresolved'},
                'graph':{'interpretation':question,'coverage':'unsupported','nodes':[]}}
    view=evidence['view']
    repaired=any(result['answer'].get(k)!=v for k,v in view.items())
    answer={**result['answer'],**deepcopy(view)}
    assessment=assess(question,{**result,'answer':answer},context)
    return {**result,'answer':answer,'release_decision':{**assessment,'mode':'enforced',
            'decision':'restored_verified_findings' if repaired else 'verified_findings','operation':evidence['operation']}}
