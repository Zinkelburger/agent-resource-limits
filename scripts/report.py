#!/usr/bin/env python3
"""report.py [DAYS]: what the log says about how well agent-resource-limits works.

Written for an agent that wants to improve it, so it leads with what went wrong.
"""
import collections
import json
import os
import statistics
import sys
import time

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import resource_limits as limits  # noqa: E402


def read(days):
    since, events, broken = time.time() - days * 86400, [], 0
    for path in (limits.LOG + '.1', limits.LOG):
        if not os.path.exists(path):
            continue
        with open(path) as f:
            for text in f:
                try:
                    event = json.loads(text)
                    if time.mktime(time.strptime(event['time'][:19], '%Y-%m-%dT%H:%M:%S')) >= since:
                        events.append(event)
                except (ValueError, KeyError, TypeError):
                    broken += 1
    return events, broken


def tops(commands, value, limit=12):
    """Commands grouped by what they ran, largest total first."""
    groups = collections.defaultdict(list)
    for c in commands:
        groups[' + '.join(c['programs']) or '(only cheap programs)'].append(c)
    for name, group in sorted(groups.items(), key=lambda g: -sum(map(value, g[1])))[:limit]:
        middle = statistics.median(c['seconds'] for c in group)
        print(f'  {len(group):4} x {name[:60]:60} total {sum(map(value, group)):6.0f}s, usually runs {middle:.0f}s'
              f'  e.g. {group[-1]["id"]}')


def main():
    days = float(sys.argv[1]) if len(sys.argv) > 1 else 7
    events, broken = read(days)
    kinds = collections.defaultdict(list)
    for e in events:
        kinds[e['event']].append(e)
    commands = kinds['command']
    front = [c for c in commands if not c['background']]
    print(f'Last {days:g} days: {len(commands)} commands, {len({c["session"] for c in commands})} sessions, '
          f'{len(kinds["error"])} plugin errors, {broken} unreadable lines\nLog: {limits.LOG}\n')

    desktop = sorted(c['end']['desktop'] for c in commands if c['end'].get('desktop') is not None)
    if desktop:
        print('DESKTOP: percent of the last minute an app waited for CPU, sampled after each command')
        print(f'  median {statistics.median(desktop):.0f}, worst tenth {desktop[int(len(desktop) * .9)]:.0f}, '
              f'max {desktop[-1]:.0f}. Lower is better.\n')

    waits = [c for c in front if c.get('waited')]
    ran = {c['id'] for c in commands}
    lost = [t for t in kinds['turn'] if t['id'] not in ran]
    print(f'QUEUE: {len(kinds["turn"])} turns, {len(waits)} waited, {sum(c["waited"] for c in waits) / 60:.0f} minutes '
          f'in total, longest {max((c["waited"] for c in waits), default=0):.0f}s; {len(lost)} never finished '
          '(cancelled, or still going)')
    wasted = [c for c in waits if c['seconds'] < 5]
    print(f'\nWASTED WAITS: waited, then ran for under 5s ({len(wasted)})')
    tops(wasted, lambda c: c['waited'])
    missed = [c for c in front if not c.get('heavy') and c['seconds'] >= 20 and (c['cores'] or 0) >= 2]
    print(f'\nMISSED: ran 20s or more on 2 or more cores without queueing ({len(missed)})')
    tops(missed, lambda c: c['seconds'])

    warned = [c for c in commands if c['warned']]
    print(f'\nFAILED WHILE OVERLOADED: Claude was told ({len(warned)})')
    tops(warned, lambda c: c['seconds'])
    moved, removed = kinds['moved'], collections.Counter(e['kind'] for e in kinds['removed'])
    print(f'\nHOUSEKEEPING: Claude was told about its own mess {len(kinds["told"])} times; '
          f'{sum(e["bytes"] for e in moved) / 2**30:.1f} GB moved from memory to disk; removed '
          + (', '.join(f'{n} x {kind}' for kind, n in removed.items()) or 'nothing'))
    print(f'\nERRORS IN THE PLUGIN ({len(kinds["error"])})')
    for text, n in collections.Counter(f'{e["action"]}: {e["error"]}' for e in kinds['error']).most_common(8):
        print(f'  {n:4} x {text[:200]}')
    if os.path.isdir(limits.DATA):
        with open(limits.REVIEWED, 'w'):  # the next automatic review counts from here
            pass


if __name__ == '__main__':
    main()
