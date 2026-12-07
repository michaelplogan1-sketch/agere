"""Show protected prediction qualification from the active source in Ask."""
import re

from ..clinical import appointment_prediction_data, ask_context, prediction_registry
from . import primary_findings


OP = 'prediction_qualification'
INTENT = re.compile(
    r'(?:can (?:agere|we) predict|what evidence supports predicting|show (?:the )?prediction qualification for) '
    r'appointment (?:attendance|no[- ]shows)'
    r'(?: (?:from|using|on) the (?:current|original|active) (?:synthetic )?warehouse)?'
    r'(?:[?.] compare (?:to|with) (?:a|the) simple baseline)?', re.I)


def answer(question, stack):
    if INTENT.fullmatch(' '.join(question.strip().rstrip('?.').split())) is None:
        return None
    contract = appointment_prediction_data.CONTRACT
    method = 'Protected appointment disposition qualification on the active warehouse'
    try:
        registry = prediction_registry.status(stack)
        current = [row for row in registry['reports'] if row['current'] and row['task']['contract'] == contract]
    except (KeyError, TypeError, ValueError, OSError):
        current = []
    if len(current) != 1:
        reason = 'A single current source-bound appointment prediction qualification report is required.'
        result = primary_findings.deliver(question, None, OP, {}, None,
            'A qualified appointment prediction is unavailable for this warehouse.', [], method, unmet=(reason,))
        result['planner_receipt']['evidence_checklist'] = ask_context.evidence_checklist(OP, {'contract':contract}, [
            {'id':'report','request':reason,'kind':'source','status':'missing','evidence_ids':[],
             'acquisition':'Build or reattach the protected research comparison for this source snapshot.'},
        ])
        return result
    report, = current
    observations = report['source_qualification']
    comparison = report['model_report']
    models = [('Constant training prevalence', comparison.get('constant_training_prevalence'))]
    models.extend((name.replace('_',' '), model['calibrated']) for name, model in comparison['models'].items())
    rows = [{'comparison':name,'patients':row['patients'],'auroc':row['auroc'],'brier':row['brier']}
            for name, row in models if row]
    reference = report['id']
    facts = {'report_id':reference,'report_sha256':report['report_sha256'],'dataset_identity':report['dataset_identity'],
             'source_as_of':report['source_snapshot']['as_of'],'patients_assessed':observations['patients_assessed'],
             'timing_eligible_recorded_dispositions':observations['timing_eligible'],
             'explicit_kept':observations['timing_eligible_label_counts'].get('1',0),
             'explicit_no_show':observations['timing_eligible_label_counts'].get('0',0),
             'protected_development_rows':report['counts']['eligible_rows'],
             'development_validation_class_counts':report['counts']['partition_class_counts']['development_validation'],
             'status':report['status'],'clinical_prediction_authorized':False,'model_promoted':False}
    if rows:
        headline = (f'The warehouse supports a research comparison using {facts["timing_eligible_recorded_dispositions"]:,} '
                    'explicit appointment outcomes. No model is qualified to predict an individual patient’s attendance.')
    else:
        headline = 'The received records do not support a protected appointment prediction comparison for this warehouse.'
    result = primary_findings.deliver(question, None, OP, facts, None, headline, [], method, rows=rows)
    result['answer'].update(facts=facts, sources=[{'record_id':reference, 'title':report['task']['title'],
        'url':'/api/stack/prediction-qualification', 'source_sha256':report['report_sha256']}],
        limitations=[*report['readiness_gaps'], *report['limits']])
    result['planner_receipt']['evidence_checklist'] = ask_context.evidence_checklist(OP, {
        'contract':contract, 'as_of':facts['source_as_of'],
    }, [
        {'id':'report','request':'Verified qualification report for the current warehouse',
         'kind':'source','status':'confirmed','evidence_ids':[reference]},
        {'id':'clinical_prediction','request':'Independently validated decision-ready prediction model',
         'kind':'source','status':'missing','evidence_ids':[],
         'acquisition':'Establish source capture and qualify the model using independent clinical review and representative outcomes.'},
    ], source_versions={reference:report['report_sha256']})
    return result
