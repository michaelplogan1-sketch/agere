"""Recover a self-contained request that the conversation router considers a follow-up."""
import json
import re
from urllib.error import URLError
from . import ask_context
from ..tiered import warehouse_gpt, models, provider_availability

# Saved objects must be resolved by the server before a query is allowed to execute.
EXTERNAL = re.compile(
    r'\b(?:previous|earlier|last|prior|saved|above|preceding|original)\s+'
    r'(?:answer|response|analysis|(?:patient\s+)?list|cohort|population|group|conversation|chat)\b|'
    r'\b(?:we|you|I)\s+(?:(?:just|already|previously|earlier)\s+)?'
    r'(?:listed|identified|selected|returned|saved|showed|mentioned)\b|'
    r'\b(?:as (?:discussed|above)|from (?:earlier|before)|in (?:that|our last) (?:answer|chat))\b', re.I)
CHART_CODE_COHORT = re.compile(
    r'\b[A-Z][0-9][A-Z0-9]\.[A-Z0-9]{1,4}\s+chart(?:[ -]+(?:diagnosis|condition))?\s+cohort\b', re.I)
POPULATION_REFERENCE = re.compile(
    r'\b(?:that list|those patients|these patients|same group|of them|selected patients|this cohort)\b', re.I)

BINDING = """Decide whether a first message defines its own population. There is no preceding turn.
A population can be defined anywhere in the question by an index event, eligibility criteria, or named source cohort.
A same-person join or repeated reference to a set defined in this message is local.
If any reference requires earlier results, patient IDs, or a selection that is absent, return {"scope":"unresolved"}.
For a self-contained request return {"scope":"local","definition":"exact contiguous quote that defines the population",
"reference":"exact contiguous quote that might otherwise refer to history"}. Copy both spans exactly from the original.
A filter, date, audience, or possessive on its own is insufficient to define a population.
Interpret only the wording. Do not answer the question or access records."""

def event_population(question):
    """The observed event itself can define membership, without a payer roster."""
    if EXTERNAL.search(question) or re.search(r'\battribut\w*|\benroll\w*|\bmy panel\b|\bdiagnos\w*|\bclaims?\b',question,re.I):
        return None
    match=re.search(r'\b(?:patients?|people|persons?|members?)\s+(?:(?:who|with|with a)\s+)?'
                    r'(?:had|have|received|underwent|completed|with)\s+[^?;]{3,155}',question,re.I)
    if match and re.search(r'\b(?:numeric|lab(?:oratory)?|measurement|admission|discharge|fill|appointment|procedure|visit|test|result)s?\b',match[0],re.I):
        return match[0]
    return None


def local_population(question):
    if EXTERNAL.search(question) or missing_scope(question) or not warehouse_gpt.registered_scope(None):
        return False
    chart_cohort = CHART_CODE_COHORT.search(question)
    if chart_cohort and not POPULATION_REFERENCE.search(question[:chart_cohort.start()]):
        ask_context.remember('population_definition', {'definition':chart_cohort[0],
            'authority':'explicit chart diagnosis code in the original question'})
        return True
    definition = event_population(question)
    if definition:
        ask_context.remember('population_definition',{'definition':definition,'authority':'event-defined population in the original question'})
        return True
    from ..tiered import structured_source, structured_workflows
    text = question.casefold()
    ed_returns = structured_workflows.ed_return_after_discharge(
        text,structured_workflows.values(structured_workflows.CODE,text),structured_workflows.period(text))
    if ed_returns is not None:
        ask_context.remember('population_definition', {
            'definition':'Inpatient index visit groups with a known discharge date',
            'principal_code':ed_returns.params['code'],
            'start':ed_returns.params['start'],
            'end':ed_returns.params['end'],
            'authority':'Explicit index start period and principal diagnosis in the original question',
        })
        return True
    comparison = structured_workflows.visit_comparison(text)
    if comparison is not None:
        ask_context.remember('population_definition', {
            'definition':'Principal diagnosis inpatient groups by start year',
            'principal_code':comparison['code'],
            'index_years':[comparison['first'],comparison['second']],
            'authority':'Explicit two start years and principal diagnosis in the original question',
        })
        return True
    index_params = structured_source.inpatient_return_parameters(question)
    if index_params is not None:
        ask_context.remember('population_definition', {
            'definition':'Inpatient index visit groups with a known discharge date',
            'principal_code':index_params['code'],
            'index_years':[value for key,value in index_params.items() if key.startswith('year')],
            'authority':'Explicit index start years and principal diagnosis in the original question',
        })
        return True
    disposition_params = structured_source.inpatient_disposition_parameters(question)
    if disposition_params is not None:
        ask_context.remember('population_definition', {
            'definition':'Principal diagnosis inpatient groups by start date',
            'principal_code':disposition_params['code'],
            'start':disposition_params['start'],
            'end':disposition_params['end'],
            'authority':'Explicit start period and principal diagnosis in the original question',
        })
        return True
    # A first-turn index population can be stated in a later sentence. References
    # to its appointments or its discharges are local to this question.
    index = re.search(r'\b(?:for|among)\s+(?:all\s+|known\s+|observed\s+)*(?:(?:19|20)\d{2}\s+)?'
                      r'inpatient\b[^?.;]{0,75}?\b(?:discharges?|admissions?|stays?)\b[^?.;]{0,150}',question,re.I)
    if (index and re.search(r'\b(?:19|20)\d{2}\b',index[0]) and re.search(r'\bprincipal\b',index[0],re.I)
            and not POPULATION_REFERENCE.search(question[:index.start()])):
        ask_context.remember('population_definition',{'definition':index[0],'authority':'explicit dated inpatient population and principal diagnosis in the original request'})
        return True
    try:
        request=json.dumps({'question':question},ensure_ascii=False)
        if warehouse_gpt.subscription_planner():
            text, _ = models._claude(models.SLM, BINDING+' Return one JSON object.', request, timeout=35, effort='low')
        elif provider_availability.blocked('openai'):
            text, _ = models._claude(models.LLM, BINDING+' Return one JSON object.', request, timeout=45, effort='low')
        else:
            try:
                text, _ = warehouse_gpt.complete(warehouse_gpt.PLANNER, BINDING, request, timeout=25)
            except (URLError, TimeoutError, models.ProviderUnavailable, models.ProviderLimit):
                text, _ = models._claude(models.LLM, BINDING+' Return one JSON object.', request, timeout=45, effort='low')
        reply = json.loads(text)
    except (ValueError, TypeError):
        return False
    if not isinstance(reply,dict) or reply.get('scope') != 'local':
        return False
    definition, reference = reply.get('definition'), reply.get('reference')
    if not all(isinstance(span,str) and span.strip() and span in question for span in (definition,reference)):
        return False
    if (len(definition.split()) < 3 or definition==reference or reference.casefold() in definition.casefold()
            or re.search(r'\b(?:same|those|previous|saved) (?:cohort|list|group|population)\b',definition,re.I)):
        return False
    ask_context.remember('population_definition', {'definition':definition,'reference':reference,'authority':'verbatim spans in original request'})
    return True

def missing_scope(question):
    from ..tiered import bound_evidence
    if bound_evidence.needs_clinician_identity(question):
        dated = bool(bound_evidence.dates_in(question)[0] or re.search(r'\btomorrow\b',question,re.I))
        return ('Which clinician or panel should I use?' if dated else
                'Which clinician or panel should I use, and what date is the clinic?')
    network = re.search(r'\b(?:our|the|this)\s+(?:health[ -]system|network|ACO)\b',question,re.I)
    cohort = re.search(r'\b(?:patients?|members?|population|HFrEF|heart failure|CKD|diabetes|readmissions?)\b',question,re.I)
    if network and cohort and not event_population(question):
        effective_period=re.search(r'\b(?:service|discharge|admission|fill|visit|start)[- ]month\b|\bmonth (?:of|the|they)\b',question,re.I)
        assigns=re.search(r'\b(?:attribut\w*|enroll\w*)\b',question,re.I)
        observed=re.search(r'\b(?:discharges?|admissions?|visits?|dispensings?|claims?|specimens?)\b',question,re.I)
        # Attribution can be anchored to a reporting date or period end independently
        # of the service month. The registered source resolves the roster's identity.
        named_roster = re.search(r'\b(?:[A-Z][A-Z0-9_-]{2,}[- ](?i:attributed)|(?i:attributed|enrolled|assigned)\s+(?i:to)\s+(?:[A-Z][A-Z0-9_-]{2,}|[A-Za-z]+[-_][A-Za-z0-9_-]+))\b',question)
        roster_clock = re.search(r"\b(?:quarter|month|year|period)[- ]end|\b(?:last|final|first) month|\b(?:as of|on or before|during|through)\b",question,re.I)
        if named_roster and roster_clock and re.search(r'\b(?:19|20)\d{2}\b',question) and not EXTERNAL.search(question):
            return None
        if assigns and effective_period and observed and re.search(r'\b(?:19|20)\d{2}\b',question):
            # The request already defines enrollment and the event clock. The source
            # resolves named programs. Any later ambiguity can retain these facts.
            return None
        membership = re.search(r'chart[ -](?:recorded|diagnos)|recorded (?:diagnos|condition)|claims[ -](?:defined|inclusive)|(?:attributed|enrolled|assigned) (?:members|patients)|patient IDs',question,re.I)
        cutoff = re.search(r'(?:available|received|known|reported) (?:as of|by|through|on or before)|run[ -]?out|late[ -]arriving|later claims',question,re.I)
        if not membership or not cutoff:
            choices=[]
            if not membership:choices.append('which population to use (chart-recorded diagnoses or attributed members including claims)')
            if not cutoff:choices.append('whether to use only records available by the review date or include later claims')
            return 'Please specify '+' and '.join(choices)+'.'
    if (re.search(r'\b(?:our|the)\s+(?:sepsis|heart.failure|readmission|mortality|infection)\s+rate\b',question,re.I)
            and not re.search(r'\b(?:per|among|between|within|during|denominator|last|past|days?|months?|years?|20\d\d)\b',question,re.I)):
        return 'Which outcome should count, which patient or encounter population and facilities should form the denominator, and over what period?'
    return None


def missing_population(stack, question):
    from ..tiered import app
    prompt = missing_scope(question)
    if prompt and app._interactive(stack):
        return app._clarify(stack,question,'reading',prompt,'These details determine the population and measure.',[])
    why = 'This conversation has no saved patient list or earlier result to supply the referenced population.'
    if not app._interactive(stack):
        return app._not_answered(question,why+' Identify the cohort or its selection criteria to continue.')
    return app._clarify(stack, question, 'population',
        'Which population should this question use?', why,
        [{'id':'stated','label':'Use the eligibility criteria in this question','meaning':'Apply the eligibility criteria explicitly stated in the original question.'},
         {'id':'saved','label':'Use an earlier result','meaning':'I meant an existing result. Keep the request on hold until I open that result.'}])
