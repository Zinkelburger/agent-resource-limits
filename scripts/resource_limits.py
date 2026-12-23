#!/usr/bin/env python3
"""agent-resource-limits: keep parallel Claude Code sessions from taking over a Linux desktop.

Four things, all driven by Claude Code hooks:

1. Every session moves into one systemd slice with the lowest CPU weight and
   one memory cap. Desktop apps go first; agents share what is left.
2. A heavy command waits until the machine has a free core. Heavy is learned
   from how long a command took before and how much CPU it used.
3. When a command fails while the machine is overloaded, Claude is told so,
   and can rerun it before treating a timeout as a bug.
4. Once a minute at most, housekeeping.py looks at what the session itself holds:
   files in a RAM-backed /tmp, memory, programs left running. Once an hour it
   cleans up after sessions that are closed.

Every failure in here is ignored on purpose: a broken helper must never stop
a command. This file writes only to the plugin's data directory and
$XDG_RUNTIME_DIR, which is empty again after a reboot.
"""
import contextlib
import fcntl
import json
import os
import re
import subprocess
import sys
import time

# No dashes: systemd reads them as nesting, and the outer slice would keep normal priority.
SLICE = os.environ.get('AGENT_LIMITS_SLICE', 'agentlimits.slice')
PROCESS = os.environ.get('AGENT_LIMITS_PROCESS', 'claude' if SLICE == 'agentlimits.slice' else '')
RUNTIME = os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'
RUN = os.path.join(RUNTIME, SLICE.removesuffix('.slice'))
NAME = 'agent-resource-limits'


def data_folder():
    """Hooks are told where it is; from a terminal, look where Claude Code keeps it."""
    config = os.environ.get('CLAUDE_CONFIG_DIR') or os.path.expanduser('~/.claude')
    installed = os.path.join(config, 'plugins/data', f'{NAME}-{NAME}')
    return os.environ.get('CLAUDE_PLUGIN_DATA') or (
        installed if os.path.isdir(installed) else os.path.expanduser(f'~/.local/state/{NAME}'))


DATA = data_folder()
LOG = os.path.join(DATA, 'events.jsonl')
REVIEWED = os.path.join(DATA, 'reviewed')  # its time is when report.py last ran
LOG_LIMIT = 5_000_000  # bytes; one older file of the same size is kept
CORES = len(os.sched_getaffinity(0)) if hasattr(os, 'sched_getaffinity') else os.cpu_count() or 1
MEMORY_SHARE = 0.75  # of RAM, for all sessions together
SLOW_SECONDS = 10    # a command this long, that also uses CPU, is worth queueing
SETTLE_SECONDS = 4   # time for a started command to show up as load
MIN_FREE_MEMORY = 0.10
KEEP = 7             # past runs remembered per command
LONGEST_WAIT = 240   # seconds for a turn, and less for a command that is usually over sooner
SHORTEST_WAIT = 10
FIRST_WAIT = 60      # for a command that has not run before
LOOK_EVERY = 60      # seconds between looks at what a session holds
PATIENCE = 30        # seconds to give systemd, which can take over 10 on a loaded machine


# --- what a shell command runs ----------------------------------------------

LIGHT = frozenset('''
    cd ls cat head tail grep egrep rg ugrep sed awk find fd echo printf wc sort uniq cut tr diff
    cmp stat file which type pwd date sleep true false test [ [[ : export set shopt source . read
    mkdir rmdir cp mv rm ln touch chmod tee jq git gh ssh scp rsync curl wget ps pgrep pkill kill
    killall free df du uptime id systemctl journalctl basename dirname realpath readlink column for
    select case esac function return exit break continue unset trap nl tac fold paste comm seq
    md5sum sha256sum sha1sum xxd od strings lsof ss uname hostname man claude wait local declare
    disown jobs fg bg tput clear sqlite3 mktemp yes'''.split())
PREFIX = frozenset('''do then else elif if while until ! time nohup exec setsid command env sudo
    xargs stdbuf nice ionice timeout taskset fi done { }'''.split())
PREFIX_ARGS = {'nice': {'-n'}, 'ionice': {'-c', '-n'}, 'timeout': {'-s', '-k'}, 'taskset': set(),
               'xargs': {'-n', '-P', '-I', '-L', '-d'}, 'env': {'-u'}, 'stdbuf': set()}
# Programs whose first argument says what actually runs.
RUNNERS = frozenset('''python python2 python3 node bash sh zsh ruby perl npx npm pnpm yarn bun bunx
    uv uvx cargo mix flutter dart make go docker podman gradle mvn'''.split())
HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1([^\n]*)(?:\n.*?)??(?:\n[ \t]*\2(?=\n|$|\))|\Z)", re.S)
QUOTED = re.compile(r"\\\n|\\.|'[^']*'|\"(?:\\.|[^\"\\])*\"|(?<![\w$&{(])#[^\n]*", re.S)
SPLIT = re.compile(r'\|\|?|&&|[;\n]|&(?![>\d])|(?<!\$)\(|\$\(|\)|`')
# Assumed heavy until there is history to judge by.
KNOWN_HEAVY = re.compile(
    r'^((npm|pnpm|yarn|bun) (test|ci|run (test|build|check|lint|typecheck))'
    r'|((npx|bunx) )?(vitest|jest|playwright|tsc|eslint|webpack)|pytest|tox|ninja|bazel|gradlew?|mvnw?'
    r'|xcodebuild|ffmpeg|ctest|cmake|make|cargo (build|test|check|clippy|nextest|bench|run)'
    r'|go (build|test|vet)|mix (test|compile|dialyzer)|(flutter|dart) (test|build|analyze|run)'
    r'|(docker|podman) build|python3? (pytest|unittest))\b')


def _plain(match):
    text = match[0]
    if text[0] == '\\':
        return ' ' if text[1:] == '\n' else '_'
    if text[0] == '#':
        return ''
    inner = text[1:-1]
    if re.fullmatch(r'[\w./$@{}~:+=-]+', inner):
        return inner
    return '\0' if not inner or re.search(r'\s', inner) else re.sub(r'[^\w./-]', '_', inner)


def programs(command):
    """Names of the programs in a shell command that are not known to be cheap."""
    command = HEREDOC.sub(lambda m: m[3] + '\n', command[:50000])
    command = QUOTED.sub(_plain, command)
    variables, found = {}, set()

    def expand(word):
        return re.sub(r'\$\{?(\w+)\}?', lambda m: variables.get(m[1], m[0]), word)

    for part in SPLIT.split(command):
        words = re.sub(r'\d*[<>]+&?\s*\S*', '', part).split()
        i, prefix = 0, None
        while i < len(words):
            word = words[i]
            assign = re.fullmatch(r'([A-Za-z_]\w*)=(.*)', word, re.S)
            if assign:
                variables[assign[1]] = expand(assign[2])
                i += 1
            elif word in PREFIX:
                prefix = word
                i += 1
            elif prefix in PREFIX_ARGS and word.startswith('-'):
                i += 2 if word in PREFIX_ARGS[prefix] else 1
            elif prefix in ('timeout', 'taskset') and re.fullmatch(r'[\d.,a-fx-]+[smhd]?', word):
                prefix = None
                i += 1
            else:
                break
        words = words[i:]
        if not words:
            continue
        name = expand(words[0]).rsplit('/', 1)[-1]
        if not re.fullmatch(r'[A-Za-z_$][\w.+$-]*', name) or name in LIGHT:
            continue
        if name in RUNNERS or name.startswith('python3.'):
            args = [expand(w).rsplit('/', 1)[-1] for w in words[1:] if '\0' not in w and w[0] != '-']
            name = ' '.join([name, *args[:2 if args[:1] in (['run'], ['exec']) else 1]])
        found.add(name[:80])
    return sorted(found)


# --- what past runs say -----------------------------------------------------

def load_json(path, default):
    try:
        with open(path) as f:
            value = json.load(f)
        return value if isinstance(value, type(default)) else default
    except (OSError, ValueError):
        return default


def save_json(path, value):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = f'{path}.{os.getpid()}'
    with open(temporary, 'w') as f:
        json.dump(value, f)
    os.replace(temporary, path)


def log(event, **fields):
    """One line per event. Program names only: a full command can hold a password."""
    with contextlib.suppress(OSError):
        os.makedirs(DATA, exist_ok=True)
        with contextlib.suppress(FileNotFoundError):
            if os.path.getsize(LOG) > LOG_LIMIT:
                os.replace(LOG, LOG + '.1')
        line = json.dumps({'time': time.strftime('%FT%T%z'), 'event': event, **fields}) + '\n'
        with open(LOG, 'a') as f:
            f.write(line)


def history_path():
    return os.path.join(DATA, 'history.json')


def is_heavy(name, history):
    """Runs are [seconds, cores]. Cores uses the maximum: a starved run looks idle."""
    runs = history.get(name) or []
    if len(runs) < 2:
        return bool(KNOWN_HEAVY.match(name)) or any(s >= 60 and c >= 0.5 for s, c in runs)
    return (sorted(s for s, _ in runs)[len(runs) // 2] >= SLOW_SECONDS
            and max(c for _, c in runs) >= 0.5)


def worth_waiting(names, history):
    """Seconds: a command never waits longer than it usually runs."""
    usual = [sorted(s for s, _ in history[n])[len(history[n]) // 2] if history.get(n) else FIRST_WAIT
             for n in names if is_heavy(n, history)]
    return min(LONGEST_WAIT, max([SHORTEST_WAIT, *usual]))


def remember(names, seconds, cores):
    os.makedirs(DATA, exist_ok=True)
    with open(os.path.join(DATA, 'lock'), 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        history = load_json(history_path(), {})
        for name in names:
            runs = history.pop(name, [])  # re-inserted last, so the oldest name is first
            history[name] = (runs + [[round(seconds, 1), round(cores, 2)]])[-KEEP:]
        while len(history) > 500:
            del history[next(iter(history))]
        save_json(history_path(), history)


# --- how busy the machine is ------------------------------------------------

def running_threads():
    """Threads running or waiting for a core right now, without this one."""
    with open('/proc/loadavg') as f:
        return max(0, int(f.read().split()[3].split('/')[0]) - 1)


def steady_cpu():
    """pid -> CPU seconds, for what a waiting command cannot outwait.

    That is anything older than the longest wait, and anything that was given a low
    priority because it is meant to run in the background.
    """
    tick, found = os.sysconf('SC_CLK_TCK'), {}
    with open('/proc/uptime') as f:
        latest = float(f.read().split()[0]) - LONGEST_WAIT
    for entry in os.listdir('/proc'):
        if entry.isdigit():
            with contextlib.suppress(OSError, ValueError):
                with open(f'/proc/{entry}/stat') as f:
                    text = f.read()
                fields = text[text.rindex(')') + 2:].split()
                if int(fields[16]) >= 10 or int(fields[19]) / tick < latest:
                    found[entry] = (int(fields[11]) + int(fields[12])) / tick
    return found


def sample_running(seconds=1.0):
    """(threads that want a core, how many of those belong to steady background work)"""
    samples, before, started = [], steady_cpu(), time.monotonic()
    for _ in range(8):
        samples.append(running_threads())
        time.sleep(seconds / 8)
    after, passed = steady_cpu(), time.monotonic() - started
    steady = sum(max(0, after[pid] - before[pid]) for pid in after.keys() & before.keys()) / passed
    threads = sorted(samples)[4]
    return threads, min(threads, int(steady))


def memory():
    with open('/proc/meminfo') as f:
        return {line.split(':')[0]: int(line.split()[1]) * 1024 for line in f}


def pressure(path):
    """Percent of the last minute in which something in a cgroup waited for a core."""
    with contextlib.suppress(OSError, ValueError, IndexError):
        with open(f'/sys/fs/cgroup{path}/cpu.pressure') as f:
            return float(f.readline().split()[2].split('=')[1])
    return None


def machine():
    """How busy things are now. `desktop` is the number this plugin exists to keep low."""
    m, state = memory(), {'threads': running_threads()}
    state['free_gb'] = round(m['MemAvailable'] / 2**30, 1)
    with contextlib.suppress(OSError):
        path = cgroup_of(os.getpid())
        if covered(path):
            top = path.split(f'/{SLICE}/')[0]
            state.update(desktop=pressure(f'{top}/app.slice'), agents=pressure(f'{top}/{SLICE}'))
    return state


def shortage():
    """Why a heavy command should not start now, or None."""
    m = memory()
    if m['MemAvailable'] < MIN_FREE_MEMORY * m['MemTotal']:
        return f"only {m['MemAvailable'] / 2**30:.1f} GB of memory free"
    running, steady = sample_running()
    if running - steady >= CORES:
        return f'{running} threads wanted {CORES} cores'
    return None


def wait_for_room(limit):
    """Take turns: one heavy command starts at a time, once there is room."""
    os.makedirs(RUN, exist_ok=True)
    started = time.monotonic()
    reason = 'other heavy commands were waiting first'

    def waited():
        return time.monotonic() - started

    with open(os.path.join(RUN, 'gate'), 'a+') as gate:
        while True:
            try:
                fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if waited() >= limit:
                    return waited(), reason
                time.sleep(0.25)
        while True:
            gate.seek(0)
            last = float(gate.read() or 0)
            settling = SETTLE_SECONDS - (time.time() - last)
            if 0 < settling <= SETTLE_SECONDS and waited() < limit:
                time.sleep(min(settling, 1))
                continue
            why = shortage()
            if why is None or waited() >= limit:
                break
            reason = why
            time.sleep(1)
        gate.truncate(0)
        gate.write(str(time.time()))
    return waited(), reason


# --- the shared slice -------------------------------------------------------

def systemctl(*args):
    return subprocess.run(['systemctl', '--user', *args], check=True, timeout=PATIENCE,
                          capture_output=True, text=True).stdout


def cgroup_of(pid):
    with open(f'/proc/{pid}/cgroup') as f:
        for line in f:
            if line.startswith('0::'):
                return line[3:].strip()
    raise OSError('cgroup v2 is not in use')


def covered(cgroup):
    return f'/{SLICE}/' in cgroup


def processes():
    """pid -> (parent, name)"""
    table = {}
    for entry in os.listdir('/proc'):
        if entry.isdigit():
            with contextlib.suppress(OSError, ValueError):
                with open(f'/proc/{entry}/stat') as f:
                    text = f.read()
                end = text.rindex(')')
                table[int(entry)] = (int(text[end + 2:].split()[1]), text[text.index('(') + 1:end])
    return table


def session_process(table):
    """The Claude Code process that started this hook."""
    pid = os.getppid()
    while pid in table and table[pid][1] in ('sh', 'bash', 'dash', 'zsh', 'env'):
        pid = table[pid][0]
    return pid if pid > 1 and pid in table else None


def prepare_slice():
    """Create the slice and check its limits before anything moves into it."""
    m = memory()
    cap = int(m['MemTotal'] * MEMORY_SHARE) // 4096 * 4096
    # Without ManagedOOM=auto, systemd-oomd kills a whole session; the kernel kills one command.
    config = (f"[Slice]\nCPUWeight=1\nMemoryMax={cap}\nMemorySwapMax={m['SwapTotal'] // 2}\n"
              'ManagedOOMMemoryPressure=auto\nManagedOOMSwap=auto\n')
    # A file rather than set-property: the name sorts last, so it also beats
    # defaults that the user or the distribution set for every slice.
    path = os.path.join(RUNTIME, 'systemd/user', SLICE + '.d', 'zz-agent-limits.conf')
    current = ''
    with contextlib.suppress(OSError), open(path) as f:
        current = f.read()
    if current != config:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as f:
            f.write(config)
        systemctl('daemon-reload')
    systemctl('start', SLICE)
    root = '/sys/fs/cgroup' + systemctl('show', '-P', 'ControlGroup', SLICE).strip()
    if not os.path.exists(root + '/cpu.weight'):
        raise RuntimeError('systemd here does not let a user set CPU priority (Ubuntu 22.04 is one such system)')
    with open(root + '/cpu.weight') as weight, open(root + '/memory.max') as top:
        if (weight.read().strip(), top.read().strip()) != ('1', str(cap)):
            raise RuntimeError(f'{SLICE} did not accept its limits')


def environment(pid):
    with open(f'/proc/{pid}/environ', 'rb') as f:
        return f.read().split(b'\0')


def family(session, home):
    """What the session started and is still in its old cgroup.

    Anything in another cgroup was put there on purpose. A background job whose
    parent has exited is recognised by the variable Claude Code sets for commands.
    """
    tree, found = processes(), []
    for pid in tree:
        with contextlib.suppress(OSError):
            if cgroup_of(pid) != home:
                continue
            chain, at = [], pid
            while at in tree:
                chain.append(at)
                at = tree[at][0]
            orphan = not any(tree[p][1] == 'claude' for p in chain) and b'CLAUDECODE=1' in environment(pid)
            if session in chain or orphan:
                found.append(pid)
    return found


def move(session):
    home = cgroup_of(session)
    scope = f'agentlimits-{session}-{int(time.time())}.scope'
    subprocess.run(
        ['busctl', '--user', 'call', 'org.freedesktop.systemd1', '/org/freedesktop/systemd1',
         'org.freedesktop.systemd1.Manager', 'StartTransientUnit', 'ssa(sv)a(sa(sv))', scope, 'fail',
         '6', 'Description', 's', 'Claude Code session (agent-resource-limits)', 'PIDs', 'au', '1', str(session),
         'Slice', 's', SLICE, 'CollectMode', 's', 'inactive-or-failed', 'OOMPolicy', 's', 'continue',
         'CPUWeight', 't', '100', '0'],
        check=True, timeout=PATIENCE, capture_output=True)
    # Giving up early would leave the children behind for good, since by the next
    # try the session itself is in the slice.
    deadline = time.monotonic() + PATIENCE
    while not covered(cgroup_of(session)):
        if time.monotonic() > deadline:
            return
        time.sleep(0.05)
    # One at a time, since systemd refuses a whole list when one process in it has
    # exited. Again until nothing is left: a child can start another meanwhile.
    target = '/sys/fs/cgroup' + cgroup_of(session) + '/cgroup.procs'
    for _ in range(5):
        left = family(session, home)
        if not left:
            break
        for pid in left:
            with contextlib.suppress(OSError), open(target, 'w') as f:
                f.write(str(pid))


def opted_out(pid):
    with contextlib.suppress(OSError):
        return b'AGENT_LIMITS_OFF=1' in environment(pid)
    return True  # not ours to look at, or already gone


def join_slice():
    """Move this session in, and every other open one, so that none is left racing the rest."""
    session = session_process(processes())
    if session is None or covered(cgroup_of(session)):
        return
    failed = os.path.join(RUN, 'unsupported')
    with contextlib.suppress(OSError):
        if time.time() - os.path.getmtime(failed) < 600:  # do not slow every command down
            return
    os.makedirs(RUN, exist_ok=True)
    with open(os.path.join(RUN, 'join'), 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            prepare_slice()
            with contextlib.suppress(FileNotFoundError):
                os.remove(failed)
        except Exception as error:
            with open(failed, 'w') as f:
                f.write(repr(error))
            raise
        others = [pid for pid, (_, name) in processes().items() if PROCESS and name == PROCESS]
        for pid in [session, *sorted(others)]:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                if not covered(cgroup_of(pid)) and not opted_out(pid):
                    move(pid)
                    log('joined', pid=pid, ok=covered(cgroup_of(pid)))


def cpu_seconds():
    """CPU used so far by this session, or None outside the slice."""
    with contextlib.suppress(OSError, ValueError):
        path = cgroup_of(os.getpid())
        if covered(path):
            with open(f'/sys/fs/cgroup{path}/cpu.stat') as f:
                return int(f.readline().split()[1]) / 1e6
    return None


# --- hooks ------------------------------------------------------------------

def tell_claude(event, text):
    print(json.dumps({'hookSpecificOutput': {
        'hookEventName': event['hook_event_name'], 'additionalContext': text}}))


def note_path(event):
    return os.path.join(RUN, 'runs', re.sub(r'\W', '_', str(event.get('tool_use_id')))[:80])


def about(event, names):
    """What an agent needs to find the full command in the session's transcript."""
    return {'id': event.get('tool_use_id'), 'session': event.get('session_id'),
            'project': os.path.basename(event.get('cwd') or ''), 'programs': names[:10]}


def before(event):
    with contextlib.suppress(Exception):
        join_slice()  # covers sessions that were open when the plugin was installed
    names = programs(event['tool_input'].get('command') or '')
    if not names:
        return
    history = load_json(history_path(), {})
    waited, reason = 0.0, None
    heavy = any(is_heavy(n, history) for n in names)
    if heavy:
        # Logged first: a turn with no command after it was cancelled while it waited.
        log('turn', **about(event, names))
        try:
            most = min(540.0, float(os.environ.get('AGENT_LIMITS_MAX_WAIT', '')))
        except ValueError:
            most = LONGEST_WAIT
        waited, reason = wait_for_room(min(most, worth_waiting(names, history)))
        if waited >= 20:
            tell_claude(event, f'{NAME}: this command waited {waited:.0f}s for its turn because {reason}. '
                               'Other Claude Code sessions share this machine; the wait is not part of its run time.')
    note = {'cpu': cpu_seconds(), 'heavy': heavy, 'start': machine()}
    if waited >= 1:
        note.update(waited=round(waited, 1), reason=reason)
    save_json(note_path(event), note)


def look_around(event):
    """Not after a failure: that hook is not in the background, and Claude waits for it."""
    path = os.path.join(RUN, 'looked', re.sub(r'\W', '_', str(event.get('session_id')))[:80])
    with contextlib.suppress(OSError):
        if time.time() - os.path.getmtime(path) < LOOK_EVERY:
            return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w'):
        pass
    sys.dont_write_bytecode = True
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import housekeeping
    found = []
    for look in (housekeeping.notes, lambda e: [housekeeping.tidy(e)], lambda e: [housekeeping.review(e)]):
        try:
            found += filter(None, look(event))
        except Exception as error:
            log('error', action='look', error=repr(error))
    if found:
        tell_claude(event, f'{NAME}: ' + ' Also, '.join(found))


def after(event):
    note = load_json(note_path(event), {})
    with contextlib.suppress(OSError):
        os.remove(note_path(event))
    seconds = (event.get('duration_ms') or 0) / 1000
    names = programs(event['tool_input'].get('command') or '')
    failed = event['hook_event_name'] == 'PostToolUseFailure'
    response = event.get('tool_response')
    background = bool(event['tool_input'].get('run_in_background') or (
        isinstance(response, dict) and response.get('backgroundTaskId')))
    if not names and seconds < SLOW_SECONDS:
        return
    used, end = cpu_seconds(), machine()
    cores = None
    if seconds and used is not None and note.get('cpu') is not None:
        cores = round(max(0, used - note['cpu']) / seconds, 2)
    threads = max(note.get('start', {}).get('threads', 0), end['threads'])
    warn = bool(names and note) and failed and not background and not event.get('is_interrupt') \
        and seconds >= 5 and threads >= 1.5 * CORES
    if warn:
        tell_claude(event, f'{NAME}: the machine was overloaded while this ran ({threads} threads wanted {CORES} '
                           'cores). If it failed on a timeout or a timing check, rerun that part alone before '
                           'treating it as a bug.')
    note.pop('cpu', None)
    log('command', **about(event, names), **note, seconds=round(seconds, 1), cores=cores, failed=failed,
        background=background, warned=warn, end=end)
    if names and cores is not None and not background and not event.get('is_interrupt'):
        remember(names, seconds, cores)


def status():
    def line(label, text):
        print(f'{label:<10}{text}')

    try:
        root = '/sys/fs/cgroup' + systemctl('show', '-P', 'ControlGroup', SLICE).strip()
        scopes = [d for d in os.listdir(root) if d.endswith('.scope')]
        with open(root + '/memory.current') as now, open(root + '/memory.max') as top, \
                open(root + '/cpu.weight') as weight:
            used, cap, low = int(now.read()), top.read().strip(), weight.read().strip() == '1'
        limit = 'no cap (problem)' if cap == 'max' else f'{int(cap) / 2**30:.0f} GB'
        line('group', f'{len(scopes)} sessions, {used / 2**30:.1f} GB of {limit}, '
                      + ('desktop goes first' if low else 'normal CPU priority (problem)'))
    except (OSError, subprocess.SubprocessError, ValueError):
        line('group', 'no session has joined yet')
    with contextlib.suppress(OSError), open(os.path.join(RUN, 'unsupported')) as f:
        line('problem', f'this system refused the shared group: {f.read()}')
    outside = 0
    for pid, (_, name) in processes().items():
        with contextlib.suppress(OSError):
            outside += name == 'claude' and not covered(cgroup_of(pid))
    if outside:
        line('outside', f'{outside} Claude Code processes are not in the group (problem unless AGENT_LIMITS_OFF=1)')
    m = memory()
    line('machine', f"{sample_running()[0]} threads want {CORES} cores, "
                    f"{m['MemAvailable'] / 2**30:.0f} GB of memory free")
    history = load_json(history_path(), {})
    heavy = [n for n in history if is_heavy(n, history)]
    line('log', LOG)
    line('learned', f'{len(history)} commands, {len(heavy)} heavy' + (': ' + ', '.join(heavy[-8:]) if heavy else ''))


def main():
    action = sys.argv[1] if len(sys.argv) > 1 else 'status'
    if not sys.platform.startswith('linux'):
        if action == 'status':
            print('agent-resource-limits only works on Linux, and on Windows through WSL 2. It is doing nothing here.')
        return
    if action == 'status':
        status()
        return
    if os.environ.get('AGENT_LIMITS_OFF') == '1':
        return
    try:
        event = json.load(sys.stdin)
        {'session': lambda e: join_slice(), 'before': before, 'after': after}[action](event)
        if action == 'after' and event['hook_event_name'] == 'PostToolUse':
            look_around(event)  # last, since cleaning up can take a while
    except Exception as error:  # never stand in the way of a command
        log('error', action=action, error=repr(error))


if __name__ == '__main__':
    main()
