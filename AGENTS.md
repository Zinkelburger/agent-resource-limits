# agent-resource-limits

A Claude Code plugin that keeps parallel sessions from freezing a Linux desktop. The README says what it does for a user.

## Where things are

| Path | What |
|---|---|
| `scripts/resource_limits.py` | CPU, memory cap and queue. Hooks call it with `session`, `before` or `after`; `status` is for people |
| `scripts/housekeeping.py` | What agents leave behind: notes to Claude, `tidy` once an hour, `list` for people |
| `scripts/report.py [DAYS]` | Summary of the log. Start here to find what to improve |
| `hooks/hooks.json` | Which hook runs what |
| `tests/test_*.py` | Unit tests, and live ones against systemd |
| `bench/desktop.py` | How smooth a desktop app is right now. Run it before and after a change |
| `bench/replay.py` | Runs past commands from your transcripts through the heavy-command detector |
| `extras/no-rm-prompts/` | Optional hook that answers Claude Code's risky-`rm` prompt with "no". The plugin does not load it |

Data is in `~/.claude/plugins/data/agent-resource-limits-agent-resource-limits/`:

- `events.jsonl`: one line per event. `turn` is a heavy command asking to start, `command` is one that finished, `joined` is a session entering the group, `error` is a failure in the plugin, `told` is a note to Claude about its own mess, `review` asked Claude for the periodic review, `moved` and `removed` are cleanup, with the path or branch and its commit. A `turn` with no `command` for the same `id` was cancelled or is still running.
- `reviewed`: empty; its time is when `report.py` last ran.
- `history.json`: the last 7 runs of each program as `[seconds, cores]`.

In a `command`, `start` and `end` hold the machine's state: `threads` wanting a core, `free_gb`, and `desktop` and `agents`, the percent of the last minute that something in that group waited for CPU. `cores` is measured for the whole session, so commands running side by side inflate each other. The log has program names and not full commands, because commands can hold secrets. Keep it that way.

## Rules

- A failure here must never stop or change a user's command. Errors go to the log.
- `before` runs ahead of every shell command. Keep it to the standard library and fast.
- `resource_limits.py` is compiled again for each command, so cleanup code stays in `housekeeping.py`.
- Delete only what is proven finished. In doubt, list it.
- Decide with measurements. Several obvious ideas turned out wrong; see below.

## Traps already found

- **`nice` does not work across terminal tabs.** Each tab has its own cgroup. A test that seems to show otherwise has probably not turned on the CPU controller: give every test scope `-p CPUWeight=100`.
- **No dashes in the slice name.** systemd reads `a-b.slice` as `b` inside `a`, and `a` has normal priority.
- **Limits go in a file that sorts last (`zz-`).** `set-property` loses to a user's own defaults for all slices after a `daemon-reload`.
- **`CPUWeight=idle` is no better than 1 for apps and has a worse worst case for agents.**
- **A few sessions outside the group starve the ones inside.** That is why the first session brings in all the others.
- **Move processes one at a time.** systemd refuses the whole list if one of them has exited.
- **systemd can take over 10 seconds to move a session on a loaded machine.** Stop waiting early and its children stay outside.
- **A hook that exits with 2 blocks the command**, and Python exits with 2 when its file is missing. So hooks check for the file first.
- **Live tests must run in their own scope (`OWN_SCOPE`).** Without it they once moved, and then killed, real processes of the session that ran them.
- **A scratch folder is named after its session**: the first 8 bytes of the SHA-256 of the session id, modulo 10^12. Checked against 31 real folders in Claude Code 2.1.357. If that changes, nothing matches and nothing is moved.
- **Scratch folders of closed sessions can hold the only copy of something.** Real ones had a backup and hours of collected data. That is why they move to disk first.
- **Files in a RAM-backed `/tmp` count towards the memory cap**, and killing a process does not free them.
- **Chrome moves itself to its own systemd scope**, and its environment is empty, so nothing says which session started it. An idle headless one used 0.0005 to 0.001 cores over 20 seconds; its profile folder keeps changing, so file times do not show use.
- **`shmem` in `memory.stat` leaves out what is swapped out**, so the session's own folders are measured too.
- **The output of an async hook goes to Claude and not to the user.** `additionalContext` from an async `PostToolUse` hook arrives with a later tool call in the same turn.
- **The load average is misleading here.** It counts throttled work. Use the running-thread count.

- **Pausing a GPU job to help apps did nothing here.** On a Radeon 890M (Mesa 26, Vulkan `llama-server`), a full-screen OpenGL app drew no slower beside Qwen3-VL 4B or 8B, even with video memory 99% full: median 16.0 ms alone, 14.9 beside the 8B model, 15.5 with that model stopped for 200 of every 220 ms. The model gave way instead. So there is no throttle, only a note when two sessions compete. Measure a card that behaves differently before adding one; `SIGSTOP` in short pulses works without root.
- **A model server holds video memory without showing up as RAM or CPU.** `/proc/<pid>/fdinfo` has it, for AMD and Intel.
- **Waiting for something that will not end soon is wasted.** The first version counted hours-old and `nice` jobs as load, and every command gave up only after 4 minutes: 9 hours of waiting in half a day, over 1,415 heavy commands, and 412 of them waited longer than they ran.

## Test

`python3 tests/test_resource_limits.py`, `python3 tests/test_housekeeping.py`, and `claude plugin validate . --strict`. For a real session that does not touch the others, set `AGENT_LIMITS_SLICE=agentlimitstry.slice` and run `claude -p "..." --plugin-dir . --allowedTools Bash`.

If the plugin was installed from this folder, open sessions run these files directly, so an edit is live at once.

## Not known yet

- How much the queue helps. The CPU group and memory cap are measured; the queue is not.
- How much the shorter waits help in practice. Replaying the log above, the new limits alone would cut 548 minutes of waiting to at most 234.
- Whether the 4-minute limit, the 10-second threshold for heavy and "fewer threads than cores" are good values.
- Whether the thresholds in `housekeeping.py` are good values, and how often Claude acts on the notes.
- How well it works elsewhere. The tests pass on Ubuntu 24.04, but the measurements are all from one Fedora laptop. Ubuntu 22.04 does not delegate the CPU controller to users, so only the queue works there.
