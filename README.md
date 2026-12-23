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
3. **Heavy commands take turns.** A build or test run waits until fewer threads are running than you have cores, for up to 4 minutes, then starts anyway. agent-resource-limits learns which commands are heavy from how long they took and how much CPU they used, so it covers your own scripts too. Commands like `git` and `ls` never wait.
4. **Fewer false alarms.** When a command fails on an overloaded machine, Claude is told so, and can rerun it before it starts fixing a timeout that is not a bug.

It is one Python file with no dependencies, and makes no network requests. If anything in it fails, your command runs as normal.

## Requirements

- Linux with systemd and cgroup v2, or Windows through WSL 2 with systemd turned on
- Python 3.9 or later

Tested on Fedora 44 and Ubuntu 24.04. On Ubuntu 22.04, systemd does not let a normal user set CPU priority, so only the queue and the overload notes work there. On macOS and native Windows it does nothing.

## Good to know

- **Agents are slower while your apps are busy.** That is the point, but a game or a long build of your own will slow them down a lot.
- **Containers are not covered.** Docker and Podman run them outside the session.
- **Commands started with `systemd-run` are not covered**, since they choose their own group.
- **Every shell command starts Python twice**, once before and once after it. Each start takes about 20 ms of CPU.

## Settings

Set these in the environment that starts `claude`.

| Variable | Effect |
|---|---|
| `AGENT_LIMITS_OFF=1` | Leaves this session alone |
| `AGENT_LIMITS_MAX_WAIT=60` | Longest wait for a turn, in seconds (default 240) |

## Log

What it did is recorded in `~/.claude/plugins/data/agent-resource-limits-agent-resource-limits/events.jsonl`: which programs ran, for how long, how long they waited, and how busy the machine was. It holds program names and not full commands, stays under 10 MB, and never leaves your machine.

- `/agent-resource-limits:improve` has Claude read the log and suggest changes to the plugin.
- `python3 scripts/report.py 7` prints a summary of the last 7 days.

## Remove it

`/plugin uninstall agent-resource-limits@agent-resource-limits`. This also deletes the log, unless you add `--keep-data` to `claude plugin uninstall`. Open sessions stay in the group until you close them, and the group is gone after a reboot.

## Optional extra: no waiting on `rm` prompts

Claude Code stops to ask about a risky `rm` even in bypass permissions mode. [`extras/no-rm-prompts`](extras/no-rm-prompts/) is a separate hook that answers "no" at once and tells Claude what to do instead. Installing the plugin does not turn it on; its README has the two steps.

## Similar tools

[loadguard](https://github.com/Getty/loadguard) limits each session separately and refuses heavy commands when memory is short. [heavy-queue](https://github.com/Prains/heavy-queue) and [agent-traffic](https://github.com/goldyndevs/agent-traffic) queue builds and also work on macOS.

## Development

`python3 tests/test_resource_limits.py` runs the tests, including live ones in a temporary systemd group.

Not affiliated with Anthropic. MIT licence.
