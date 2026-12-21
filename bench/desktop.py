#!/usr/bin/env python3
"""How smooth is a desktop app right now? Takes 7 seconds per run: desktop.py [RUNS]

Runs a pretend app beside your real ones. It draws a frame every 16 ms, then
keeps 4 cores busy. Run it a few times before and after a change, with the
same agents running, and look at the thread count: runs under different load
do not compare.
"""
import os
import subprocess
import sys
import time


def app():
    late, end = [], time.time() + 4
    while time.time() < end:
        start = time.perf_counter()
        time.sleep(0.012)
        cpu = time.thread_time()
        while time.thread_time() - cpu < 0.004:
            pass
        late.append((time.perf_counter() - start - 0.016) * 1000)
    late.sort()
    before, start = os.times(), time.time()
    children = []
    for _ in range(4):
        child = os.fork()
        if child == 0:
            while time.time() < start + 2.5:
                pass
            os._exit(0)
        children.append(child)
    for child in children:
        os.waitpid(child, 0)
    used = os.times().children_user - before.children_user
    with open('/proc/loadavg') as f:
        threads = f.read().split()[3].split('/')[0]
    print(f'late frames {100 * sum(x > 8 for x in late) / len(late):3.0f}%   95% within {late[int(len(late) * .95)]:5.1f} ms   '
          f'busy app got {100 * used / (4 * (time.time() - start)):3.0f}% of 4 cores   {threads} threads on {os.cpu_count()} cores')


if sys.argv[1:] == ['app']:
    app()
else:
    for _ in range(int(sys.argv[1]) if len(sys.argv) > 1 else 3):
        subprocess.run(['systemd-run', '--user', '--scope', '--quiet', '--collect', '--slice=app.slice',
                        '-p', 'CPUWeight=100', '--', sys.executable, '-I', os.path.abspath(__file__), 'app'], check=True)
