---
npm/hog: patch
---

When PostHog rejects your credentials, the hint now matches how you signed in: an OAuth login is told to run `hog auth login`, a CI workload token to run `hog ci setup`, and a key from `HOG_PERSONAL_API_KEY` to check that variable, instead of always being told to check a personal API key.
