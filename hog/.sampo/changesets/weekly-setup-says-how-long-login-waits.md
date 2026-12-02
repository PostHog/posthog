---
npm/hog: patch
---

While a login waits for approval, `hog setup` now tells agents how long each run waits (`waitSeconds`, `maxRunSeconds`) and how many runs to make (`maxRuns`), and a run no longer waits longer than that when PostHog asks for slower polling.
