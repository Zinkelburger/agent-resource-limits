"""python3 tests/test_housekeeping.py   (everything happens in temporary folders)"""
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

SCRIPT = Path(__file__).resolve().parent.parent / 'scripts' / 'housekeeping.py'
os.environ['AGENT_LIMITS_SLICE'] = f'agentlimitshouse{os.getpid()}.slice'
os.environ['CLAUDE_PLUGIN_DATA'] = tempfile.mkdtemp()  # never the real log
sys.dont_write_bytecode = True
sys.path.insert(0, str(SCRIPT.parent))
import housekeeping as h  # noqa: E402

OLD = time.time() - 30 * 86400
CLOSED, OPEN = '11111111-aaaa', '22222222-bbbb'


def tearDownModule():
    shutil.rmtree(h.limits.RUN, ignore_errors=True)
    shutil.rmtree(os.environ['CLAUDE_PLUGIN_DATA'], ignore_errors=True)


def make_old(folder):
    """Only the modification time can be set back, so tests also ignore the change time."""
    for path in [folder, *Path(folder).rglob('*')]:
        os.utime(path, (OLD, OLD), follow_symlinks=False)


class Scratch(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.dir = Path(temporary.name)
        self.root = self.dir / 'tmp' / f'claude-{os.getuid()}'
        for session in (CLOSED, OPEN):
            scratch = self.root / 's' / h.folder_name(session) / 'scratchpad'
            scratch.mkdir(parents=True)
            (scratch / 'big').write_bytes(b'x' * 50000)
            (self.dir / 'config/projects/p').mkdir(parents=True, exist_ok=True)
            (self.dir / f'config/projects/p/{session}.jsonl').touch()
        self.closed = self.root / 's' / h.folder_name(CLOSED)
        self.ram = True
        real = h.measure
        for name, value in {
                'CONFIG': str(self.dir / 'config'), 'DISK': str(self.dir / 'disk'), 'temp_roots': lambda: [str(self.root)],
                'open_sessions': lambda: {OPEN}, 'in_ram': lambda p: self.ram and str(p).startswith(str(self.root)),
                'measure': lambda p, d=None: (real(p, d)[0], max(q.lstat().st_mtime for q in [Path(p), *Path(p).rglob('*')])),
        }.items():
            patch = mock.patch.object(h, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def shelved(self):
        return list((self.dir / f'disk/claude-{os.getuid()}/closed').iterdir())

    def test_folder_name(self):
        self.assertEqual(h.folder_name('00000000-0000-4000-8000-000000000001'), '646178507792')

    def test_old_files_of_a_closed_session_move_to_disk(self):
        os.mkfifo(self.closed / 'pipe')
        make_old(self.root)
        moved, deleted = h.tidy_scratch('')
        self.assertGreaterEqual(moved, 50000)
        self.assertEqual(deleted, 0)
        self.assertFalse(self.closed.exists())
        self.assertEqual((self.shelved()[0] / 'scratchpad/big').stat().st_size, 50000)
        self.assertTrue((self.root / 's' / h.folder_name(OPEN)).exists(), 'an open session lost its files')

    def test_what_stays(self):
        self.assertEqual(h.tidy_scratch(''), (0, 0))  # just used
        make_old(self.root)
        self.assertEqual(h.tidy_scratch(f'/usr/bin/x --dir={self.closed}/scratchpad'), (0, 0))
        with mock.patch.object(h, 'open_sessions', lambda: None):
            self.assertEqual(h.tidy_scratch(''), (0, 0))
        self.assertTrue(self.closed.exists())

    def test_a_failed_copy_loses_nothing(self):
        make_old(self.root)
        with mock.patch.object(h.subprocess, 'run', side_effect=subprocess.CalledProcessError(1, 'cp')):
            self.assertEqual(h.tidy_scratch(''), (0, 0))
        self.assertTrue((self.closed / 'scratchpad/big').exists())
        self.assertEqual(self.shelved(), [])

    def test_files_on_disk_go_after_two_weeks(self):
        self.ram = False
        shelf = self.dir / f'disk/claude-{os.getuid()}/closed'
        for name in ('20200101-000000-x', time.strftime('%Y%m%d-%H%M%S-y'), 'mine'):
            (shelf / name).mkdir(parents=True)
        make_old(self.root)
        self.assertGreaterEqual(h.tidy_scratch('')[1], 50000)
        self.assertFalse(self.closed.exists())
        self.assertEqual(len(self.shelved()), 2)

    def test_a_folder_that_someone_else_could_control_is_not_used(self):
        (self.dir / 'disk').mkdir()
        (self.dir / f'disk/claude-{os.getuid()}').symlink_to(self.dir)
        self.assertIsNone(h.shelf())

    def test_paths_in_use(self):
        with subprocess.Popen(['sleep', '30'], cwd=self.closed) as p:
            in_use = h.paths_in_use()
            p.kill()
        self.assertTrue(h.used(str(self.closed), in_use))
        self.assertFalse(h.used(str(self.closed)[:-1], in_use), 'matched a longer name')


class Sessions(unittest.TestCase):
    def open_sessions(self, table, **env):
        with tempfile.TemporaryDirectory() as config, mock.patch.object(h, 'CONFIG', config), \
                mock.patch.object(h.limits, 'processes', lambda: table), mock.patch.dict(os.environ, env):
            for name in ('CLAUDE_PID', 'CLAUDE_CODE_SESSION_ID'):
                if name not in env:
                    os.environ.pop(name, None)
            Path(config, 'sessions').mkdir()
            Path(config, 'sessions/1.json').write_text(json.dumps({'pid': os.getppid(), 'sessionId': 'a'}))
            Path(config, 'sessions/2.json').write_text(json.dumps({'pid': 2**30, 'sessionId': 'gone'}))
            return h.open_sessions()

    def test_a_claude_that_cannot_be_placed_stops_the_cleanup(self):
        me = os.getpid()
        self.assertEqual(self.open_sessions({os.getppid(): (1, 'claude')}), {'a'})
        self.assertIsNone(self.open_sessions({me: (1, 'claude')}))
        self.assertEqual(self.open_sessions({me: (1, 'claude')}, CLAUDE_PID=str(me), CLAUDE_CODE_SESSION_ID='b'), {'a', 'b'})

    def test_a_process_that_started_after_the_listing_is_skipped(self):
        with mock.patch.object(h.limits, 'processes', lambda: {}):
            self.assertEqual(list(h.left_running(h.limits.cgroup_of(os.getpid()), 0)), [])


    def test_a_headless_browser_left_behind_is_listed(self):
        fake = [sys.executable, '-c', 'import time; time.sleep(20)', '--headless=new']
        with subprocess.Popen(fake) as p, mock.patch.object(h, 'LEFTOVER_AGE', 0):
            time.sleep(0.3)
            table = h.limits.processes()
            self.assertNotIn(p.pid, [b['pid'] for b in h.stray_browsers()], 'its parent is still there')
            with mock.patch.object(h.limits, 'processes', lambda: {**table, p.pid: (1, 'chrome'), 1: (0, 'systemd')}):
                self.assertIn(p.pid, [b['pid'] for b in h.stray_browsers()])
            p.kill()


FAKE_BROWSER = """
import socket, sys, time
s = socket.create_server(('127.0.0.1', 0)); print(s.getsockname()[1], flush=True)
s.settimeout(0.05); held = []
while True:
    try: held.append(s.accept())
    except OSError: pass
"""


class Browsers(unittest.TestCase):
    def setUp(self):
        self.addCleanup(lambda: Path(h.limits.RUN, 'browsers.json').unlink(missing_ok=True))
        self.now = time.monotonic()
        for target, name, value in ((h, 'LEFTOVER_AGE', 0), (h.time, 'monotonic', lambda: self.now)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def start(self, profile='/tmp/chrome-x'):
        p = subprocess.Popen([sys.executable, '-c', FAKE_BROWSER, '--headless=new', '--user-data-dir=' + profile],
                             stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        self.port = int(p.stdout.readline())
        self.cpu = 1.0
        patch = mock.patch.object(h, 'stray_browsers', lambda: [
            {'pid': p.pid, 'name': 'chrome', 'size': 5, 'hours': (self.now - self.began) / h.HOUR,
             'cores': self.cpu / (self.now - self.began)}])
        self.began = self.now - 5000
        patch.start()
        self.addCleanup(patch.stop)
        return p

    def later(self, seconds=h.HOUR, cpu=0.0):
        self.now, self.cpu = self.now + seconds, self.cpu + cpu
        return len(h.close_browsers())

    def test_closed_after_two_quiet_looks(self):
        p = self.start()
        self.assertEqual((self.later(), self.later(600)), (0, 0))
        self.assertIsNone(p.poll())
        self.assertEqual(self.later(), 1)
        self.assertEqual(p.wait(5), -15)

    def test_one_that_works_stays(self):
        p = self.start()
        self.assertEqual([self.later(cpu=60) for _ in range(4)], [0] * 4)
        self.assertIsNone(p.poll())

    def test_one_with_a_client_stays(self):
        p = self.start()
        with h.limits.contextlib.closing(__import__('socket').create_connection(('127.0.0.1', self.port))):
            self.assertTrue(h.has_client(p.pid))
            self.assertEqual([self.later() for _ in range(3)], [0] * 3)
        self.assertIsNone(p.poll())

    def test_one_with_a_real_profile_stays(self):
        p = self.start('/home/x/.config/google-chrome')
        self.assertEqual([self.later() for _ in range(3)], [0] * 3)
        self.assertIsNone(p.poll())


class Git(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name, 'repo')
        self.repo.mkdir()
        self.git('init', '-q', '-b', 'main')
        self.git('config', 'user.email', 'a@example.com')
        self.git('config', 'user.name', 'a')
        (self.repo / '.gitignore').write_text('build/\n.env\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'one')

    def git(self, *args, at=None):
        return subprocess.run(['git', '-C', str(at or self.repo), *args], check=True, capture_output=True, text=True).stdout

    def tree(self, branch, commit=False):
        path = self.repo.parent / branch.replace('/', '-')
        self.git('worktree', 'add', '-q', '-b', branch, str(path))
        if commit:
            self.git('commit', '-q', '--allow-empty', '-m', branch, at=path)
        return path

    def tidy(self, in_use=''):
        for name in ('index', 'HEAD', 'logs', 'refs', 'worktrees'):
            path = self.repo / '.git' / name
            if path.exists():
                make_old(path)
        for path in self.repo.parent.iterdir():
            os.utime(path, (OLD, OLD))
        return h.tidy_git(str(self.repo), in_use)

    def test_only_finished_agent_work_goes(self):
        done, work = self.tree('claude/done'), self.tree('claude/work', commit=True)
        (done / 'build').mkdir()
        (done / 'build/x').touch()
        secret, dirty, person = self.tree('claude/secret'), self.tree('claude/dirty'), self.tree('mine')
        (secret / '.env').write_text('KEY=only here')
        (self.repo / '.env').write_text('KEY=main')
        shutil.copy(self.repo / '.env', done / '.env')  # the same as in the main checkout, so not a loss
        (dirty / 'new').touch()
        busy, locked = self.tree('claude/busy'), self.tree('claude/locked')
        self.git('worktree', 'lock', str(locked))
        for name in ('codex/merged', 'feature', 'dev'):
            self.git('branch', name)
        self.git('switch', '-qc', 'codex/unmerged')
        self.git('commit', '-q', '--allow-empty', '-m', 'only here')
        self.git('switch', '-q', 'main')
        trees, branches = self.tidy(in_use=f'{busy}/build')
        self.assertEqual(trees, [str(done)])
        self.assertEqual(sorted(branches), ['claude/done', 'codex/merged'])
        for path in (work, secret, dirty, person, busy, locked):
            self.assertTrue(path.exists(), path)
        log = [json.loads(line) for line in Path(h.limits.LOG).read_text().splitlines()]
        commit = next(e['commit'] for e in log if e.get('name') == 'codex/merged')
        self.git('branch', 'codex/merged', commit)  # what the README says about getting one back

    def test_recent_work_stays(self):
        path = self.tree('claude/new')
        self.git('branch', 'claude/also-new')
        self.assertEqual(h.tidy_git(str(self.repo), ''), ([], []))
        self.assertTrue(path.exists())

    def test_every_repository_claude_was_used_in_is_found_once(self):
        with tempfile.TemporaryDirectory() as config, mock.patch.object(h, 'CONFIG', config):
            for name, cwd in (('a', self.repo), ('b', self.tree('claude/x')), ('c', '/nonexistent'), ('d', config)):
                Path(config, 'projects', name).mkdir(parents=True)
                Path(config, 'projects', name, 's.jsonl').write_text('{"type":"x"}\n' + json.dumps(
                    {'cwd': str(cwd)}, separators=(',', ':')) + '\n')
            self.assertEqual(list(h.known_repositories('')), [str(self.repo / '.git')])

    def test_not_a_repository(self):
        self.assertEqual(h.tidy_git(str(self.repo.parent), ''), ([], []))


CHILD = '''
import json, os, subprocess, sys, time
sys.path.insert(0, sys.argv[1])
import housekeeping as h
h.limits.prepare_slice(); h.limits.move(os.getpid())
h.limits.session_process = lambda table: os.getpid()
h.FILES_SHARE, h.GB, h.LEFTOVER_AGE = 0, 20 * 2**20, 1
with open(sys.argv[2], 'wb') as f: f.write(b'x' * 30 * 2**20)
subprocess.run('sleep 8 & python3 -c "x = bytearray(40 * 2**20); import time; time.sleep(8)" & echo', shell=True,
               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(1.5)
print(json.dumps([h.notes({'session_id': 'x'}), h.notes({'session_id': 'x'})]))
'''


@unittest.skipUnless(shutil.which('systemd-run') and 'cpu' in Path(
    f'/sys/fs/cgroup/user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service/cgroup.controllers').read_text(),
    'systemd here does not let a user set limits')
class Notes(unittest.TestCase):
    def test_claude_is_told_once_what_its_session_holds(self):
        self.addCleanup(subprocess.run, ['systemctl', '--user', 'stop', h.limits.SLICE], capture_output=True)
        with tempfile.TemporaryDirectory(dir=os.environ['XDG_RUNTIME_DIR']) as ram:
            r = subprocess.run(['systemd-run', '--user', '--scope', '-q', '--collect', '--', sys.executable, '-c', CHILD,
                                str(SCRIPT.parent), ram + '/file'], capture_output=True, text=True, timeout=40)
        self.assertEqual(r.returncode, 0, r.stderr)
        first, second = json.loads(r.stdout)
        self.assertEqual(len(first), 2, first)
        self.assertIn('RAM-backed', first[0])
        self.assertIn('python3 (pid', first[1])
        self.assertNotIn('sleep (pid', first[1])
        self.assertEqual(second, [])


AMD = '''pos:\t0
drm-driver:\tamdgpu
drm-client-id:\t1083
drm-total-vram:\t9 GiB
drm-resident-vram:\t2048 MiB
drm-memory-vram:\t2097152 KiB
drm-memory-gtt: \t2048 KiB
drm-engine-gfx:\t1000000000 ns
drm-engine-compute:\t3000000000 ns
drm-engine-capacity-video:\t2
'''


class Gpu(unittest.TestCase):
    def test_reads_what_the_driver_says(self):
        self.assertEqual(h.gpu_use(AMD), ('1083', 2 * h.GB, 4.0))
        self.assertEqual(h.gpu_use(AMD.replace('drm-resident-vram', 'x'))[1], 2 * h.GB)
        self.assertEqual(h.gpu_use('pos:\t0\n'), ('', 0, 0))
        self.assertEqual(h.gpu_clients(os.getpid()), (0, 0))

    def test_only_two_busy_sessions_compete(self):
        def rivals(**jobs):
            with mock.patch.object(h, 'gpu_jobs', lambda: {int(k[1:]): (g, h.GB, use) for k, (g, use) in jobs.items()}):
                return h.gpu_rivals('/a')
        self.assertEqual(rivals()[0], [])
        self.assertEqual(rivals(p1=('/a', 1))[0], [], 'one model alone may use all of it')
        self.assertEqual(rivals(p1=('/a', 1), p2=('/a', 1))[0], [])
        self.assertEqual(rivals(p1=('/a', 1), p2=('/b', 0.01))[0], [], 'the other one is idle')
        self.assertEqual(rivals(p1=('/b', 1), p2=('/c', 1))[0], [], 'not about this session')
        pids, text = rivals(p2=('/a', 0.5), p1=('/b', 0.5))
        self.assertEqual(pids, [2, 1])
        self.assertIn('1.0 GB of video memory', text)


class Review(unittest.TestCase):
    def test_asks_when_due_until_it_is_done(self):
        env = {'AGENT_LIMITS_REVIEW_DAYS': '7', 'CLAUDE_CODE_ENTRYPOINT': 'cli'}
        daily = Path(h.limits.RUN, 'tidied/review')
        with tempfile.TemporaryDirectory() as data, mock.patch.dict(os.environ, env), \
                mock.patch.multiple(h.limits, DATA=data, LOG=data + '/events.jsonl', REVIEWED=data + '/reviewed'):
            self.addCleanup(daily.unlink, missing_ok=True)
            Path(h.limits.LOG).write_text('{"event": "command"}\n' * 199)
            self.assertIsNone(h.review({}), 'the first period has only started')
            os.utime(h.limits.REVIEWED, (OLD, OLD))
            self.assertIsNone(h.review({}), 'too few commands')
            h.limits.log('command')
            for name, value in (('CLAUDE_CODE_ENTRYPOINT', 'sdk-cli'), ('AGENT_LIMITS_REVIEW_DAYS', '0')):
                with mock.patch.dict(os.environ, {name: value}):
                    self.assertIsNone(h.review({}), name)
            self.assertIn('skills/improve/SKILL.md', h.review({}))
            self.assertIsNone(h.review({}), 'once a day')
            os.utime(daily, (OLD, OLD))
            self.assertIsNotNone(h.review({}), 'again, as nobody did it')
            os.utime(daily, (OLD, OLD))
            Path(h.limits.LOG).write_text('')  # the lines above are not whole events
            subprocess.run([sys.executable, str(SCRIPT.parent / 'report.py')], check=True, capture_output=True,
                           env={**os.environ, 'CLAUDE_PLUGIN_DATA': data})
            self.assertIsNone(h.review({}), 'it was done')
            # Someone who never set it is told once that they can, and no review is started.
            Path(h.limits.LOG).write_text('{"event": "command"}\n' * 200)
            del os.environ['AGENT_LIMITS_REVIEW_DAYS']
            os.utime(h.limits.REVIEWED, (OLD, OLD))
            self.assertIn('Do not start it yourself', h.review({}))
            os.utime(daily, (OLD, OLD))
            self.assertIsNone(h.review({}), 'only once')


class Hook(unittest.TestCase):
    def test_bad_input_is_silent_and_succeeds(self):
        for text in ('', 'nonsense', '3', '{"cwd": 3}'):
            r = subprocess.run([sys.executable, '-I', str(SCRIPT), 'tidy'], input=text, capture_output=True, text=True,
                               env={**os.environ, 'CLAUDE_CONFIG_DIR': '/nonexistent'})
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, '', ''), text)


if __name__ == '__main__':
    unittest.main()
