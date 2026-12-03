---
npm/hog: patch
---

When a proxy or firewall blocks PostHog, `hog auth login` and `hog setup` now fail with `host_unreachable` and say which host to allow through it, instead of a hint about self-hosted PostHog.
