#!/usr/bin/env python3
"""Fail-closed current-file integrity gate for the staged Orca checkpoint.

This validates bytes on each switch/start; the historical marker is not authority.
It makes no claim about runtime compatibility or model quality.
"""
import hashlib
import pathlib
import sys

MODEL = pathlib.Path('/mnt/fastdata/models/Ar4ikov-Qwen3.8-27B-Uncensored-AWQ-W4A16-ASYM-HyperQwen-fast')
REVISION = 'Ar4ikov/Qwen3.8-27B-Uncensored-AWQ-W4A16-ASYM-HyperQwen-fast@c51710d70a11e9afc2b8c1577a4da54ef6efbd21'
EXPECTED = {
    'model.safetensors': 'de7483554479c5f03542271fd14f52e90a13a0f97577153789686ed1c00b02e4',
    'model-mtp.safetensors': '99009d0945d527e6bc3ab5e74cfac6e3d9e1ca88a7cd1af11b49b4218a55640a',
    'model_extra_tensors.safetensors': 'f39c962364260defb27a749dbdb7e3cf40c7452f755b1b69f77c01ab93c95873',
    'tokenizer.json': '06b9509352d2af50381ab2247e083b80d32d5c0aba91c272ca9ff729b6a0e523',
    'chat_template.upstream.jinja': 'c3cf9e34abf4f9e36c2d72165aa9c132d3e2a725b6c2586aaa3a8af9d7a81041',
    'chat_template.jinja': '217e55f053cee3f20ddc2f09c7e00ce56f7727868ab3532ea8fd267730c61976',
}

def verify(root=MODEL):
    marker = root / '.verified-c51710d7'
    text = marker.read_text()
    if REVISION not in text.splitlines()[0]:
        raise ValueError('pinned revision mismatch')
    for name, digest in EXPECTED.items():
        if digest not in text:
            raise ValueError(f'marker mismatch: {name}')
        path = root / name
        if not path.is_file() or path.is_symlink():
            raise ValueError(f'missing or symlinked file: {name}')
        h = hashlib.sha256()
        with path.open('rb') as stream:
            for block in iter(lambda: stream.read(4 * 1024 * 1024), b''):
                h.update(block)
        if h.hexdigest() != digest:
            raise ValueError(f'SHA256 mismatch: {name}')
    return True

if __name__ == '__main__':
    try:
        verify()
    except (OSError, ValueError) as exc:
        print(f'ERROR: Orca integrity validation failed: {exc}', file=sys.stderr)
        sys.exit(1)
    print('Orca current files match pinned SHA256 values; runtime unverified')
