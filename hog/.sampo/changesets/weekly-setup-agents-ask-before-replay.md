---
npm/hog: patch
---

`hog setup` now tells your agent to pass `session-replay` only when you asked for session replay, and leaves it to the offers at the end of setup otherwise. With telemetry on, it also tells the agent to show you the reason it passed, which hog sent to PostHog, and how to turn telemetry off.
