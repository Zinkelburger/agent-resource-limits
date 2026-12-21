#!/usr/bin/env python3
"""Would the detector have queued the right commands? replay.py [DAYS]

Reads the shell commands in your Claude Code transcripts, oldest first, and runs
them through the detector as it learns. Only durations are known for old
commands, so every program counts as using CPU. Prints program names only.
"""
import collections
import datetime
import json
import os
from pathlib import Path
import sys
import time

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts'))
import resource_limits as limits  # noqa: E402

BUDGET = 60  # seconds of reading; newest transcripts first


def seconds(stamp):
    return datetime.datetime.fromisoformat(stamp.replace('Z', '+00:00')).timestamp()


def commands(path):
    open_calls = {}
    with open(path, 'rb') as f:
        for line in f:
            if len(line) > 400_000 or not (b'"Bash"' in line or b'"tool_result"' in line):
                continue
            try:
                entry = json.loads(line)
                content = entry['message']['content']
                now = seconds(entry['timestamp'])
            except (ValueError, KeyError, TypeError):
                continue
            for part in content if isinstance(content, list) else []:
                if part.get('type') == 'tool_use' and part.get('name') == 'Bash':
                    if not part['input'].get('run_in_background'):
                        open_calls[part['id']] = now, part['input'].get('command') or ''
                elif part.get('type') == 'tool_result' and part.get('tool_use_id') in open_calls:
                    start, command = open_calls.pop(part['tool_use_id'])
                    yield part['tool_use_id'], start, now - start, command


def main():
    days = float(sys.argv[1]) if len(sys.argv) > 1 else 3
    root = Path(os.environ.get('CLAUDE_CONFIG_DIR') or Path.home() / '.claude') / 'projects'
    files = [p for p in root.rglob('*.jsonl') if p.stat().st_mtime > time.time() - days * 86400]
    files.sort(key=lambda p: -p.stat().st_mtime)
    began, found, read = time.time(), {}, 0
    for path in files:
        if time.time() - began > BUDGET:
            break
        read += 1
        for call, *rest in commands(path):
            found[call] = rest  # a resumed session repeats earlier calls
    history, count, missed, wasted = {}, collections.Counter(), collections.Counter(), collections.Counter()
    for start, took, command in sorted(found.values(), key=lambda c: c[0]):
        names = limits.programs(command)
        heavy = any(limits.is_heavy(n, history) for n in names)
        kind = 'queued' if heavy else 'passed' if names else 'cheap'
        count[kind, took >= limits.SLOW_SECONDS] += 1
        if kind == 'passed' and took >= limits.SLOW_SECONDS:
            missed.update(names)
        if heavy and took < limits.SLOW_SECONDS:
            wasted.update(names)
        for n in names:
            history[n] = (history.get(n, []) + [[took, 1]])[-limits.KEEP:]
    print(f'{len(found)} commands from {read} of {len(files)} transcripts')
    for kind in ('cheap', 'passed', 'queued'):
        print(f'  {kind:7} {count[kind, False]:6} short  {count[kind, True]:6} of {limits.SLOW_SECONDS}s or more')
    print('long but not queued:', missed.most_common(12))
    print('queued but short:   ', wasted.most_common(12))


main()
