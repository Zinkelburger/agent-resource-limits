---
name: clean
description: Show what agents left behind on this machine, such as temporary files in RAM, programs still running, and old worktrees, and remove what the user picks.
disable-model-invocation: true
---

Run this from the user's project. It changes nothing:

```bash
python3 -I "${CLAUDE_PLUGIN_ROOT}/scripts/housekeeping.py" list
```

Sum it up for the user: how much each group takes (use `du -sh` for worktrees), what goes by itself, and what needs their decision. Then ask which of the rest to remove, and remove only that.

- **Worktrees:** `git worktree remove <path>` without `--force`. The branch and its commits stay. Ignored files in it are lost, so name any that are not builds or copies of files in the main checkout. One with no branch and not merged would lose its commits: make a branch first.
- **Branches:** `git branch -d`. Use `-D` only when the user agreed to lose the commits, and tell them the commit id.
- **Programs:** headless browsers that nothing uses are closed by themselves within about two hours. For others, check the full command with `ps -o pid,etime,args -p <pid>` first. One that an open session started may still be in use there.
- **Temporary files of closed sessions:** look inside before deleting. They can hold results or backups that exist nowhere else.
