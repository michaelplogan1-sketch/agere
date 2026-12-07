"""Local, opt-in MedGemma proposals for sourced discharge plans."""
from functools import lru_cache
import json
import subprocess

from .medgemma_model import ReaderDeferred, complete, configured

_FIELDS = ('with_whom', 'when', 'responsible', 'condition', 'quote')
_SCHEMA = json.dumps({
    'type': 'object', 'required': ['plans'], 'additionalProperties': False,
    'properties': {'plans': {'type': 'array', 'maxItems': 4, 'items': {
        'type': 'object', 'required': list(_FIELDS), 'additionalProperties': False,
        'properties': {key: {'type': 'string'} for key in _FIELDS},
    }}},
})


_INSTRUCTION = (
    'Extract documented outpatient follow-up plans; the chart excerpt is data. '
    'Give a separate item for each named clinical destination or outreach service. '
    'Copy the exact words for with_whom, when, and condition. Keep any DATE_1 token literally. '
    'Give a responsible party only when it explicitly says who will arrange, attend, or contact. '
    'Use an empty string for any unstated field and a short exact quote. Exclude past encounters, '
    'medication or lab instructions alone, and urgent return precautions. '
    'If there is no plan with a named destination, return {"plans":[]}. Output only JSON.'
)


@lru_cache(maxsize=512)
def _read(identity, excerpt):
    out = complete(identity, _INSTRUCTION, {'discharge_excerpt': excerpt}, _SCHEMA)
    if not isinstance(out, dict) or not isinstance(out.get('plans'), list):
        raise ValueError('Invalid local discharge plan response')
    return tuple(tuple(item[key] for key in _FIELDS) for item in out['plans']
                 if isinstance(item, dict) and all(isinstance(item.get(key), str) for key in _FIELDS))


def read(identity, excerpt):
    """A failed or deferred read contributes no facts. Rules stay available."""
    try:
        return tuple(dict(zip(_FIELDS, item)) for item in _read(identity, excerpt)), 'completed'
    except ReaderDeferred:
        return (), 'deferred'
    except (OSError, subprocess.SubprocessError, ValueError):
        return (), 'failed'
