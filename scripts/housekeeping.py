#!/usr/bin/env python3
"""housekeeping.py [tidy|list]: what agents leave behind in memory and on disk.

- notes():  tells Claude when its own session fills a RAM-backed /tmp, holds a lot of
            memory, or left something running. Called by the `after` hook.
- tidy():   once an hour while Claude Code is in use, from the SessionStart and `after`
            hooks. Moves temporary folders of closed sessions from memory to disk and
            deletes them there two weeks later. Closes headless browsers that nothing
            uses. Once a day per repository, removes merged branches and worktrees that
            agents made and nobody touched for a week.
- list:     for people. Shows the rest, and changes nothing.

It only deletes what it can prove is finished with. Anything in doubt is listed instead.
"""
import contextlib
import fcntl
import filecmp
import glob
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import resource_limits as limits  # noqa: E402

GB = 2**30
HOUR = 3600
CONFIG = os.environ.get('CLAUDE_CONFIG_DIR') or os.path.expanduser('~/.claude')
FILES_SHARE = 0.02      # of RAM in temporary files, before Claude is told
MEMORY_SHARE = 0.20     # of RAM in one session's programs, before Claude is told
LEFTOVER_AGE = HOUR / 2
GPU_JOB = GB / 2        # of video memory; less is an ordinary program that draws something
GPU_BUSY = 0.2          # of the GPU, before two programs count as competing for it
SCRATCH_IDLE = 6 * HOUR       # then a closed session's temporary files move to disk
SCRATCH_KEEP = 14 * 24 * HOUR  # and are deleted there
REVIEW_COMMANDS = 200         # fewer say too little
GIT_IDLE = 7 * 24 * HOUR
BROWSER_WATCH = 0.75 * HOUR  # between two looks at a browser before it can count as lost
BROWSER_IDLE = 0.003         # cores; an idle headless Chrome was measured at 0.001 or less
# Ignored files that tools write again by themselves.
GENERATED = re.compile(r'(.*/)?(\.flutter-plugins(-dependencies)?|\.DS_Store|\.eslintcache|[^/]*\.(pyc|tsbuildinfo))')
DISK = os.environ.get('AGENT_LIMITS_DISK', '/var/tmp')
AGENT_BRANCH = re.compile(r'(claude|codex|cursor|agent|worktree)[-/]')


def gb(size):
    return f'{size / GB:.1f} GB' if size >= GB / 10 else f'{size / 2**20:.0f} MB'


# --- temporary files --------------------------------------------------------

def temp_roots():
    """Where Claude Code keeps temporary files: now, and before the setting was changed."""
    bases = dict.fromkeys([os.environ.get('CLAUDE_CODE_TMPDIR') or '/tmp', '/tmp'])
    return [os.path.join(base, f'claude-{os.getuid()}') for base in bases]


def in_ram(path):
    """Whether files at this path live in memory."""
    path, best = os.path.realpath(path), ('', '')
    with open('/proc/self/mounts') as f:
        for line in f:
            _, mount, kind = line.split()[:3]
            if (path + '/').startswith(mount.rstrip('/') + '/') and len(mount) >= len(best[0]):
                best = mount, kind
    return best[1] in ('tmpfs', 'ramfs')


def measure(folder, deadline=None):
    """(bytes, time of the last change) of everything in a folder."""
    size, newest, stack = 0, os.lstat(folder).st_mtime, [folder]
    while stack:
        with contextlib.suppress(FileNotFoundError), os.scandir(stack.pop()) as entries:
            for entry in entries:
                with contextlib.suppress(FileNotFoundError):
                    info = entry.stat(follow_symlinks=False)
                    size += info.st_blocks * 512
                    newest = max(newest, info.st_mtime, info.st_ctime)
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
        if deadline and time.monotonic() > deadline:
            break
    return size, newest


def folder_name(session):
    """Claude Code names a session's scratch folder after a hash of its id."""
    return f"{int.from_bytes(hashlib.sha256(session.encode()).digest()[:8], 'big') % 10**12:012}"


def folders_of(session):
    for root in temp_roots():
        yield os.path.join(root, 's', folder_name(session))
        yield from glob.glob(os.path.join(glob.escape(root), '-*', glob.escape(session)))


def open_sessions():
    """Ids of open sessions, or None when there is a Claude process we cannot place."""
    # This session may not have written its own record yet.
    found = {os.environ.get('CLAUDE_CODE_SESSION_ID')} - {None}
    placed = {int(pid) for pid in [os.environ.get('CLAUDE_PID', '')] if pid.isdigit()}
    for path in glob.glob(os.path.join(glob.escape(CONFIG), 'sessions', '*.json')):
        record = limits.load_json(path, {})
        if record.get('sessionId') and os.path.exists(f"/proc/{record.get('pid')}"):
            found.add(record['sessionId'])
            placed.add(record['pid'])
    tree = limits.processes()
    for pid, (parent, name) in tree.items():
        if name == 'claude' and pid not in placed and tree.get(parent, (0, ''))[1] != 'claude':
            with contextlib.suppress(OSError):
                if os.stat(f'/proc/{pid}').st_uid == os.getuid():
                    return None
    return found


def paths_in_use():
    """Every path a process of this user has open, runs from, or was started with."""
    found = set()
    for entry in os.listdir('/proc'):
        if not entry.isdigit() or int(entry) == os.getpid():
            continue
        base = f'/proc/{entry}'
        with contextlib.suppress(OSError):
            if os.stat(base).st_uid != os.getuid():
                continue
            with open(f'{base}/cmdline', 'rb') as f:
                found.add(f.read().decode(errors='replace'))
            for link in ('cwd', 'exe', *(f'fd/{n}' for n in os.listdir(f'{base}/fd'))):
                with contextlib.suppress(OSError):
                    found.add(os.readlink(f'{base}/{link}'))
    return '\n'.join(found)


def used(path, in_use):
    return re.search(re.escape(path) + r'(?![\w.-])', in_use) is not None


def closed_scratch(in_use):
    """(folder, bytes, seconds idle, why it stays or None) for each closed session."""
    live = open_sessions()
    if live is None:
        return
    sessions = {os.path.basename(p)[:-6] for p in glob.glob(os.path.join(glob.escape(CONFIG), 'projects/*/*.jsonl'))}
    for session in sorted(sessions - live):
        for folder in folders_of(session):
            if os.path.islink(folder) or not os.path.isdir(folder) or os.stat(folder).st_uid != os.getuid():
                continue
            size, newest = measure(folder)
            idle, least = time.time() - newest, SCRATCH_IDLE if in_ram(folder) else SCRATCH_KEEP
            why = None
            if used(folder, in_use):
                why = 'a program is using it'
            elif idle < least:
                why = f'last used {idle / HOUR:.0f}h ago'
            yield folder, size, idle, why


def shelf():
    """A private folder on disk for what closed sessions left in memory, or None."""
    path = os.path.join(DISK, f'claude-{os.getuid()}', 'closed')
    with contextlib.suppress(OSError):
        os.makedirs(path, mode=0o700, exist_ok=True)
        for part in (os.path.dirname(path), path):
            info = os.lstat(part)
            # Anyone can write to /var/tmp, so make sure that nobody else made this folder.
            if info.st_uid != os.getuid() or not os.path.isdir(part) or os.path.islink(part):
                return None
        os.chmod(os.path.dirname(path), 0o700)
        return None if in_ram(path) else path
    return None


def to_disk(folder, size, place):
    """Copy, and only then delete. False when it did not fit or could not be read."""
    space = os.statvfs(place)
    target = os.path.join(place, f'{time.strftime("%Y%m%d-%H%M%S")}-{os.path.basename(folder)}')
    if space.f_bavail * space.f_frsize < 5 * GB + 2 * size or os.path.exists(target):
        return False
    try:
        subprocess.run(['cp', '-a', '-T', '--', folder, target + '.part'], check=True, capture_output=True, timeout=400)
    except subprocess.SubprocessError:
        shutil.rmtree(target + '.part', ignore_errors=True)
        return False
    os.rename(target + '.part', target)
    shutil.rmtree(folder, ignore_errors=True)
    limits.log('moved', name=folder, to=target, bytes=size)
    return True


def tidy_scratch(in_use):
    """Bytes moved out of memory, and bytes deleted from disk."""
    moved = deleted = 0
    place = shelf()
    for path, size, _, why in closed_scratch(in_use):
        if why:
            continue
        if in_ram(path):
            moved += size if place and to_disk(path, size, place) else 0
        else:
            shutil.rmtree(path, ignore_errors=True)
            deleted += size
            limits.log('removed', kind='scratch', name=path, bytes=size)
    for name in os.listdir(place) if place else []:
        path = os.path.join(place, name)
        stamp = re.match(r'(\d{8}-\d{6})-', name)
        if not stamp or os.path.islink(path) or used(path, in_use):
            continue
        if name.endswith('.part') or time.time() - time.mktime(time.strptime(stamp[1], '%Y%m%d-%H%M%S')) > SCRATCH_KEEP:
            size = measure(path)[0]
            shutil.rmtree(path, ignore_errors=True)
            deleted += size
            limits.log('removed', kind='scratch', name=path, bytes=size)
    return moved, deleted


# --- branches and worktrees -------------------------------------------------

def git(folder, *args, timeout=30):
    return subprocess.run(['git', '-C', folder, *args], check=True, capture_output=True, text=True, timeout=timeout,
                          env={**os.environ, 'GIT_OPTIONAL_LOCKS': '0'}).stdout


def age(*paths):
    """Seconds since the newest of these files changed; 0 when none can be read."""
    times = []
    for path in paths:
        with contextlib.suppress(OSError):
            times.append(os.stat(path).st_mtime)
    return time.time() - max(times) if times else 0


def repository(folder):
    """The main checkout, its .git folder, and the branches that finished work goes to."""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        common = os.path.realpath(os.path.join(folder, git(folder, 'rev-parse', '--git-common-dir').strip()))
        refs = git(folder, 'for-each-ref', '--format=%(refname) %(symref)', 'refs/heads', 'refs/remotes/origin/HEAD')
        names = [line.split() for line in refs.splitlines()]
        targets = [n[1] for n in names if len(n) == 2]
        targets += [n[0] for n in names if n[0] in ('refs/heads/main', 'refs/heads/master')]
        return common, targets
    return None, []


def worktrees(folder):
    """Linked worktrees as dictionaries, without the main checkout."""
    for block in git(folder, 'worktree', 'list', '--porcelain').strip().split('\n\n')[1:]:
        fields = dict((line.split(' ', 1) + [''])[:2] for line in block.splitlines())
        fields['branch'] = fields.get('branch', '').removeprefix('refs/heads/')
        yield fields


def known_repositories(folder):
    """One checkout of each repository that Claude Code was used in, this one first."""
    folders, found = [folder], {}
    for project in glob.glob(os.path.join(glob.escape(CONFIG), 'projects', '*')):
        logs = glob.glob(os.path.join(glob.escape(project), '*.jsonl'))
        with contextlib.suppress(OSError, ValueError):
            with open(max(logs, key=os.path.getmtime), errors='replace') as f:
                where = re.search(r'"cwd":("(?:[^"\\]|\\.)*")', f.read(200_000))
            if where:
                folders.append(json.loads(where[1]))
    for path in folders:
        if path and os.path.isdir(path):
            common = repository(path)[0]
            if common:
                found.setdefault(common, path)
    return found


def replaceable(name, path, main):
    """Whether an ignored file can go: a link, written by a tool, or the same in the main checkout."""
    file, other = os.path.join(path, name), os.path.join(main, name)
    if os.path.islink(file) or GENERATED.fullmatch(name):
        return True
    with contextlib.suppress(OSError):
        return filecmp.cmp(file, other, shallow=False)
    return False


def merged(folder, commit, targets):
    return any(subprocess.run(['git', '-C', folder, 'merge-base', '--is-ancestor', commit, target],
                              capture_output=True, timeout=30).returncode == 0 for target in targets)


def old_worktrees(folder, in_use):
    """(worktree, is it merged, why it must stay or None) for each one idle for a week."""
    _, targets = repository(folder)
    main = git(folder, 'worktree', 'list', '--porcelain').split('\n', 1)[0].removeprefix('worktree ')
    for tree in worktrees(folder):
        path = tree['worktree']
        if not os.path.isdir(path):
            continue
        own = git(path, 'rev-parse', '--absolute-git-dir').strip()
        if age(*(os.path.join(own, n) for n in ('index', 'HEAD', 'logs/HEAD')), path) < GIT_IDLE:
            continue
        # Folders git ignores are dependencies and builds. A single ignored file can be
        # a .env or a database that exists nowhere else.
        state = [(entry[:2], entry[3:]) for entry in git(path, 'status', '--porcelain', '-z', '--ignored').split('\0') if entry]
        loose = [name for kind, name in state if kind == '!!' and not name.endswith('/')
                 and not replaceable(name, path, main)]
        why = None
        if 'locked' in tree:
            why = 'locked'
        elif used(path, in_use):
            why = 'a program is using it'
        elif any(kind != '!!' for kind, _ in state):
            why = 'uncommitted changes'
        elif loose:
            why = 'ignored files: ' + ', '.join(loose[:3])
        yield tree, merged(folder, tree['HEAD'], targets), why


def tidy_git(folder, in_use):
    """Remove finished work of agents. Every commit in it is also in the main branch."""
    common, targets = repository(folder)
    if not targets:
        return [], []
    trees, branches = [], []
    for tree, done, why in old_worktrees(folder, in_use):
        ours = AGENT_BRANCH.match(tree['branch']) or '/.claude/worktrees/' in tree['worktree']
        if done and not why and ours:
            with contextlib.suppress(subprocess.SubprocessError):
                git(folder, 'worktree', 'remove', tree['worktree'], timeout=300)  # refuses if anything changed meanwhile
                trees.append(tree['worktree'])
                limits.log('removed', kind='worktree', name=tree['worktree'], commit=tree['HEAD'])
    busy = {tree['branch'] for tree in worktrees(folder)}
    current = git(folder, 'for-each-ref', '--format=%(refname:short) %(objectname) %(HEAD)', 'refs/heads')
    for line in current.splitlines():
        name, commit, *here = line.split()
        if here or name in busy or not AGENT_BRANCH.match(name) or not merged(folder, commit, targets):
            continue
        if age(os.path.join(common, 'logs/refs/heads', name), os.path.join(common, 'refs/heads', name)) < GIT_IDLE:
            continue
        with contextlib.suppress(subprocess.SubprocessError):
            git(folder, 'branch', '-d', name)  # refuses if it is not merged after all
            branches.append(name)
            limits.log('removed', kind='branch', name=name, commit=commit)
    return trees, branches


# --- one session ------------------------------------------------------------

def details(pid):
    """(seconds alive, CPU seconds, bytes) of a process."""
    tick = os.sysconf('SC_CLK_TCK')
    with open(f'/proc/{pid}/stat') as f:
        text = f.read()
    fields = text[text.rindex(')') + 2:].split()
    with open('/proc/uptime') as f:
        alive = float(f.read().split()[0]) - int(fields[19]) / tick
    size = 0
    with open(f'/proc/{pid}/status') as f:
        for line in f:
            if line.startswith(('RssAnon:', 'VmSwap:')):
                size += int(line.split()[1]) * 1024
    return alive, (int(fields[11]) + int(fields[12])) / tick, size


def gpu_use(text):
    """(client, bytes of video memory, seconds of work) from what a graphics driver says about an open file."""
    fields = dict(line.split(':', 1) for line in text.splitlines() if line.startswith('drm-'))
    size, work = {'resident': 0, 'memory': 0}, 0
    for name, value in fields.items():
        number, *unit = value.split() or ['']
        memory = re.match(r'drm-(resident|memory)-(vram|local)', name)
        if number.isdigit() and memory:
            size[memory[1]] += int(number) * {'KiB': 2**10, 'MiB': 2**20}.get(''.join(unit), 1)
        elif number.isdigit() and name.startswith('drm-engine-') and unit == ['ns']:
            work += int(number) / 1e9
    return fields.get('drm-client-id', '').strip(), size['resident'] or size['memory'], work  # old kernels lack one


def gpu_clients(pid):
    """(bytes of video memory, seconds of GPU work) of a process.

    AMD and Intel drivers publish this. NVIDIA's own driver does not, and counts as 0 here.
    """
    clients = {}
    with contextlib.suppress(OSError):
        for n in os.listdir(f'/proc/{pid}/fd'):
            with contextlib.suppress(OSError):
                if os.readlink(f'/proc/{pid}/fd/{n}').startswith('/dev/dri/'):
                    with open(f'/proc/{pid}/fdinfo/{n}') as f:
                        client, *use = gpu_use(f.read())
                    clients[client] = use  # one client can have several files open
    return sum(size for size, _ in clients.values()), sum(work for _, work in clients.values())


def gpu_jobs(seconds=1.0):
    """Programs of agents that hold video memory: pid -> (group, bytes, share of the GPU in use)."""
    first = {}
    for pid in limits.processes():
        with contextlib.suppress(OSError):
            group = limits.cgroup_of(pid)
            if limits.covered(group):
                size, work = gpu_clients(pid)
                if size >= GPU_JOB:
                    first[pid] = group, size, work
    if not first:
        return {}
    started = time.monotonic()
    time.sleep(seconds)
    passed = time.monotonic() - started
    return {pid: (group, size, max(0, gpu_clients(pid)[1] - work) / passed)
            for pid, (group, size, work) in first.items()}


def gpu_rivals(group):
    """Programs of this session and of others that compete for the GPU, and what to tell Claude.

    Apps are left out. The one GPU this was measured on draws them first anyway, see AGENTS.md.
    """
    jobs = {pid: job for pid, job in gpu_jobs().items() if job[2] >= GPU_BUSY}
    mine = sorted(pid for pid, job in jobs.items() if job[0] == group)
    others = sorted(pid for pid, job in jobs.items() if job[0] != group)
    if not mine or not others:
        return [], ''
    tree = limits.processes()

    def names(pids):
        return ', '.join(f"{tree.get(p, (0, '?'))[1]} (pid {p}, {gb(jobs[p][1])} of video memory)" for p in pids)

    return mine + others, (
        f'the GPU is shared right now: {names(mine)} of this session and {names(others)} of another session both work '
        'on it, so each slows the other down. If yours can wait, run it when the other one is done. Leave the other '
        'one alone, and do not trust timings taken meanwhile.')


def left_running(group, session):
    """Old, costly process trees in a session's group that the session no longer has as children."""
    tree, roots = limits.processes(), {}
    with open(f'/sys/fs/cgroup{group}/cgroup.procs') as f:
        members = {int(line) for line in f} & tree.keys()  # some start or exit meanwhile
    for pid in members:
        top, at, seen = pid, pid, set()
        while at in tree and at != session and at not in seen:
            seen.add(at)
            if at in members:
                top = at
            at = tree[at][0]
        if at != session:
            roots.setdefault(top, []).append(pid)
    for top, pids in roots.items():
        with contextlib.suppress(OSError):
            alive = details(top)[0]
            cpu = size = 0
            biggest = (0, tree[top][1])
            for pid in pids:
                with contextlib.suppress(OSError):
                    _, seconds, held = details(pid)
                    held += gpu_clients(pid)[0]
                    cpu, size = cpu + seconds, size + held
                    biggest = max(biggest, (seconds + held / 2**20, tree[pid][1]))
            if alive >= LEFTOVER_AGE and (size >= GB / 2 or cpu / alive >= 0.5):
                yield {'pid': top, 'name': biggest[1], 'count': len(pids), 'hours': alive / HOUR,
                       'size': size, 'cores': cpu / alive}


def stray_browsers():
    """Headless browsers that outlived what started them.

    Chrome moves itself to a group of its own, so left_running() cannot see these or say whose they are.
    """
    tree = limits.processes()
    for pid, (parent, name) in tree.items():
        with contextlib.suppress(OSError):
            with open(f'/proc/{pid}/cmdline', 'rb') as f:
                line = f.read()
            if b'--headless' not in line or b'--type=' in line or tree.get(parent, (0, 'systemd'))[1] != 'systemd':
                continue
            family = [pid]
            for at in family:
                family += [p for p, (up, _) in tree.items() if up == at]
            alive, cpu, size = details(pid)[0], 0, 0
            for member in family:
                with contextlib.suppress(OSError):
                    _, seconds, held = details(member)
                    cpu, size = cpu + seconds, size + held
            if alive >= LEFTOVER_AGE:
                yield {'pid': pid, 'name': name, 'count': len(family), 'hours': alive / HOUR, 'size': size,
                       'cores': cpu / alive}


def has_client(pid):
    """Whether anything is connected to a port that this process listens on."""
    own, rows = set(), []
    for n in os.listdir(f'/proc/{pid}/fd'):
        with contextlib.suppress(OSError):
            own.add(os.readlink(f'/proc/{pid}/fd/{n}'))
    for table in ('tcp', 'tcp6'):
        with contextlib.suppress(OSError), open(f'/proc/{pid}/net/{table}') as f:
            rows += [line.split() for line in f][1:]
    ports = {row[1].split(':')[1] for row in rows if row[3] == '0A' and f'socket:[{row[9]}]' in own}
    return any(row[3] == '01' and row[1].split(':')[1] in ports for row in rows)


def close_browsers():
    """Close headless browsers that nothing used between two looks. Returns how many.

    Only with a throwaway profile in a temporary folder. Time asleep does not count.
    """
    path, now, closed = os.path.join(limits.RUN, 'browsers.json'), time.monotonic(), []
    seen, watched = limits.load_json(path, {}), {}
    bases = {'/tmp', '/var/tmp', DISK, os.environ.get('TMPDIR') or '/tmp', *temp_roots()}
    for b in stray_browsers():
        with contextlib.suppress(OSError):
            with open(f"/proc/{b['pid']}/cmdline", 'rb') as f:
                profile = re.search(r'--user-data-dir=([^\0]+)', f.read().decode(errors='replace'))
            if not profile or not any(profile[1].startswith(base.rstrip('/') + '/') for base in bases):
                continue
            if has_client(b['pid']):
                continue
            used_cpu = b['cores'] * b['hours'] * HOUR
            key = f"{b['pid']}-{now - b['hours'] * HOUR:.0f}"[:-1]  # the start time, so that a reused pid is new
            first, before = seen.get(key, (now, used_cpu))
            if now - first < BROWSER_WATCH:
                watched[key] = first, before
            elif (used_cpu - before) / (now - first) >= BROWSER_IDLE:
                watched[key] = now, used_cpu
            else:
                os.kill(b['pid'], signal.SIGTERM)
                closed.append(b)
                limits.log('removed', kind='browser', name=b['name'], pid=b['pid'], bytes=b['size'])
    limits.save_json(path, watched)
    return closed


def describe(p):
    return (f"{p['name']} (pid {p['pid']}, {p['count']} process{'es' * (p['count'] > 1)}, {p['hours']:.1f}h, "
            f"{gb(p['size'])}, {p['cores']:.1f} cores)")


def notes(event):
    """What Claude should know about its own session. Each thing once, and again if it doubles."""
    session = limits.session_process(limits.processes())
    group = limits.cgroup_of(os.getpid())
    if session is None or not limits.covered(group):
        return []
    told_path = os.path.join(limits.RUN, 'told', re.sub(r'\W', '_', str(event.get('session_id')))[:80])
    told = limits.load_json(told_path, {})
    total, found = limits.memory()['MemTotal'], []

    def grew(kind, size, least):
        if size < max(least, 2 * told.get(kind, 0)):
            return False
        told[kind] = size
        return True

    with open(f'/sys/fs/cgroup{group}/memory.stat') as f:
        stat = {name: int(value) for name, value in map(str.split, f)}
    # The kernel charges files in a RAM-backed /tmp to the session that wrote them, but not
    # the part it has swapped out, so the session's own folders are also measured.
    files, own, deadline = stat['shmem'], 0, time.monotonic() + 3
    for folder in folders_of(str(event.get('session_id'))):
        if os.path.isdir(folder) and in_ram(folder):
            own += measure(folder, deadline)[0]
    files = max(files, own)
    if grew('files', files, max(GB / 2, total * FILES_SHARE)):
        found.append(f'this session keeps {gb(files)} of temporary files in a RAM-backed folder such as /tmp, which '
                     'takes memory from everything else on this machine. Delete the ones you made and no longer '
                     'need, and write large output to /var/tmp or the project folder, which are on disk.')
    if grew('memory', stat['anon'], total * MEMORY_SHARE):
        sizes, tree = [], limits.processes()
        with open(f'/sys/fs/cgroup{group}/cgroup.procs') as f:
            for pid in map(int, f):
                with contextlib.suppress(OSError):
                    sizes.append((details(pid)[2], pid))
        top = ', '.join(f"{tree.get(pid, (0, '?'))[1]} (pid {pid}, {gb(size)})" for size, pid in sorted(sizes)[:-4:-1])
        found.append(f"programs started by this session hold {gb(stat['anon'])} of memory, most of it in {top}. "
                     'Stop what you no longer need, or run fewer at once.')
    rivals, text = gpu_rivals(group)
    if rivals and rivals != told.get('gpu'):
        told['gpu'] = rivals
        found.append(text)
    old = [p for p in left_running(group, session) if p['pid'] not in told.get('pids', [])]
    if old:
        told['pids'] = told.get('pids', []) + [p['pid'] for p in old]
        found.append('still running although the command that started it is over: '
                     + '; '.join(map(describe, old[:5])) + '. If you started it and no longer need it, stop it by '
                     'pid. Leave it alone if it is meant to keep running.')
    if found:
        limits.save_json(told_path, told)
        limits.log('told', session=event.get('session_id'), files_gb=round(files / GB, 1),
                   memory_gb=round(stat['anon'] / GB, 1), running=[p['name'] for p in old], gpu=len(rivals))
    return found


# --- actions ----------------------------------------------------------------

def due(name, every):
    """True once per period, for all sessions together."""
    path = os.path.join(limits.RUN, 'tidied', re.sub(r'\W', '_', name)[-150:])
    if os.path.exists(path) and age(path) < every:
        return False
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w'):
        return True


def tidy(event):
    """What was cleaned up, in words, or None. Cheap when nothing is due."""
    if os.environ.get('AGENT_LIMITS_NO_CLEANUP') == '1' or not due('hourly', HOUR):
        return None
    with open(os.path.join(limits.RUN, 'tidy'), 'w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        done, undo = [], ''
        browsers = close_browsers()
        if browsers:
            done.append(f"closed {len(browsers)} headless browser{'s' * (len(browsers) > 1)} that nothing was using "
                        f"({gb(sum(b['size'] for b in browsers))})")
        in_use = paths_in_use()
        moved, deleted = tidy_scratch(in_use)
        if moved >= GB / 100:
            done.append(f'moved {gb(moved)} of temporary files of closed sessions from memory to {shelf()}')
        if deleted >= GB / 100:
            done.append(f'deleted {gb(deleted)} of old temporary files of closed sessions')
        for common, folder in known_repositories(event.get('cwd') or '').items():
            if not due(common, 24 * HOUR):
                continue
            try:
                trees, branches = tidy_git(folder, in_use)
            except (OSError, subprocess.SubprocessError) as error:  # the other repositories still get their turn
                limits.log('error', action='tidy', error=repr(error)[:300])
                continue
            for names, one, many in ((trees, 'worktree', 'worktrees'), (branches, 'branch', 'branches')):
                if names:
                    done.append(f"removed {len(names)} merged {one if len(names) == 1 else many} of {folder} "
                                f"({', '.join(names[:5])}{', ...' * (len(names) > 5)})")
                    undo = f' Commits of removed branches are in {limits.LOG}.'
        return f"cleaned up: {'; '.join(done)}.{undo} No action is needed." if done else None


def review(event):
    """Ask for a review of the log every AGENT_LIMITS_REVIEW_DAYS days, if the user set that.

    Asks once a day until report.py has been run, and only where someone is there to read it.
    Someone who did not set it hears once, ever, that they can start a review themselves.
    """
    setting = os.environ.get('AGENT_LIMITS_REVIEW_DAYS')
    invited = os.path.join(limits.DATA, 'invited')
    try:
        days = float(setting or 7)
    except ValueError:
        return None
    if days <= 0 or os.environ.get('CLAUDE_CODE_ENTRYPOINT') != 'cli' or (not setting and os.path.exists(invited)):
        return None
    if not os.path.exists(limits.REVIEWED):  # the first period starts now
        os.makedirs(limits.DATA, exist_ok=True)
        with open(limits.REVIEWED, 'w'):
            return None
    if age(limits.REVIEWED) < days * 24 * HOUR:
        return None
    commands = 0
    for path in (limits.LOG + '.1', limits.LOG):
        with contextlib.suppress(OSError), open(path) as f:
            commands += sum('"event": "command"' in line for line in f)
    if commands < REVIEW_COMMANDS or not due('review', 24 * HOUR):
        return None
    limits.log('review', invited=not setting)
    if not setting:
        with open(invited, 'w'):
            pass
        return ('this plugin has now recorded enough on this machine to see what it could do better. At the end of the '
                'current task, tell the user once, in a sentence or two: /agent-resource-limits:improve has Claude look '
                'for improvements and, if they like, send them to the project as a pull request. Do not start it yourself.')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return (f'the user turned on a review of this plugin every {days:g} days (AGENT_LIMITS_REVIEW_DAYS), and it is due. '
            f'Have one background subagent do steps 1 to 4 of {root}/skills/improve/SKILL.md, where '
            f'${{CLAUDE_PLUGIN_ROOT}} is {root}. It must change nothing. Carry on with the current task meanwhile, and '
            'at the end of it tell the user the result in a few sentences. If they agree to a change, go on with step 5.')


def show(folder):
    in_use = paths_in_use()
    print('TEMPORARY FILES OF CLOSED SESSIONS')
    for root in temp_roots():
        if os.path.isdir(root):
            print(f"  {root} is {'in RAM' if in_ram(root) else 'on disk'}")
    if open_sessions() is None:
        print('  Not touched: a Claude process is running that has no session record')
    for path, size, idle, why in sorted(closed_scratch(in_use), key=lambda x: -x[1]):
        if size >= GB / 100:
            print(f"  {gb(size):>8}  idle {idle / HOUR:4.0f}h  {'stays: ' + why if why else 'moves to disk' if in_ram(path) else 'will be deleted'}  {path}")

    place = shelf()
    if place and os.listdir(place):
        print(f"  {gb(measure(place)[0]):>8}  already moved to {place}, each deleted after {SCRATCH_KEEP // 86400} days")

    print('\nLEFT RUNNING')
    tree = limits.processes()
    groups = {}
    for pid in tree:
        with contextlib.suppress(OSError):
            group = limits.cgroup_of(pid)
            if limits.covered(group):
                groups.setdefault(group, []).append(pid)
    for group, pids in groups.items():
        session = next((p for p in sorted(pids) if tree[p][1] == 'claude'), 0)
        for p in left_running(group, session):
            print(f"  {describe(p)}, started by {f'open session {session}' if session else 'a closed session'}")

    for p in stray_browsers():
        print(f'  {describe(p)}, a headless browser that nothing is waiting for')

    if repository(folder)[0]:
        print(f'\nWORKTREES OF {folder} UNTOUCHED FOR A WEEK')
        for tree, done, why in old_worktrees(folder, in_use):
            print(f"  {'merged    ' if done else 'not merged'}  {tree['branch'] or 'no branch':40}  "
                  f"{why or 'clean'}  {tree['worktree']}")


def main():
    if not sys.platform.startswith('linux'):
        return
    if sys.argv[1:2] != ['tidy']:
        show(os.getcwd())
        return
    if os.environ.get('AGENT_LIMITS_OFF') == '1':
        return
    try:
        event = json.load(sys.stdin)
        text = tidy(event)
        if text:
            limits.tell_claude(event, f'{limits.NAME} {text}')
    except Exception as error:
        limits.log('error', action='tidy', error=repr(error))


if __name__ == '__main__':
    main()
