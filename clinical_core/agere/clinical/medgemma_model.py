"""Bounded local access to the configured MedGemma checkpoint."""
import json
import os
from pathlib import Path
import subprocess

from . import answer_budget
from .foreground_priority import LOCAL_MODEL_LOCK


class ReaderDeferred(Exception):
    """The local model could not start within its available time."""


def configured():
    runner_path = os.environ.get('AGERE_LLAMA_COMPLETION')
    model_path = os.environ.get('AGERE_MEDGEMMA2_GGUF')
    if not runner_path or not model_path:
        return None
    try:
        runner, model = (Path(path).resolve(strict=True) for path in (runner_path, model_path))
        if runner.is_file() and model.is_file() and os.access(runner, os.X_OK):
            return tuple((str(path), path.stat().st_size, path.stat().st_mtime_ns) for path in (runner, model))
    except (OSError, RuntimeError):
        return None
    return None


def complete(identity, instruction, packet, schema, *, context=2048, max_tokens=225, timeout=25):
    runner, model = (item[0] for item in identity)
    data = json.dumps(packet, ensure_ascii=False).replace('<', '\\u003c').replace('>', '\\u003e')
    prompt = f'<|turn>user\n{instruction}\n{data}<turn|>\n<|turn>model\n'
    if answer_budget.cannot_finish(3) or not LOCAL_MODEL_LOCK.acquire(timeout=answer_budget.tier_remaining(2)):
        raise ReaderDeferred
    try:
        if answer_budget.cannot_finish(3):
            raise ReaderDeferred
        result = subprocess.run(
            [runner, '-m', model, '-c', str(context), '-n', str(max_tokens), '-ngl', 'all', '--temp', '0',
             '--no-conversation', '--no-display-prompt', '--no-warmup', '--fit', 'off',
             '--simple-io', '--json-schema', schema, '-f', '/dev/stdin'],
            input=prompt, capture_output=True, text=True, check=True,
            timeout=min(answer_budget.remaining(), answer_budget.tier_remaining(timeout)),
        )
    finally:
        LOCAL_MODEL_LOCK.release()
    return json.JSONDecoder().raw_decode(result.stdout.lstrip())[0]
