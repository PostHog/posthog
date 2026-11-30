---
npm/hog: patch
---

Usage telemetry now counts `hog` alone, `hog --version` and help, and records a `$mcp_tool_call` event for each `hog api call`, like posthog-cli does. Both go out after the command ends, and the usual opt-outs turn them off.
