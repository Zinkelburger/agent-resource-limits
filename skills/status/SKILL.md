---
name: status
description: Show whether agent-resource-limits is working, which Claude Code sessions it covers, how busy the machine is, and which commands it has learned are heavy.
disable-model-invocation: true
---

Run this command and show the user its output as it is, then explain in one or two sentences anything marked "problem":

```bash
python3 -I "${CLAUDE_PLUGIN_ROOT}/scripts/resource_limits.py" status
```
