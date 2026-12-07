---
npm/hog: patch
---

`hog setup` now tells your agent to pass `session-replay` only when you asked for session replay or said yes when it asked, so setup doesn't turn on recording you didn't choose. With telemetry on, it also tells the agent to show you the reason it passes, which hog sends to PostHog.
