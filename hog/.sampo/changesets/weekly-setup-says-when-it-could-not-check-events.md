---
npm/hog: patch
---

When `hog setup` can't check for events, it now says so and why, with `context.events.status` set to `failed`, instead of reporting that PostHog received no events.
