"""Bound the complete analytical request without dropping its definitions."""

MAX_QUESTION_CHARS = 12_000


class QuestionNotUnderstood(ValueError):
    """No executable interpretation; this is not evidence that source data is absent."""
    def __init__(self, message, *, attempts=None):
        super().__init__(message)
        self.attempts = attempts or []


class BoundedInvestigationIncomplete(QuestionNotUnderstood):
    """The bounded Ask route ended without a completed answer."""


def failure(exc):
    status = 'not_understood' if isinstance(exc, QuestionNotUnderstood) else 'internal_error'
    result = {'status': status, 'error': str(exc), 'data_absence_established': False}
    if hasattr(exc, 'planner_receipt'):
        from .shared_planner import economics
        result.update(new_paid_api_calls=exc.planner_receipt['new_paid_api_calls'],
                      planning_economics=economics(exc.planner_receipt),
                      evidence_discovery=exc.planner_receipt.get('evidence_discovery', []))
        # why it was not answered: every tier that tried and what it did (no proposal / declined / rejected and the reason)
        tried = [p for p in exc.planner_receipt.get('proposers') or [] if isinstance(p, dict) and p.get('outcome') != 'no proposal'
                 and not str(p.get('detail') or '').startswith('skipped: budget')]  # budget skips are listed as deferred_tiers
        result['tiers_tried'] = [{'tier': p.get('proposer'), 'outcome': p.get('outcome'), 'detail': str(p.get('detail') or '')[:300],
                                  'seconds': p.get('seconds')} for p in tried]
        # what would have run next when the answer budget ran out, and what was done about it (timing: total / per-tier seconds)
        if exc.planner_receipt.get('deferred_tiers'): result['deferred_tiers'] = exc.planner_receipt['deferred_tiers']
        if exc.planner_receipt.get('answer_timing'):
            result['answer_timing'] = exc.planner_receipt['answer_timing']
            result['background_continuation'] = exc.planner_receipt['answer_timing'].get('background_continuation')
        if exc.planner_receipt.get('stage_diagnostics'): result['stage_diagnostics'] = exc.planner_receipt['stage_diagnostics']
    return result


def validate_question(question):
    if not isinstance(question, str) or not question.strip() or len(question) > MAX_QUESTION_CHARS:
        raise ValueError(f'Question must contain 1-{MAX_QUESTION_CHARS} characters')
    return question
