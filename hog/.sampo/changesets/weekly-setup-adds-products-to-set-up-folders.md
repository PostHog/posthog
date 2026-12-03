---
npm/hog: patch
---

`hog setup --products` now adds products to a folder where PostHog is already set up, even when someone else set it up. hog logs in to the project in `posthog.json` if it needs to, updates the PostHog section in AGENTS.md, and gives your agent the product skills, without installing PostHog again. Once your agent has set the products up, the next `hog setup` turns them on. When the app already sends to a different project than the one you logged in to, `hog setup` tells your agent to keep the app's token and ask you which project to use.
