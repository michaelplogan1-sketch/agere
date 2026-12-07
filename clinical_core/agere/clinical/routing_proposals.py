"""Combine checked local router proposals, deferring conflicting decisions."""
import os

import numpy as np

from . import component_learning, learned_router


def _extension(primary):
    extra = primary.get('extension')
    if not isinstance(extra,dict) or any(extra.get(key)!=primary.get(key) for key in
            ('version','labels','cues','feature_kind','encoder_identity','encoder_reference','lexical_scale')):
        return None
    try:
        weights = np.asarray(extra['weights'],dtype=np.float64)
        bias = np.asarray(extra['bias'],dtype=np.float64)
        if (weights.shape!=primary['W'].shape or bias.shape!=primary['b'].shape
                or not np.isfinite(weights).all() or not np.isfinite(bias).all()
                or not 0<extra['temperature'] or not 0<=extra['threshold']<=1.01):
            return None
        return {**extra,'W':weights,'b':bias}
    except (KeyError,TypeError,ValueError):
        return None


def decide(question, encoder, model=None):
    """Use one local feature read and defer when confident proposals disagree."""
    if os.environ.get('AGERE_LEARNED_ROUTER','on')=='off':
        return None,{'used':False,'reason':'disabled'}
    try:
        primary = model or learned_router.load()
        supplemental = _extension(primary) if primary else None
        if supplemental is None:
            return learned_router.decide(question,encoder,primary)
        if primary.get('feature_kind')=='lexical':
            features = np.asarray([learned_router.LEXICAL_SCALE*learned_router.lexical(question)])
        else:
            encoder = component_learning.model_encoder(primary,encoder)
            if getattr(encoder,'identity',None)!=primary['encoder_identity']:
                raise ValueError('Encoder differs from the one the router was trained with')
            features = learned_router.features([question],encoder)
        candidates = []
        for name,head in (('incumbent',primary),('supplemental',supplemental)):
            p = learned_router.probabilities(head,features)[0]
            best = int(p.argmax())
            label = learned_router.LABELS[best]
            threshold = learned_router.gate_threshold(head)['threshold']
            confident = bool(p[best]>=threshold and label in learned_router.SHORTCUT)
            candidates.append({'router':learned_router.VERSION,'head':name,'used':confident,'label':label,
                'probability':round(float(p[best]),4),'threshold':threshold,'api_usd':0.0,
                'top':[(learned_router.LABELS[i],round(float(p[i]),4)) for i in np.argsort(-p)[:3]]})
        original, extra = candidates
        if original['used'] and extra['used'] and original['label']!=extra['label']:
            return None,{**original,'head':'disagreement','used':False,'proposed_labels':[original['label'],extra['label']]}
        receipt = original if original['used'] or not extra['used'] else extra
        return (receipt['label'] if receipt['used'] else None),receipt
    except (KeyError,TypeError,ValueError,RuntimeError,OSError) as exc:
        return None,{'used':False,'reason':str(exc)[:200]}
