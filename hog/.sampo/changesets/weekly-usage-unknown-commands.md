---
npm/hog: patch
---

Usage telemetry now records which command a person tried when hog has no such command, and which tool `hog api call` ran. `hog api call` also sends the `$mcp_tool_call` event posthog-cli sends. All of it goes out after the command ends, and the usual opt-outs turn it off.
