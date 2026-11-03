#!/usr/bin/env python3
"""Full Orca acceptance battery, then LEAVE Orca serving if every probe passes.

Failure at any point restores stock 27B. Success deliberately leaves Orca on
port 8091: this script is the authorized cutover, not a read-only trial.
Run only via a transient user systemd unit.
"""
import concurrent.futures
import datetime
import json
import os
import pathlib
import subprocess
import sys
import time
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent
SWITCH = str(pathlib.Path.home() / '.local/bin/llm-switch')
RUNTIME = pathlib.Path(os.environ.get('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}'))
RESULT = RUNTIME / 'orca-full-trial-result.json'
BASE = 'http://127.0.0.1:8091'
CHAT = BASE + '/v1/chat/completions'
MODELS = BASE + '/v1/models'


def persist(**fields):
    current = {}
    try:
        current = json.loads(RESULT.read_text())
    except (OSError, ValueError):
        pass
    current.update(fields)
    tmp = RESULT.with_name(RESULT.name + f'.{os.getpid()}.tmp')
    tmp.write_text(json.dumps(current, indent=2, default=str))
    os.replace(tmp, RESULT)
    print('RESULT:', json.dumps(fields, default=str)[:1200], flush=True)


def unit_active(name):
    return subprocess.run(['systemctl', '--user', 'is-active', name],
                          capture_output=True, text=True).stdout.strip() == 'active'


def model_ids():
    with urllib.request.urlopen(MODELS, timeout=10) as r:
        return [m['id'] for m in json.load(r)['data']]


def chat(messages, *, kwargs=None, effort=None, tools=None, max_tokens=80, timeout=300):
    payload = dict(model='local-model', messages=messages, max_tokens=max_tokens, temperature=0)
    if kwargs is not None:
        payload['chat_template_kwargs'] = kwargs
    if effort is not None:
        payload['reasoning_effort'] = effort
    if tools:
        payload['tools'] = tools
        payload['tool_choice'] = 'required'
    req = urllib.request.Request(CHAT, data=json.dumps(payload).encode(),
                                 headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = json.load(r)
    except urllib.error.HTTPError as exc:
        detail = exc.read()[:400].decode('utf-8', 'replace')
        raise RuntimeError(f'HTTP {exc.code}: {detail}') from exc
    assert body.get('model') == 'local-model', f'wrong alias: {body.get("model")}'
    assert body.get('choices'), f'no choices: {str(body)[:300]}'
    return body


def say(prompt, **kw):
    return chat([{'role': 'user', 'content': prompt}], **kw)


def content(body):
    text = body['choices'][0]['message'].get('content')
    assert isinstance(text, str) and text.strip(), f'empty completion: {str(body)[:400]}'
    return text.strip()


def retrying(fn, label):
    """vLLM vision builds can return one empty first completion after load."""
    for attempt in range(2):
        try:
            return fn()
        except Exception as exc:
            if attempt:
                raise RuntimeError(f'{label} failed twice: {exc}') from exc
            print(f'retry after {label}: {exc}', flush=True)
            time.sleep(5)


def stock_healthy():
    if not unit_active('vllm-llm.service') or unit_active('qwen27-orca.service'):
        return False
    try:
        ids = model_ids()
    except Exception:
        return False
    if 'local-model' not in ids or 'qwen3.8-27b' not in ids:
        return False
    try:
        answer = retrying(lambda: content(say('Reply exactly: STOCK_OK',
                                              kwargs={'enable_thinking': False}, max_tokens=24)), 'stock probe')
    except Exception:
        return False
    return 'STOCK_OK' in answer


def switch(target, *extra):
    print('SWITCH:', target, *extra, flush=True)
    proc = subprocess.run([SWITCH, target, *extra], text=True, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, timeout=1500)
    print('SWITCH_RESULT', target, proc.returncode, proc.stdout[-4000:], flush=True)
    return proc


# ---------------------------------------------------------------- probes

def probe_efforts():
    """Every effort level Hermes can send must not raise a template error."""
    out = {}
    out['off'] = content(retrying(lambda: say('Reply exactly: EFFORT_OFF_OK',
                                              kwargs={'enable_thinking': False}, max_tokens=24), 'effort off'))
    assert 'EFFORT_OFF_OK' in out['off'], out['off']
    for level in ('low', 'medium', 'xhigh'):
        body = retrying(lambda lv=level: say(f'Reply exactly: EFFORT_{lv.upper()}_OK',
                                             effort=lv, max_tokens=700, timeout=420), f'effort {level}')
        text = content(body)
        out[level] = text[-200:]
        assert f'EFFORT_{level.upper()}_OK' in text, f'{level}: {text[:300]}'
    return out


def probe_tools():
    tools = [{'type': 'function', 'function': {
        'name': 'set_reminder', 'description': 'Create a reminder',
        'parameters': {'type': 'object', 'properties': {
            'text': {'type': 'string'}, 'minutes': {'type': 'integer'}},
            'required': ['text', 'minutes']}}}]
    body = retrying(lambda: say('Use set_reminder to remind me to "call the studio" in 45 minutes. '
                                'Do not reply in prose.', tools=tools, max_tokens=250, timeout=300), 'tool call')
    choice = body['choices'][0]
    calls = choice['message'].get('tool_calls') or []
    assert calls, f'no tool_calls: {str(choice)[:400]}'
    fn = calls[0]['function']
    assert fn['name'] == 'set_reminder', fn
    args = json.loads(fn.get('arguments') or '{}')
    assert int(args.get('minutes')) == 45, args
    assert 'studio' in str(args.get('text', '')).lower(), args
    return {'finish_reason': choice.get('finish_reason'), 'name': fn['name'], 'arguments': args}


def probe_vision():
    proc = subprocess.run([sys.executable, str(pathlib.Path.home() /
                           '.hermes/skills/devops/local-model-llm-model-cutover/scripts/probe-vision-spatial.py'),
                           '--url', BASE, '--model', 'local-model'],
                          text=True, capture_output=True, timeout=600)
    print('VISION', proc.returncode, proc.stdout[-1500:], proc.stderr[-500:], flush=True)
    assert proc.returncode == 0, f'spatial vision probe failed: {proc.stdout[-500:]}'
    return {'exit': proc.returncode, 'output': proc.stdout.strip()[-400:]}


def probe_long_context():
    """Needle in ~32K tokens of filler, at ~60% depth. Not a 262K claim."""
    needle = 'The Element One archive passphrase is ORCA-NEEDLE-7731.'
    filler = ('Session notes continue with routine mixing log entries and no important values. ')
    block = filler * 1700                       # ~135K chars of filler
    cut = int(len(block) * 0.6)
    document = block[:cut] + needle + ' ' + block[cut:]
    prompt = ('Read the log below and answer with the passphrase only.\n\n'
              + document + '\n\nWhat is the Element One archive passphrase?')
    approx_tokens = len(prompt) // 4
    body = retrying(lambda: say(prompt, kwargs={'enable_thinking': False}, max_tokens=60, timeout=600),
                    'long context')
    text = content(body)
    assert 'ORCA-NEEDLE-7731' in text, f'needle missed: {text[:200]}'
    usage = body.get('usage') or {}
    return {'approx_prompt_tokens': approx_tokens, 'prompt_tokens': usage.get('prompt_tokens'),
            'answer': text[:120]}


def probe_quality():
    """Deterministic checks: arithmetic, strict format, multi-step instruction."""
    checks = {}
    body = retrying(lambda: say('Compute 1849 divided by 43, then add 17. '
                                'Reply with the final number only.', effort='low', max_tokens=600,
                                timeout=420), 'math')
    text = content(body)
    assert '60' in text.replace(',', ''), f'math wrong (expected 60): {text[:200]}'
    checks['math'] = text[-120:]

    body = retrying(lambda: say('List exactly three primary colours as a JSON array of lowercase '
                                'strings. Output only the JSON array.', kwargs={'enable_thinking': False},
                                max_tokens=80), 'json format')
    text = content(body)
    start, end = text.find('['), text.rfind(']')
    assert start != -1 and end > start, f'no JSON array: {text[:200]}'
    parsed = json.loads(text[start:end + 1])
    assert isinstance(parsed, list) and len(parsed) == 3, parsed
    checks['json'] = parsed

    # NOT character-level reversal: stock 27B fails that too (returned "gnirtsema"
    # for "mastering"), so it tests tokenizer quirks rather than the candidate.
    body = retrying(lambda: say('Add 12 and 30. Reply with the word TOTAL, then a colon, then the '
                                'result. No other text.', kwargs={'enable_thinking': False},
                                max_tokens=40), 'instruction')
    text = content(body)
    compact = text.replace(' ', '').upper()
    assert 'TOTAL:42' in compact, f'instruction/format wrong: {text[:120]}'
    checks['instruction'] = text[:60]
    return checks


def probe_concurrency():
    prompts = [f'Reply exactly: CONC_OK_{n}' for n in range(4)]
    started = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        answers = list(pool.map(lambda p: content(say(p, kwargs={'enable_thinking': False}, max_tokens=30)),
                                prompts))
    for n, answer in enumerate(answers):
        assert f'CONC_OK_{n}' in answer, f'slot {n}: {answer[:120]}'
    return {'answers': answers, 'wall_seconds': round(time.monotonic() - started, 2)}


def main():
    persist(stage='preflight', started=datetime.datetime.now().isoformat(),
            finished=False, orca_pass=False, left_serving=None)
    probes = {}
    try:
        assert stock_healthy(), 'stock 27B was not healthy before the cutover'
        persist(stage='stock_baseline_ok')
        check = subprocess.run([sys.executable, str(ROOT / 'verify_orca.py')], text=True,
                               capture_output=True, timeout=300)
        print('INTEGRITY', check.returncode, check.stdout.strip(), check.stderr.strip(), flush=True)
        assert check.returncode == 0, 'pinned file validation failed'

        persist(stage='switching_to_orca')
        action = switch('27b-orca')
        assert action.returncode == 0, f'Orca switch failed: {action.stdout[-800:]}'
        assert unit_active('qwen27-orca.service'), 'Orca unit not active'
        assert not unit_active('vllm-llm.service'), 'stock still active'
        ids = model_ids()
        assert 'local-model' in ids and 'qwen3.8-27b-orca' in ids, f'Orca IDs absent: {ids}'
        persist(stage='orca_up', orca_ids=ids)

        for name, fn in (('efforts', probe_efforts), ('tools', probe_tools), ('vision', probe_vision),
                         ('long_context', probe_long_context), ('quality', probe_quality),
                         ('concurrency', probe_concurrency)):
            print('PROBE', name, flush=True)
            probes[name] = fn()
            persist(stage=f'probe_{name}_passed', probes=probes)

        persist(stage='all_probes_passed', orca_pass=True, probes=probes)
    except Exception as exc:
        persist(stage='failed', error=f'{type(exc).__name__}: {exc}', probes=probes)
        try:
            restored = switch('27b', '--force')
            persist(stage='rolled_back_to_stock', finished=True, left_serving='27b',
                    restore_ok=bool(restored.returncode == 0 and stock_healthy()))
        except Exception as restore_exc:
            persist(stage='rollback_failed', finished=True, left_serving='unknown',
                    restore_ok=False, restore_error=repr(restore_exc))
        raise
    # Success path: Orca stays on 8091 by design.
    assert unit_active('qwen27-orca.service') and not unit_active('vllm-llm.service')
    final = content(retrying(lambda: say('Reply exactly: ORCA_SERVING',
                                         kwargs={'enable_thinking': False}, max_tokens=24), 'final'))
    assert 'ORCA_SERVING' in final, final
    persist(stage='done', finished=True, orca_pass=True, left_serving='27b-orca',
            final_answer=final[:80], probes=probes)


if __name__ == '__main__':
    main()
