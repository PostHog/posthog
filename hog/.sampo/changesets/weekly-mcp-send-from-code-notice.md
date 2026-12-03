---
npm/hog: patch
---

After a test email sent with `workflows-send-email` or `workflows-send-email-template`, the agent can get a notice with the steps to send that email from the user's server code with a project secret API key. The notice is behind a PostHog feature flag and is off for now.
