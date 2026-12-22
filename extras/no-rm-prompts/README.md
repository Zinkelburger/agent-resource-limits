# no-rm-prompts

An optional hook, separate from the plugin. Installing agent-resource-limits does not turn it on.

Claude Code asks before an `rm` that could delete too much, such as one with an unsafe `*`, even in bypass permissions mode. The session waits until you answer or a two-minute countdown runs out. This hook answers "no" at once and tells Claude what to do instead: use a new folder, write the delete in a safe form, or list the leftovers for you.

It never approves a delete, and it only acts in bypass permissions and auto mode. An `rm` that Claude Code would not ask about runs as before.

It is not part of the plugin because the plugin must never stop a command.

## Turn it on

1. Copy the script:

   ```
   mkdir -p ~/.claude/hooks && cp no_rm_prompts.py ~/.claude/hooks/
   ```

2. Add this inside `"hooks"` in `~/.claude/settings.json`, then restart open sessions:

   ```json
   "PermissionRequest": [
     {
       "matcher": "Bash|Monitor",
       "hooks": [
         {
           "type": "command",
           "command": "python3 -I \"$HOME/.claude/hooks/no_rm_prompts.py\"",
           "timeout": 10
         }
       ]
     }
   ]
   ```

To turn it off, take that block out again.

Tested in a live session in bypass permissions mode with Claude Code 2.1.355 on Linux. Auto mode was only tested with a sample request.
