"""python3 tests/test_resource_limits.py   (the live tests need a systemd user session)"""
import contextlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

SCRIPT = Path(__file__).resolve().parent.parent / 'scripts' / 'resource_limits.py'
SLICE = f'agentlimitstest{os.getpid()}.slice'
os.environ['AGENT_LIMITS_SLICE'] = SLICE
os.environ['CLAUDE_PLUGIN_DATA'] = tempfile.mkdtemp()  # never the real log
os.environ['AGENT_LIMITS_NO_CLEANUP'] = '1'  # the hooks run for real here, and would tidy the real machine
sys.dont_write_bytecode = True
sys.path.insert(0, str(SCRIPT.parent))
import resource_limits as b  # noqa: E402


def tearDownModule():
    subprocess.run(['systemctl', '--user', 'stop', SLICE], capture_output=True)
    shutil.rmtree(b.RUN, ignore_errors=True)
    shutil.rmtree(os.environ['CLAUDE_PLUGIN_DATA'], ignore_errors=True)
    config = Path(b.RUNTIME, 'systemd/user', SLICE + '.d')
    if config.exists():
        shutil.rmtree(config)
        subprocess.run(['systemctl', '--user', 'daemon-reload'], capture_output=True)


class Programs(unittest.TestCase):
    def check(self, command, *names):
        self.assertEqual(b.programs(command), sorted(names), command)

    def test_cheap_commands_are_ignored(self):
        self.check('git status && ls -la | grep foo; sleep 580; tail -5 x.log')
        self.check('ssh host "cd /x && cargo build"')
        self.check("grep -E 'npm test|cargo build' notes.md")
        self.check('# npm test\nls')

    def test_finds_what_runs(self):
        self.check('cd /x && npm run check 2>&1 | tail -5', 'npm run check')
        self.check('timeout 300 nice -n 19 cargo test --workspace', 'cargo test')
        self.check('FOO=1 BAR="a b" python3 -I tools/sweep.py --jobs 6', 'python3 sweep.py')
        self.check('P=/a/b/tool.sh; $P go', 'tool.sh')
        self.check('for f in a b; do node $f.mjs; done', 'node $f.mjs')
        self.check('.venv/bin/python -m pytest -q', 'python pytest')
        self.check('x=$(make -j8)', 'make -j8'.split()[0])

    def test_heredoc_text_is_not_a_command(self):
        self.check("cat > a.sh <<'EOF'\nnpm test\nmake\nEOF\nls")
        self.check("python3 - <<'E'\nimport json\nmake = 1\nE", 'python3')
        self.check("cat > a <<'A'\nnpm test\nA\ncat > b <<'B'\nmake\nB\nls")
        self.check("cat > a.sh <<'EOF' | tee b\nnpm test\nmake")  # cut off before the end

    def test_odd_input_does_not_raise(self):
        for command in ('', '"', "it's", '$(', '<<E', '((((', '\\', 'a' * 50000, '\0'):
            b.programs(command)


class Heavy(unittest.TestCase):
    def test_known_names_until_there_is_history(self):
        self.assertTrue(b.is_heavy('cargo test', {}))
        self.assertTrue(b.is_heavy('python pytest', {}))
        self.assertFalse(b.is_heavy('python3 sweep.py', {}))
        self.assertFalse(b.is_heavy('makefoo', {}))

    def test_history_wins(self):
        self.assertFalse(b.is_heavy('cargo test', {'cargo test': [[1, 3], [2, 3]]}))
        self.assertTrue(b.is_heavy('python3 sweep.py', {'python3 sweep.py': [[40, 6], [50, 6]]}))

    def test_waiting_on_the_network_is_not_heavy(self):
        self.assertFalse(b.is_heavy('python3 poll.py', {'python3 poll.py': [[90, .01], [90, .02]]}))

    def test_a_starved_run_does_not_make_it_light(self):
        self.assertTrue(b.is_heavy('t.sh', {'t.sh': [[40, 3], [400, .2], [400, .2]]}))


class Waiting(unittest.TestCase):
    def test_no_longer_than_the_command_usually_runs(self):
        history = {'t.sh': [[20, 3], [30, 3], [90, 3]], 'big.sh': [[900, 9], [900, 9]], 'python3': [[1, 9], [1, 9]]}
        self.assertEqual(b.worth_waiting(['t.sh'], history), 30)
        self.assertEqual(b.worth_waiting(['python3', 't.sh'], history), 30)
        self.assertEqual(b.worth_waiting(['big.sh', 't.sh'], history), b.LONGEST_WAIT)
        self.assertEqual(b.worth_waiting(['cargo test'], {}), b.FIRST_WAIT)
        self.assertEqual(b.worth_waiting(['cargo test'], {'cargo test': [[2, 3]]}), b.SHORTEST_WAIT)
        self.assertEqual(b.worth_waiting([], {}), b.SHORTEST_WAIT)

    def test_background_work_does_not_hold_up_the_queue(self):
        loop = [sys.executable, '-c', 'while True: pass']
        jobs = [subprocess.Popen(['nice', '-n', '19', *loop]), subprocess.Popen(loop)]
        try:
            time.sleep(0.3)
            steady = b.steady_cpu()
            self.assertIn(str(jobs[0].pid), steady)
            self.assertNotIn(str(jobs[1].pid), steady)
            for threads, cpu, expected in ((b.CORES + 5, 6.9, None), (b.CORES + 5, 5.2, 'wanted'), (b.CORES, 0, 'wanted')):
                looks = iter([{'7': 100.0}, {'7': 100.0 + cpu, '8': 50.0}])
                clock = iter([0.0, 1.0])
                with mock.patch.object(b, 'steady_cpu', lambda: next(looks)), mock.patch.object(b.time, 'sleep'), \
                        mock.patch.object(b.time, 'monotonic', lambda: next(clock)), \
                        mock.patch.object(b, 'running_threads', lambda: threads), \
                        mock.patch.object(b, 'memory', lambda: {'MemAvailable': 9, 'MemTotal': 10}):
                    why = b.shortage()
                self.assertTrue(why is None if expected is None else expected in why, (threads, cpu, why))
        finally:
            for job in jobs:
                job.kill()
                job.wait()


class Names(unittest.TestCase):
    def test_the_default_slice_is_not_nested(self):
        env = {k: v for k, v in os.environ.items() if k != 'AGENT_LIMITS_SLICE'}
        name = subprocess.run([sys.executable, '-c', 'import resource_limits as b; print(b.SLICE)'], env=env,
                              cwd=SCRIPT.parent, capture_output=True, text=True).stdout.strip()
        self.assertRegex(name, r'^[a-z]+\.slice$')


class Hooks(unittest.TestCase):
    def test_removed_files_never_block_a_command(self):
        # Open sessions keep their hooks after an uninstall. Python exits with 2 for a
        # missing file, and Claude Code takes a 2 as "block this command".
        hooks = json.loads((SCRIPT.parent.parent / 'hooks' / 'hooks.json').read_text())['hooks']
        commands = [h['command'] for groups in hooks.values() for g in groups for h in g['hooks']]
        self.assertEqual(len(commands), 5)
        for command in commands:
            r = subprocess.run(['sh', '-c', command], input='{}', capture_output=True, text=True,
                               env={**os.environ, 'CLAUDE_PLUGIN_ROOT': '/nonexistent'})
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, '', ''), command)


class Log(unittest.TestCase):
    def run_hook(self, action, payload, data, **env):
        r = subprocess.run([*OWN_SCOPE, sys.executable, '-c', PARENT, *hook(action, {})[0]], input=json.dumps(payload),
                           capture_output=True, text=True, env={**os.environ, 'CLAUDE_PLUGIN_DATA': data, **env})
        self.assertEqual((r.returncode, r.stderr), (0, ''))

    @unittest.skipUnless(shutil.which('systemd-run') and os.environ.get('XDG_RUNTIME_DIR'), 'no systemd user session')
    def test_a_command_is_logged_without_its_text_and_reported(self):
        call = {'tool_use_id': 't9', 'session_id': 's1', 'cwd': '/home/x/shop',
                'tool_input': {'command': 'TOKEN=hunter2 npm test -- --password swordfish'}}
        with tempfile.TemporaryDirectory() as data:
            self.run_hook('before', {**call, 'hook_event_name': 'PreToolUse'}, data, AGENT_LIMITS_MAX_WAIT='1')
            self.run_hook('after', {**call, 'hook_event_name': 'PostToolUse', 'duration_ms': 30000}, data)
            self.run_hook('after', {'hook_event_name': 'PostToolUse'}, data)
            text = Path(data, 'events.jsonl').read_text()
            report = subprocess.run([sys.executable, str(SCRIPT.parent / 'report.py')], capture_output=True, text=True,
                                    env={**os.environ, 'CLAUDE_PLUGIN_DATA': data})
        self.assertNotRegex(text, 'hunter2|swordfish')
        events = [json.loads(line) for line in text.splitlines()]
        self.assertEqual([e['event'] for e in events if e['event'] != 'joined'], ['turn', 'command', 'error'])
        command = next(e for e in events if e['event'] == 'command')
        self.assertEqual((command['programs'], command['project'], command['heavy'], command['seconds']),
                         (['npm test'], 'shop', True, 30.0))
        self.assertIn('threads', command['start'])
        self.assertEqual(report.returncode, 0, report.stderr)
        self.assertIn('1 commands, 1 sessions, 1 plugin errors', report.stdout)

    def test_the_log_does_not_grow_for_ever(self):
        old = b.DATA, b.LOG, b.LOG_LIMIT
        with tempfile.TemporaryDirectory() as data:
            b.DATA, b.LOG, b.LOG_LIMIT = data, os.path.join(data, 'events.jsonl'), 2000
            try:
                for i in range(200):
                    b.log('command', n=i)
                self.assertLess(sum(p.stat().st_size for p in Path(data).iterdir()), 4500)
                self.assertIn('"n": 199', Path(b.LOG).read_text())
            finally:
                b.DATA, b.LOG, b.LOG_LIMIT = old


class Queue(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory(dir=b.RUN.rsplit('/', 1)[0])
        self.old = b.RUN, b.shortage, b.SETTLE_SECONDS
        b.RUN, b.SETTLE_SECONDS = self.dir.name, 0.5

    def tearDown(self):
        b.RUN, b.shortage, b.SETTLE_SECONDS = self.old
        self.dir.cleanup()

    def test_starts_at_once_when_there_is_room(self):
        b.shortage = lambda: None
        self.assertLess(b.wait_for_room(5)[0], 0.3)

    def test_gives_up_waiting(self):
        b.shortage = lambda: 'busy'
        seconds, reason = b.wait_for_room(1.5)
        self.assertTrue(1.5 <= seconds < 3.5, seconds)
        self.assertEqual(reason, 'busy')

    def test_starts_are_spaced_out(self):
        b.shortage = lambda: None
        b.wait_for_room(5)
        self.assertGreater(b.wait_for_room(5)[0], 0.3)

    def test_a_broken_gate_file_does_not_block(self):
        Path(b.RUN, 'gate').write_text(str(time.time() + 9999))
        b.shortage = lambda: None
        self.assertLess(b.wait_for_room(5)[0], 0.5)


def hook(action, payload, **env):
    return [sys.executable, '-I', str(SCRIPT), action], json.dumps(payload), {**os.environ, **env}


# A stand-in for Claude Code: starts a child, runs the hook, then a command.
SESSION = '''
import json, subprocess, sys
where = lambda: open('/proc/self/cgroup').read().strip()
early = subprocess.Popen(['sleep', '20'])
out = subprocess.run([sys.executable, '-I', sys.argv[1], sys.argv[2]], input=sys.argv[3], capture_output=True, text=True)
later = subprocess.run(sys.argv[4], shell=True, capture_output=True, text=True)
print(json.dumps({'hook': out.stdout, 'err': out.stderr, 'me': where(), 'code': later.returncode, 'out': later.stdout,
                  'early': open(f'/proc/{early.pid}/cgroup').read().strip()}))
early.kill()
'''


USER_CPU = False
# Every process the live tests move starts in a scope of its own. Without that, the
# tests share a cgroup with the terminal they run in, and could move and then stop
# things that are not theirs.
OWN_SCOPE = ['systemd-run', '--user', '--scope', '--quiet', '--collect', '--']
# Stands between a test and the hook, so that the hook does not move the test itself.
with contextlib.suppress(OSError):
    USER_CPU = 'cpu' in Path(f'/sys/fs/cgroup/user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service'
                             '/cgroup.controllers').read_text().split()
PARENT = 'import subprocess, sys; sys.exit(subprocess.run(sys.argv[1:]).returncode)'


@unittest.skipUnless(subprocess.run(['systemctl', '--user', 'show-environment'], capture_output=True).returncode == 0,
                     'no systemd user session')
class Live(unittest.TestCase):
    def session(self, action, payload, then='true'):
        with tempfile.TemporaryDirectory() as data:
            r = subprocess.run([*OWN_SCOPE, sys.executable, '-c', SESSION, str(SCRIPT), action, json.dumps(payload), then],
                               capture_output=True, text=True, env={**os.environ, 'CLAUDE_PLUGIN_DATA': data}, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    @unittest.skipUnless(USER_CPU, 'systemd here does not let a user set CPU priority')
    def test_session_and_children_join(self):
        r = self.session('session', {'hook_event_name': 'SessionStart'}, 'cat /proc/self/cgroup')
        self.assertIn(SLICE, r['me'], r)
        self.assertIn(SLICE, r['early'])
        self.assertIn(SLICE, r['out'])
        self.assertEqual(r['hook'], '')

    @unittest.skipUnless(USER_CPU, 'systemd here does not let a user set CPU priority')
    def test_a_busy_session_and_its_orphans_join(self):
        # Short-lived children all the while, and a job whose parent has exited.
        script = ('(sleep 50 & echo $! > "$1/orphan"); (while :; do /bin/true; done) & echo $! > "$1/busy"; '
                  '"$2" -I "$3" session < "$1/in"; sleep 50')
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, 'in').write_text('{}')
            keep = [*OWN_SCOPE, sys.executable, '-c', PARENT]
            session = subprocess.Popen([*keep, 'sh', '-c', script, 'sh', folder, sys.executable, str(SCRIPT)],
                                       env={**os.environ, 'CLAUDECODE': '1'}, start_new_session=True)
            try:
                pids = []
                for _ in range(200):
                    time.sleep(0.2)
                    pids = [int(Path(folder, n).read_text()) for n in ('orphan', 'busy') if Path(folder, n).exists()]
                    if len(pids) == 2 and all(SLICE in b.cgroup_of(p) for p in [session.pid, *pids]):
                        break
                for p in [session.pid, *pids]:
                    self.assertIn(SLICE, b.cgroup_of(p))
            finally:
                os.killpg(session.pid, 9)
                session.wait()

    @unittest.skipUnless(USER_CPU, 'systemd here does not let a user set CPU priority')
    def test_limits_hold_after_a_reload(self):
        self.session('session', {'hook_event_name': 'SessionStart'})
        subprocess.run(['systemctl', '--user', 'daemon-reload'], check=True)
        root = Path('/sys/fs/cgroup' + b.systemctl('show', '-P', 'ControlGroup', SLICE).strip())
        self.assertEqual((root / 'cpu.weight').read_text().strip(), '1')
        cap = int((root / 'memory.max').read_text())
        self.assertAlmostEqual(cap / b.memory()['MemTotal'], b.MEMORY_SHARE, places=2)

    @unittest.skipUnless(USER_CPU, 'systemd here does not let a user set CPU priority')
    def test_open_sessions_join_at_their_next_command(self):
        r = self.session('before', {'hook_event_name': 'PreToolUse', 'tool_use_id': 't1', 'tool_input': {'command': 'ls'}})
        self.assertIn(SLICE, r['me'])

    def test_bad_input_is_silent_and_succeeds(self):
        for text in ('', 'nonsense', '{}', '{"tool_input": 3}'):
            for action in ('session', 'before', 'after'):
                r = subprocess.run([*OWN_SCOPE, sys.executable, '-c', PARENT, *hook(action, {})[0]], input=text,
                                   capture_output=True, text=True)
                self.assertEqual((r.returncode, r.stdout, r.stderr), (0, '', ''), (action, text))

    @unittest.skipUnless(USER_CPU, 'systemd here does not let a user set CPU priority')
    def test_other_open_sessions_join_too_unless_opted_out(self):
        with tempfile.TemporaryDirectory() as folder:
            fake = Path(folder, 'bsfake')
            shutil.copy(shutil.which('sleep'), fake)
            clean = {k: v for k, v in os.environ.items() if k != 'AGENT_LIMITS_OFF'}
            open_one = subprocess.Popen([*OWN_SCOPE, fake, '40'], env=clean)
            opted_out = subprocess.Popen([*OWN_SCOPE, fake, '40'], env={**clean, 'AGENT_LIMITS_OFF': '1'})
            os.environ['AGENT_LIMITS_PROCESS'] = 'bsfake'
            try:
                self.session('session', {'hook_event_name': 'SessionStart'})
                self.assertIn(SLICE, b.cgroup_of(open_one.pid))
                self.assertNotIn(SLICE, b.cgroup_of(opted_out.pid))
            finally:
                del os.environ['AGENT_LIMITS_PROCESS']
                for p in (open_one, opted_out):
                    p.kill()
                    p.wait()

    def test_leaves_everything_else_alone(self):
        # In the same cgroup as the session: one process that is not Claude's.
        script = 'sleep 25 & echo $! > "$1/other"; shift; "$@"; sleep 25'
        with tempfile.TemporaryDirectory() as folder:
            clean = {k: v for k, v in os.environ.items() if k != 'CLAUDECODE'}
            shell = subprocess.Popen([*OWN_SCOPE, 'sh', '-c', script, 'sh', folder, sys.executable, '-c', PARENT,
                                      *hook('session', {})[0]], stdin=subprocess.PIPE, text=True, env=clean)
            try:
                shell.stdin.write('{}')
                shell.stdin.close()
                before = b.cgroup_of(os.getpid())
                time.sleep(4)
                other = int(Path(folder, 'other').read_text())
                self.assertNotIn(SLICE, b.cgroup_of(other))
                self.assertNotIn(SLICE, b.cgroup_of(shell.pid))
                self.assertEqual(before, b.cgroup_of(os.getpid()))
                os.kill(other, 9)
            finally:
                shell.kill()
                shell.wait()

    @unittest.skipIf(USER_CPU, 'CPU priority works here')
    def test_says_why_when_it_cannot_work(self):
        r = self.session('session', {'hook_event_name': 'SessionStart'})
        self.assertNotIn(SLICE, r['me'])
        self.assertEqual((r['hook'], r['err']), ('', ''))
        text = subprocess.run([sys.executable, str(SCRIPT), 'status'], capture_output=True, text=True).stdout
        self.assertIn('does not let a user set CPU priority', text)

    def test_off_switch(self):
        os.environ['AGENT_LIMITS_OFF'] = '1'
        try:
            self.assertNotIn(SLICE, self.session('session', {})['me'])
        finally:
            del os.environ['AGENT_LIMITS_OFF']

    def test_failure_note_only_when_overloaded(self):
        payload = {'hook_event_name': 'PostToolUseFailure', 'tool_use_id': 't2', 'duration_ms': 9000,
                   'tool_input': {'command': 'npm test'}, 'error': 'Exit code 1'}
        for running, expected in ((0, ''), (b.CORES * 9, 'overloaded')):
            b.save_json(b.note_path(payload), {'cpu': None, 'start': {'threads': running}})
            if running == 0 and b.running_threads() >= b.CORES:
                continue  # this machine really is overloaded at the moment
            args, text, env = hook('after', payload)
            out = subprocess.run([*OWN_SCOPE, sys.executable, '-c', PARENT, *args], input=text, capture_output=True, text=True, env=env).stdout
            self.assertIn(expected, out)
            self.assertEqual(bool(expected), bool(out))


if __name__ == '__main__':
    unittest.main()
