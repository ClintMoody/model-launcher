#!/usr/bin/env python3
"""Reads {services, hosts, ts} on stdin, prints url_for() results as JSON.
Bridge for tests/test_parity.js. Not a test itself."""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import discovery  # noqa: E402

d = json.load(sys.stdin)
out = [[discovery.url_for(s, h, d["ts"]) for h in d["hosts"]] for s in d["services"]]
print(json.dumps(out))