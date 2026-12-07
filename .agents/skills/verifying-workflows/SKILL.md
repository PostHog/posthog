---
name: verifying-workflows
description: >
  Map a Workflows change to the features and entry points it touches, then drive them on a local stack the way a user does,
  to prove the change works: workflows, broadcasts, transactional email, templates, channels, recipients and the email send path.
  Use when you verify, prove or QA a Workflows change on a running stack, or when a proof needs evidence that an email arrived.
---

# Verifying Workflows

This skill drives the real Workflows product on a local stack and keeps the evidence.
[`features/README.md`](features/README.md) is the feature map: match the change to one or more feature files, then drive every entry point the matching file lists.
Run every command from the repository root.
The control CLI in [#149363](https://github.com/PostHog/posthog/pull/149363) launches an isolated stack, seeds a workspace, and proves that a test sender email arrives.

## Launch

Prerequisites: a Linux devbox or worktree box with Docker and Flox, and the checkout's dependencies installed, as for `hogli start`.

```bash
hogli dev:apply workflows   # Django, the CDP API, the cdp_workflows Node worker and Cyclotron
hogli up -d && hogli wait
```

Log in at `http://localhost:8010`.
Dev has no SES, and no hogli intent starts the email-sandbox worker, so the PostHog test sender cannot send on this stack. [`features/test-sender.md`](features/test-sender.md) says how far a drive gets.

## Drive

Read [`features/README.md`](features/README.md) for the conventions, then the feature file that matches the change.
Drive each entry point through the UI, or through the API calls the UI makes, as the feature file lists them.

## Evidence

Keep every artifact of a run in one directory outside the repository, and cite each one with the feature file and entry point it proves.

Proof standards:

- Drive the user path: the API calls the UI makes, never an internal setter. Seeding is the exception, and the feature file names each seeded precondition.
- A send proof shows both sides: the submission that succeeded and the message that arrived. A 200 from the API alone proves nothing about delivery.
- A delivery check must be able to fail: run it once with delivery broken and keep that result beside the delivered one.
- Record the feature file and entry point with each artifact you cite.

## Cleanup

Delete the personal API key you created for the run, then stop the stack with `hogli down`.
