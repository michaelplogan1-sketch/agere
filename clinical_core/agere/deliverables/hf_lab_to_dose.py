"""Physician-gated progression of one synthetic HF work item."""

from contextlib import closing
import json
import math

from . import answer_context as A

SCENARIOS = ('expected_result', 'missed_draw', 'abnormal_result')
PHYSICIAN = 'Simulated HF physician'
AGENT = 'Simulated patient agent'

# The action, actor and next state are chosen by the server, using the current revision.
STEPS = {
    'awaiting_lab_plan': (('approve_lab_plan', 'Simulate physician signing lab and outreach plan', PHYSICIAN, 'awaiting_outreach'),),
    'awaiting_outreach': (('outreach', 'Simulate outreach and patient consent', AGENT, 'awaiting_draw'),),
    'awaiting_draw': (('book_draw', 'Simulate booking the lab draw', AGENT, 'draw_booked'),),
    'draw_booked': (('receive_draw', 'Simulate lab appointment outcome', 'Simulated lab', 'awaiting_result_review'),),
    'draw_missed': (('reschedule', 'Simulate resolving the barrier and rebooking', AGENT, 'draw_booked'),),
    'awaiting_result_review': (('review_result', 'Simulate physician reviewing the matched result', PHYSICIAN, 'awaiting_dose_decision'),),
    'awaiting_dose_decision': (
        ('sign_dose_change', 'Simulate physician signing the entered dose change', PHYSICIAN, 'awaiting_instructions'),
        ('sign_hold', 'Simulate physician signing a hold on titration', PHYSICIAN, 'physician_follow_up'),
    ),
    'abnormal_result': (('sign_hold', 'Simulate physician signing a hold on titration', PHYSICIAN, 'physician_follow_up'),),
    'awaiting_instructions': (('confirm_instructions', 'Simulate communicating the signed dose and recording teach-back', AGENT, 'awaiting_follow_up'),),
    'awaiting_follow_up': (('book_follow_up', 'Simulate booking the signed follow-up', AGENT, 'follow_up_booked'),),
    'follow_up_booked': (('record_follow_up', 'Simulate recording follow-up evidence', AGENT, 'awaiting_closure'),),
    'awaiting_closure': (('close_loop', 'Simulate physician acknowledging follow-up', PHYSICIAN, 'complete'),),
    'physician_follow_up': (),
    'complete': (),
}


def _binding(context, item):
    if (context.get('synthetic') is not True or item.get('synthetic') is not True
            or item['program'] != 'hf_lab' or item['context_id'] != context['id']
            or (context.get('planner_receipt') or {}).get('route') != 'registered_hf_care_review'):
        raise ValueError('Open a synthetic lab task from the HF pilot.')
    row = next((r for r in context['answer']['table'] if r['patient_id'] == item['patient_id']), None)
    if not row or not row.get('needs_lab_review') or len(row.get('dose_review') or []) != 1:
        raise ValueError('This pilot requires one source-linked medication review and a lab review flag.')
    return row['dose_review'][0]


def _order_input(details):
    if not isinstance(details, dict) or set(details) != {'current_daily_mg', 'dose_mg', 'frequency', 'follow_up_days'}:
        raise ValueError('Enter the signed dose, frequency and follow-up interval.')
    current, amount = details['current_daily_mg'], details['dose_mg']
    frequency, days = details['frequency'], details['follow_up_days']
    if (any(type(n) not in (int, float) or not 0 < n <= 10000 or not math.isfinite(n) for n in (current, amount))
            or frequency not in ('once daily', 'twice daily') or type(days) is not int or not 1 <= days <= 365):
        raise ValueError('Enter the reconciled daily dose, new dose per administration, frequency and follow-up interval.')
    daily = amount * (2 if frequency == 'twice daily' else 1)
    if daily <= current:
        raise ValueError('Enter an increase over the reconciled daily dose, or sign a hold.')
    return {'current_daily_mg': current, 'dose_mg': amount, 'route': 'oral',
            'frequency': frequency, 'follow_up_days': days}


def _move(item, loop, action, details, receipt_id):
    """Record one server-authored synthetic event using the saved plan and fixture."""
    command = next((step for step in STEPS[loop['stage']] if step[0] == action), None)
    if command is None:
        raise ValueError('That step is unavailable at the current state. Open the latest work item.')
    _, label, actor, stage = command
    refs = {}
    if action == 'approve_lab_plan':
        loop['lab_order'] = {'id': receipt_id, 'tests': ['potassium', 'creatinine with eGFR'], 'signed_by': PHYSICIAN}
        reason = 'Physician approved outreach, named the review owner, and signed the simulated lab order.'
    elif action == 'outreach':
        refs['order_id'] = loop['lab_order']['id']
        reason = 'Simulated patient agreed to the lab plan and confirmed preferences for follow-up.'
    elif action in ('book_draw', 'reschedule'):
        loop['draw_attempt'] += 1
        loop['appointment'] = receipt_id
        refs.update(order_id=loop['lab_order']['id'], appointment_id=receipt_id, attempt=loop['draw_attempt'])
        reason = 'The agent booked a draw under the existing signed lab order.'
    elif action == 'receive_draw':
        refs.update(order_id=loop['lab_order']['id'], appointment_id=loop['appointment'])
        if loop['scenario'] == 'missed_draw' and loop['draw_attempt'] == 1:
            stage = 'draw_missed'
            reason = 'The draw was missed. The order remains open and the agent can rebook. No result or dose decision was recorded.'
        else:
            flag = 'abnormal' if loop['scenario'] == 'abnormal_result' else 'within_plan'
            result = {'id': receipt_id, 'order_id': loop['lab_order']['id'], 'patient_id': item['patient_id'],
                      'appointment_id': loop['appointment'], 'flag': flag, 'synthetic': True}
            loop['lab_result'] = result
            refs['result_id'] = result['id']
            if flag == 'abnormal':
                stage = 'abnormal_result'
                reason = 'The matched result is flagged abnormal. Dose changes are blocked and the simulated physician owns review.'
            else:
                reason = 'The simulated lab returned a result matched to the patient, appointment and signed order.'
    elif action == 'review_result':
        result = loop['lab_result']
        if result['flag'] != 'within_plan' or result['patient_id'] != item['patient_id'] or result['order_id'] != loop['lab_order']['id']:
            raise ValueError('The signed lab order needs a matched, reviewed result before a dose decision.')
        loop['result_review'] = {'id': receipt_id, 'result_id': result['id'], 'reviewed_by': PHYSICIAN}
        refs['result_id'] = result['id']
        reason = 'Physician reviewed the matched result and reconciled the medication for this simulated decision.'
    elif action == 'sign_dose_change':
        result = loop['lab_result']
        review = loop['result_review']
        if (result['flag'] != 'within_plan' or result['patient_id'] != item['patient_id']
                or result['order_id'] != loop['lab_order']['id'] or review['result_id'] != result['id']):
            raise ValueError('A reviewed result is required for this dose change.')
        order = _order_input(details)
        refs.update(result_id=result['id'], review_id=review['id'], dose_order_id=receipt_id)
        loop['dose_order'] = {'id': receipt_id, 'medication': loop['medication']['drug'], **order,
                              'signed_by': PHYSICIAN, 'result_id': result['id'], 'review_id': review['id']}
        reason = 'Physician signed the exact entered dose, frequency and follow-up interval in the simulation.'
    elif action == 'sign_hold':
        result = loop['lab_result']
        loop['dose_hold'] = {'id': receipt_id, 'signed_by': PHYSICIAN, 'result_id': result['id']}
        refs['result_id'] = result['id']
        reason = 'Physician signed a hold on titration. The physician owns further review and follow-up.'
    elif action == 'confirm_instructions':
        refs['dose_order_id'] = loop['dose_order']['id']
        loop['teach_back'] = {'id': receipt_id, 'dose_order_id': loop['dose_order']['id'],
                             'acknowledged': True}
        reason = 'The agent read back the signed instructions and recorded the simulated patient’s teach-back.'
    elif action == 'book_follow_up':
        loop['follow_up_appointment'] = receipt_id
        refs.update(dose_order_id=loop['dose_order']['id'], follow_up_days=loop['dose_order']['follow_up_days'])
        reason = 'The agent scheduled follow-up within the interval on the simulated signed plan.'
    elif action == 'record_follow_up':
        loop['follow_up_evidence'] = {'id': receipt_id, 'appointment_id': loop['follow_up_appointment'],
                                      'dose_order_id': loop['dose_order']['id'], 'synthetic': True,
                                      'patient_report': 'Confirmed the signed instructions and reported no new concerns.'}
        refs.update(follow_up_appointment_id=loop['follow_up_appointment'], dose_order_id=loop['dose_order']['id'])
        reason = 'At the scripted follow-up the patient confirmed the signed instructions and reported no new concerns.'
    elif action == 'close_loop':
        refs.update(follow_up_evidence_id=loop['follow_up_evidence']['id'], dose_order_id=loop['dose_order']['id'])
        reason = 'Physician acknowledged the follow-up evidence and closed the simulated loop.'
    else:
        raise ValueError('Unknown HF pilot step.')
    return stage, label, actor, reason, refs


def advance(path, request):
    keys = {'context_id', 'item_id', 'revision', 'pilot_action'}
    action = request.get('pilot_action')
    extra = {'scenario'} if action == 'start' else {'order'} if action == 'sign_dose_change' else set()
    if set(request) != keys | extra or not isinstance(action, str) or type(request['revision']) is not int:
        raise ValueError('Choose one HF pilot action on the current work item.')
    context = A.load(path, request['context_id'], current=True)
    with closing(A._db(path, context)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT revision,payload FROM work_items WHERE id=?', (request['item_id'],)).fetchone()
        if row is None or row[0] != request['revision']:
            raise ValueError('The saved work item changed. Reload to continue.')
        item = json.loads(row[1])
        if item['state'] not in ('needs_review', 'in_review'):
            raise ValueError('Reopen this staff review before continuing the simulated care plan.')
        medication = _binding(context, item)
        loop = item.get('hf_lab_to_dose')
        sequence = len(loop['receipts']) + 1 if loop else 1
        ref = f"{item['id']}:hf:{sequence}"
        if action == 'start':
            if loop or request['scenario'] not in SCENARIOS:
                raise ValueError('Choose an unused HF pilot item and a supported scenario.')
            loop = {'scenario': request['scenario'], 'medication': medication,
                    'synthetic': True, 'draw_attempt': 0, 'receipts': []}
            stage, label, actor = 'awaiting_lab_plan', 'Assign simulated physician', 'Demo operator'
            reason = 'Assigned a simulated physician for this exercise. The source clinician record remains as received.'
            refs = {'fill_record_id': medication['fill_record_id'], 'context_id': context['id']}
        else:
            if loop is None:
                raise ValueError('Start the HF pilot on this work item first.')
            stage, label, actor, reason, refs = _move(item, loop, action, request.get('order'), ref)

        now = A.now()
        receipt = {'id': ref, 'action': action, 'label': label, 'actor': actor, 'reason': reason,
                   'refs': refs, 'stage': stage, 'at': now, 'synthetic': True,
                   'external_dispatch_performed': False, 'clinical_execution_authorized': False}
        loop['receipts'].append(receipt)
        loop.update(stage=stage, next_actions=[{'id': step[0], 'label': step[1], 'actor': step[2]}
                                              for step in STEPS[stage]], review_owner=PHYSICIAN)
        item.update(hf_lab_to_dose=loop, revision=row[0] + 1, updated_at=now)
        db.execute('INSERT INTO work_requests VALUES (?,?,?)', (ref, A.fingerprint(request), json.dumps(receipt)))
        db.execute('UPDATE work_items SET revision=?,payload=? WHERE id=?', (item['revision'], json.dumps(item), item['id']))
        db.execute('INSERT INTO work_events VALUES (?,?,?)', (item['id'], item['revision'],
                   json.dumps({'action': 'hf_lab_to_dose', 'item': item})))
        fresh = A.load(path, context['id'], current=True)
        if A.source_disposition_identity(fresh) != A.source_disposition_identity(context):
            raise ValueError('Source review changed during this step. Reload the saved answer.')
    return A.inspect(path, context['id'])
