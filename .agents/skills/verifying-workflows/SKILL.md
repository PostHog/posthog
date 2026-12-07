---
name: verifying-workflows
description: >
  Map a Workflows change to the features it touches: workflows, broadcasts, transactional email, templates, channels,
  recipients and the email send path, with each feature's surfaces, code paths and known traps.
  Use when you plan, review or verify a Workflows change and need to know which features and entry points it reaches.
---

# Verifying Workflows

[`features/README.md`](features/README.md) is the feature map.
Match the change to one or more feature files, then read each one's surfaces, code paths and gotchas, so a review or a proof covers every entry point the change reaches.

Running a proof on a local stack is covered in [#149363](https://github.com/PostHog/posthog/pull/149363), which adds the launch, drive, evidence and cleanup recipes and the control CLI.
