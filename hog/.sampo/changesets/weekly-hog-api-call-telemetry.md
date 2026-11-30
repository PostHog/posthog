---
npm/hog: patch
---

Usage telemetry now records which tool `hog api call` ran, and `hog api call` sends the `$mcp_tool_call` event posthog-cli sends. Both go out after the command ends, and the usual opt-outs turn them off.
