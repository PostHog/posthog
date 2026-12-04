---
npm/hog: patch
---

What hog prints does not change. The PostHog MCP code that hog includes now records which project a confirmed email send went to, for a notice that the PostHog MCP server shows after a test send. The notice is behind a PostHog feature flag and is off for now.
