---
npm/hog: patch
---

`hog setup --reviewed` counts only once setup has asked for the review, so an agent that passes it right after installing PostHog now reads the install rules again before setup finishes.
