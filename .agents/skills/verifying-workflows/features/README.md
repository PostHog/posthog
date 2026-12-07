# Workflows feature map

One file per Workflows feature. Match the change you verify to one or more files, then drive every entry point the file lists.

## Baseline

Start the `workflows` stack and log in, as [`../SKILL.md`](../SKILL.md) says.
A feature file names any data a drive needs, such as a project with a draft workflow; create it through the API calls the UI makes.
The control CLI in [#149363](https://github.com/PostHog/posthog/pull/149363) seeds a project, a verified recipient and a test sender workflow in one command.

## Driving conventions

- Drive each entry point through the UI, or through the API calls the UI makes. The feature file names the UI entry point each call stands for.
- For API calls, create a personal API key in the app for the run, keep it out of every file you save, and delete it at the end.
- Give each send a subject unique to the run, so its mail can be told apart from earlier ones.
- Keep every artifact of the run in one directory, named after the feature and entry point.
- Report a feature you did not drive as skipped, with the reason. A feature whose Drive section says "Unproven" has no tested recipe yet: write one while you drive it, then mark it proven in its file and in the index below.

## Entry contract

Every feature file has these four sections, in this order:

1. **Sub-features**: the parts a change can touch, each with a short id.
2. **How to get to it**: UI routes and buttons, API endpoints, MCP tools, flags.
3. **Driving it**: the tested recipe, or "Unproven" and where to start.
4. **Gotchas**: what fails locally and why.

## Index

| Feature                                       | File                                                     | Drive                  |
| --------------------------------------------- | -------------------------------------------------------- | ---------------------- |
| PostHog test sender                           | [test-sender.md](test-sender.md)                         | Unproven, see the file |
| Workflow list and creation                    | [workflow-list.md](workflow-list.md)                     | Unproven               |
| Workflow editor and steps                     | [workflow-editor.md](workflow-editor.md)                 | Unproven               |
| Triggers                                      | [triggers.md](triggers.md)                               | Unproven               |
| Batch and manual runs                         | [batch-and-manual-runs.md](batch-and-manual-runs.md)     | Unproven               |
| Test runs                                     | [test-runs.md](test-runs.md)                             | Unproven               |
| Monitoring                                    | [monitoring.md](monitoring.md)                           | Unproven               |
| Broadcasts                                    | [broadcasts.md](broadcasts.md)                           | Unproven               |
| Transactional email                           | [transactional-email.md](transactional-email.md)         | Unproven               |
| Email templates                               | [email-templates.md](email-templates.md)                 | Unproven               |
| Email channel setup                           | [email-channel-setup.md](email-channel-setup.md)         | Unproven               |
| SMS, push and Slack channels                  | [sms-push-slack-channels.md](sms-push-slack-channels.md) | Unproven               |
| Recipients: opt-outs, categories, suppression | [recipients.md](recipients.md)                           | Unproven               |
| Deliverability: reputation and sending rules  | [deliverability.md](deliverability.md)                   | Unproven               |
| Send calendar, setup guide and onboarding     | [calendar-and-setup.md](calendar-and-setup.md)           | Unproven               |

Paths in the feature files are relative to `products/workflows/` unless they start with another top-level directory.
"Messaging home" (`email-messaging-home`) is not built yet, so it has no file.
