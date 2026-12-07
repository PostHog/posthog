# Workflows feature map

One file per Workflows feature. Match the change you verify to one or more files, then drive every entry point the file lists.

## Baseline

`control launch` and `control seed` (see [`../SKILL.md`](../SKILL.md)) give every feature the same starting point:

- the `workflows` stack, plus a loopback maildev, the SES stand-in and the email-sandbox worker
- a new organization and project from `setup_test`, with one user whose email is verified
- the PostHog test sender provisioned for that project
- one draft workflow: a manual trigger, one test sender step, and an exit

`~/.local/state/verify-workflows/current/state.json` holds the project id, the user's email and password, a personal API key, the workflow id and the step id.
A browser can log in at `http://localhost:8010` as that user with the password from the state file.

## Driving conventions

- Drive the API calls the UI makes with `control api <method> <path> [--data <json>] [--name <evidence name>]`.
  It sends the run's API key only to Django processes of the run's own stack, and keeps each answer as evidence.
  Never put the key in another tool's request: the proxy at `localhost:8010` is not part of the run's stack.
  Keep every other credential the run creates out of the files you save, and delete it before `control cleanup`.
  The UI entry point each call stands for is named in the feature file.
- Join a send's submission, its SES record and its mail on the SES message id, as `control send` and `control check` do. A send made outside `control` needs a subject unique to the run, so `check --subject` can find it.
- Keep every artifact under the run's `evidence/` directory, named after the feature and entry point.
- Report a feature you did not drive as skipped, with the reason. A feature whose Drive section says "Unproven" has no tested recipe yet: write one while you drive it, then mark it proven in its file and in the index below.

## Entry contract

Every feature file has these four sections, in this order:

1. **Sub-features**: the parts a change can touch, each with a short id.
2. **How to get to it**: UI routes and buttons, API endpoints, MCP tools, flags.
3. **Driving it with control**: the tested recipe, or "Unproven" and where to start.
4. **Gotchas**: what fails locally and why.

## Index

| Feature                                       | File                                                     | Drive                                 |
| --------------------------------------------- | -------------------------------------------------------- | ------------------------------------- |
| PostHog test sender                           | [test-sender.md](test-sender.md)                         | Proven                                |
| Workflow list and creation                    | [workflow-list.md](workflow-list.md)                     | Unproven                              |
| Workflow editor and steps                     | [workflow-editor.md](workflow-editor.md)                 | Unproven                              |
| Triggers                                      | [triggers.md](triggers.md)                               | Unproven                              |
| Batch and manual runs                         | [batch-and-manual-runs.md](batch-and-manual-runs.md)     | Unproven                              |
| Test runs                                     | [test-runs.md](test-runs.md)                             | Unproven, except the test sender step |
| Monitoring                                    | [monitoring.md](monitoring.md)                           | Unproven                              |
| Broadcasts                                    | [broadcasts.md](broadcasts.md)                           | Unproven                              |
| Transactional email                           | [transactional-email.md](transactional-email.md)         | Unproven                              |
| Email templates                               | [email-templates.md](email-templates.md)                 | Unproven                              |
| Email channel setup                           | [email-channel-setup.md](email-channel-setup.md)         | Unproven                              |
| SMS, push and Slack channels                  | [sms-push-slack-channels.md](sms-push-slack-channels.md) | Unproven                              |
| Recipients: opt-outs, categories, suppression | [recipients.md](recipients.md)                           | Unproven                              |
| Deliverability: reputation and sending rules  | [deliverability.md](deliverability.md)                   | Unproven                              |
| Send calendar, setup guide and onboarding     | [calendar-and-setup.md](calendar-and-setup.md)           | Unproven                              |

Paths in the feature files are relative to `products/workflows/` unless they start with another top-level directory.
"Messaging home" (`email-messaging-home`) is not built yet, so it has no file.
