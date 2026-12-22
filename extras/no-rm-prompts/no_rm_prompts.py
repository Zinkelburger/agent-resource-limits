#!/usr/bin/env python3
"""Answer "no" to Claude Code's dangerous-rm prompt, so a session never waits on it.

Runs as a PermissionRequest hook: Claude Code calls it only when it is about to
ask the user. rm commands that pass Claude Code's own check never get here.
It only ever denies. For anything else, or on any error, it prints nothing and
the normal prompt appears.
"""
import json
import re
import sys

# rm or rmdir as a word: "rm -rf x", "/bin/rm x", "(rm x)", but not "farm" or "a.rm".
RM = re.compile(r"(?<![\w.-])(?:rm|rmdir)(?![\w.-])")
# In the other modes the user has chosen to be asked.
MODES = {"bypassPermissions", "auto"}

MESSAGE = (
    "Denied automatically by the user's hook (~/.claude/hooks/no_rm_prompts.py): "
    "Claude Code's safety check flagged this rm, and the user does not want to be "
    "asked about it. Nothing in this command ran. Do not delete the same thing "
    "another way (find -delete, a Python script). Pick one of these instead: "
    "(1) leave the files and use a new folder from mktemp -d; "
    "(2) if you created the files, name them by literal path without a *, or for a "
    'folder in a variable write "${DIR:?}"/* so that an empty variable stops the '
    "command; (3) otherwise skip the delete, carry on, and list what is left over "
    "at the end so the user can remove it."
)


def main():
    data = json.load(sys.stdin)
    command = (data.get("tool_input") or {}).get("command") or ""
    if data.get("permission_mode") not in MODES or not RM.search(command):
        return
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PermissionRequest",
        "decision": {"behavior": "deny", "message": MESSAGE},
    }}))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
