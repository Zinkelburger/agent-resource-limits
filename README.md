# agent-resource-limits

Run a dozen Claude Code sessions without losing your desktop.

agent-resource-limits is a Claude Code plugin for Linux. Your apps get the CPU first, and all your agents share what is left.

```
/plugin marketplace add Zinkelburger/agent-resource-limits
/plugin install agent-resource-limits@agent-resource-limits
```

Run `/reload-plugins` or start a new session. Sessions that are already open are covered too, from the next shell command in any session that has the plugin loaded. `/agent-resource-limits:status` shows whether it is working.

## The problem

Linux shares the CPU between groups of processes, and every terminal tab is its own group. Ten agents in ten tabs count as ten apps, and your browser counts as one.

Asking agents to use `nice` does not help, because `nice` only ranks processes inside one tab. When a desktop app and five tabs of agents competed for the same 4 cores, the app got this much of the CPU it asked for:

| Setup | App got |
|---|---|
| Agents in separate tabs | 13% |
| The same, with every agent at `nice 19` | 12% |
| All agents in one lowest-weight group | 92–97% |

Then on a real 22-core laptop with 17 open sessions, before (3 runs) and after (7 runs) installing:

| Test app | Before | After |
|---|---|---|
| Frames more than 8 ms late | 6–80% | 0–2% |
| Share of 4 cores it got when busy | 24–55% | 81–92% |

This is one machine, and the load varied: 77 to 159 threads wanted CPU in the runs before, and 38 to 80 in the runs after.

## What it does

1. **Desktop first.** Every Claude Code session moves into one systemd group with the lowest CPU weight. Agents still use every core that your apps leave idle.
2. **One memory cap.** All sessions together can use 75% of RAM. Past that, the kernel kills a process inside the group, usually the biggest one, and not your browser.
3. **Heavy commands take turns.** A build or test run waits until fewer threads are running than you have cores, then starts. It never waits longer than it usually runs, or 4 minutes. Background jobs that have been going for longer than that do not hold it up. agent-resource-limits learns which commands are heavy from how long they took and how much CPU they used, so it covers your own scripts too. Commands like `git` and `ls` never wait.
4. **Fewer false alarms.** When a command fails on an overloaded machine, Claude is told so, and can rerun it before it starts fixing a timeout that is not a bug.

5. **Claude hears about its own mess.** On many Linux systems `/tmp` is in RAM, so big temporary files slow down everything. Claude is told when its session keeps too much there, holds a lot of memory, or left a program running after the command that started it was over, such as a model that still holds video memory. It is also told when its model and another session's are competing for the GPU.
6. **Old files leave memory.** When a session is closed and its temporary files are untouched for 6 hours, they move to `/var/tmp/claude-<uid>/closed` on disk, and are deleted there after 14 days.
7. **Lost browsers are closed.** Agents often leave headless Chromes behind. One is closed when the program that started it is gone, its profile is in a temporary folder, and for about an hour nothing was connected to it and it did no work.
8. **Finished branches go.** Once a day, in every repository you used Claude Code in, it removes branches and worktrees that an agent made, that are merged into your main branch, and that nobody touched for a week.

The cleanup runs inside Claude Code's hooks, at most once an hour and only while you use Claude Code. There is no background service to install.

It is plain Python with no dependencies, and makes no network requests. If anything in it fails, your command runs as normal.

## What it will not remove

- Files of a session that is open, or that any program is using. If it cannot tell which sessions are open, it moves nothing.
- Programs, other than those headless browsers. It tells Claude about them and does not stop them.
- Branches that are not merged, and branches with names that agents do not use. It only looks at `claude/`, `codex/`, `cursor/`, `agent-`, `worktree-` and similar.
- Worktrees with uncommitted changes, that are locked, or with an ignored file such as `.env` that differs from the one in your main checkout. Ignored folders such as `node_modules` do go.

`/agent-resource-limits:clean` lists all of these, so you can decide. To get a removed branch back, find its commit in the log and run `git branch <name> <commit>`.

## Keep Claude's temporary files out of RAM

If `findmnt /tmp` says `tmpfs`, you can avoid most of the problem. Add this to `~/.claude/settings.json`, for new sessions:

```json
"env": { "CLAUDE_CODE_TMPDIR": "/var/tmp" }
```

A plugin cannot set this for you.

## Requirements

- Linux with systemd and cgroup v2, or Windows through WSL 2 with systemd turned on
- Python 3.9 or later

Tested on Fedora 44 and Ubuntu 24.04. On Ubuntu 22.04, systemd does not let a normal user set CPU priority, so only the queue and the overload notes work there. On macOS and native Windows it does nothing.

## Good to know

- **Agents are slower while your apps are busy.** That is the point, but a game or a long build of your own will slow them down a lot.
- **The GPU is not limited.** A model may use all of it when nothing else does. When an app needs it too, sharing is up to your graphics driver. On the one laptop measured (AMD Radeon 890M), apps went first: a test app that needs nearly the whole GPU drew a frame in 16.0 ms alone and in 14.9 ms beside an 8B model running flat out. Other GPUs may do worse. With NVIDIA's own driver, Claude is not told about the GPU, because the driver does not say which program uses it.
- **Containers are not covered.** Docker and Podman run them outside the session.
- **Commands started with `systemd-run` are not covered**, since they choose their own group. Chrome does this too, headless or not. `/agent-resource-limits:clean` lists headless browsers that were left behind, before they are closed.
- **Every shell command starts Python twice**, once before and once after it. Each start takes about 20 ms of CPU.

## Settings

Set these in the environment that starts `claude`.

| Variable | Effect |
|---|---|
| `AGENT_LIMITS_OFF=1` | Leaves this session alone |
| `AGENT_LIMITS_MAX_WAIT=60` | Longest wait for a turn, in seconds (default 240) |
| `AGENT_LIMITS_NO_CLEANUP=1` | Moves and deletes nothing. Claude is still told about its own mess |
| `AGENT_LIMITS_REVIEW_DAYS=7` | Every 7 days, Claude reviews the log in the background and tells you what it would improve (default: never). `0` also turns off the one-time hint that you can run a review |
| `AGENT_LIMITS_DISK=/path` | Where old temporary files go (default `/var/tmp`) |

## Log

What it did is recorded in `~/.claude/plugins/data/agent-resource-limits-agent-resource-limits/events.jsonl`: which programs ran, for how long, how long they waited, and how busy the machine was. It also lists what was moved or removed. It holds program names and not full commands, stays under 10 MB, and never leaves your machine.

- `/agent-resource-limits:improve` has Claude read the log and suggest changes to the plugin. To have that happen by itself, set `AGENT_LIMITS_REVIEW_DAYS`. It changes nothing without asking you.

## Send in what you find

If a review turns up a fix, Claude offers to open a pull request here. You see the diff and the text first, and nothing is sent unless you say yes. The log itself stays on your machine. All measurements so far come from one laptop, so results from other machines are especially welcome.
- `python3 scripts/report.py 7` prints a summary of the last 7 days.

## Remove it

`/plugin uninstall agent-resource-limits@agent-resource-limits`. This also deletes the log, unless you add `--keep-data` to `claude plugin uninstall`. Open sessions stay in the group until you close them, and the group is gone after a reboot.

## Optional extra: no waiting on `rm` prompts

Claude Code stops to ask about a risky `rm` even in bypass permissions mode. [`extras/no-rm-prompts`](extras/no-rm-prompts/) is a separate hook that answers "no" at once and tells Claude what to do instead. Installing the plugin does not turn it on; its README has the two steps.

## Similar tools

[loadguard](https://github.com/Getty/loadguard) limits each session separately and refuses heavy commands when memory is short. [heavy-queue](https://github.com/Prains/heavy-queue) and [agent-traffic](https://github.com/goldyndevs/agent-traffic) queue builds and also work on macOS.

## Development

`python3 tests/test_resource_limits.py` and `python3 tests/test_housekeeping.py` run the tests, including live ones in a temporary systemd group.

Not affiliated with Anthropic. MIT licence.
