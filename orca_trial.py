#!/usr/bin/env python3
"""One-shot supervised Orca trial. Always restore stock 27B in finally.

Do not use as a scheduled service. Run with systemd-run --user --collect.
The independent watchdog starts at the same time and restores stock on timeout.
"""
import concurrent.futures
import datetime
import json
import os
import pathlib
import re
import subprocess
import sys
import time
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent
SWITCH = str(pathlib.Path.home() / '.local/bin/llm-switch')
ENDPOINT = 'http://127.0.0.1:8091'
RUNTIME = pathlib.Path(os.environ.get('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}'))
RESULT = RUNTIME / 'orca-trial-result.json'
MODELS = ENDPOINT + '/v1/models'
CHAT = ENDPOINT + '/v1/chat/completions'


def persist(**fields):
    old = {}
    try:
        old = json.loads(RESULT.read_text())
    except (OSError, ValueError):
        pass
    old.update(fields)
    tmp = RESULT.with_name(RESULT.name + f'.{os.getpid()}.tmp')
    tmp.write_text(json.dumps(old, indent=2, default=str))
    os.replace(tmp, RESULT)
    print('RESULT:', json.dumps(fields, default=str), flush=True)


def unit(name):
    return subprocess.run(['systemctl', '--user', 'is-active', name], capture_output=True, text=True).stdout.strip()


def models():
    with urllib.request.urlopen(MODELS, timeout=8) as r:
        return json.load(r)


def chat(text, *, kwargs=None, tools=None, max_tokens=80):
    payload = dict(model='local-model', messages=[dict(role='user', content=text)], max_tokens=max_tokens, temperature=0)
    if kwargs is not None:
        payload['chat_template_kwargs'] = kwargs
    if tools:
        payload['tools'] = tools
        payload['tool_choice'] = 'required'
    data = json.dumps(payload).encode()
    req = urllib.request.Request(CHAT, data=data, headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=120) as r:
        response = json.load(r)
    assert response['model'] == 'local-model', f'wrong model alias: {response.get("model")}'
    assert response.get('choices'), f'no choices: {response}'
    return response


def text(response):
    message = response['choices'][0]['message']
    answer = message.get('content')
    assert isinstance(answer, str) and answer.strip(), f'empty completion: {response}'
    return answer.strip()


def verify_stock():
    assert unit('vllm-llm.service') == 'active', 'stock unit not active'
    assert unit('qwen27-orca.service') != 'active', 'Orca still active'
    ids = [x['id'] for x in models()['data']]
    assert 'local-model' in ids and 'qwen3.8-27b' in ids, f'stock IDs missing: {ids}'
    for attempt in range(2):
        try:
            result = text(chat('Reply exactly: STOCK_OK', kwargs={'enable_thinking': False}, max_tokens=24))
            break
        except Exception:
            if attempt:
                raise
    assert 'STOCK_OK' in result, f'stock completion unexpectedly returned: {result[:200]}'
    return {'ids': ids, 'answer': result[:120]}


def switch(target):
    print('SWITCH:', target, flush=True)
    proc = subprocess.run([SWITCH, target], text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=1400)
    print('SWITCH_RESULT', target, proc.returncode, proc.stdout[-5000:], flush=True)
    return proc


def main():
    persist(stage='preflight', started=datetime.datetime.now().isoformat(), finished=False, restore_ok=False)
    try:
        print('BASELINE', verify_stock(), flush=True)
        check = subprocess.run([sys.executable, str(ROOT / 'verify_orca.py')], text=True,
                               capture_output=True, timeout=260)
        print('INTEGRITY', check.returncode, check.stdout, check.stderr, flush=True)
        assert check.returncode == 0, 'pinned file validation failed'
        persist(stage='switching_to_orca')
        action = switch('27b-orca')
        assert action.returncode == 0, f'Orca switch failed: {action.stdout[-900:]}'
        assert unit('qwen27-orca.service') == 'active', 'Orca unit not active'
        assert unit('vllm-llm.service') != 'active', 'stock unit still active'
        ids = [x['id'] for x in models()['data']]
        assert 'local-model' in ids and 'qwen3.8-27b-orca' in ids, f'Orca IDs absent: {ids}'
        persist(stage='testing_orca', orca_ids=ids)
        probes = {}
        for effort, args in [('off', {'enable_thinking': False}), ('low', {'enable_thinking': True, 'reasoning_effort': 'low'})]:
            for attempt in range(2):
                try:
                    response = chat('Reply exactly: ORCA_OK', kwargs=args, max_tokens=48)
                    probes[effort] = text(response)[:240]
                    break
                except Exception as exc:
                    if attempt:
                        raise RuntimeError(f'{effort} completion failed twice: {exc}') from exc
        tool = [{'type': 'function', 'function': {'name': 'record_probe', 'description': 'Record a brief test string',
                                                   'parameters': {'type': 'object', 'properties': {'value': {'type': 'string'}},
                                                                  'required': ['value']}}}]
        response = chat('Call record_probe with value ORCA_TOOLS_OK. Do not answer in prose.', tools=tool, max_tokens=100)
        choices = response['choices'][0]
        calls = choices['message'].get('tool_calls') or []
        assert calls and calls[0]['function']['name'] == 'record_probe', f'tool call missing: {choices}'
        probes['tool'] = {'finish_reason': choices.get('finish_reason'), 'name': calls[0]['function']['name'],
                          'arguments': calls[0]['function'].get('arguments')}
        tasks = ['Reply with exactly CONCURRENCY_OK ' + str(n) for n in range(4)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            answers = list(pool.map(lambda q: text(chat(q, kwargs={'enable_thinking': False}, max_tokens=38)), tasks))
        assert len(answers) == len(tasks) and all('CONCURRENCY_OK' in a for a in answers), f'concurrency: {answers}'
        probes['concurrency'] = answers
        persist(stage='orca_probes_passed', orca_probes=probes, orca_pass=True)
    except Exception as exc:
        persist(stage='orca_failed', error=f'{type(exc).__name__}: {exc}')
    finally:
        persist(stage='restoring_stock')
        try:
            restored = switch('27b')
            assert restored.returncode == 0, 'stock switch failed: ' + restored.stdout[-900:]
            stock = verify_stock()
            persist(stage='done', finished=True, restore_ok=True, stock=stock)
        except Exception as exc:
            persist(stage='restore_failed', finished=True, restore_ok=False,
                    restore_error=f'{type(exc).__name__}: {exc}')
            raise


if __name__ == '__main__':
    main()
