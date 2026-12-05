# Workflows feature map

One file per Workflows feature: what it is, where a user reaches it, the code behind it, and the traps it holds.
Match a change to one or more files to see every surface it touches.

## Entry contract

Every feature file has these three sections, in this order:

1. **Sub-features**: the parts a change can touch, each with a short id.
2. **How to get to it**: UI routes and buttons, API endpoints, MCP tools, flags.
3. **Gotchas**: what fails locally and why.

Each file opens with front matter whose `covers` key lists, by their names in the code, the trigger types, step types (`action_types`), channels, API routes (the router, then the prefix, such as `projects:hog_flows`), webhook paths and scenes it documents.
A surface can sit in more than one file.
`scripts/check_feature_map.py` runs in CI: it fails when the code has a surface that no file lists, or a file lists one the code no longer has.
It also fails when it cannot read a declaration, instead of skipping it.

## Index

| Feature                                       | File                                                     |
| --------------------------------------------- | -------------------------------------------------------- |
| PostHog test sender                           | [test-sender.md](test-sender.md)                         |
| Workflow list and creation                    | [workflow-list.md](workflow-list.md)                     |
| Workflow editor and steps                     | [workflow-editor.md](workflow-editor.md)                 |
| Triggers                                      | [triggers.md](triggers.md)                               |
| Batch and manual runs                         | [batch-and-manual-runs.md](batch-and-manual-runs.md)     |
| Test runs                                     | [test-runs.md](test-runs.md)                             |
| Monitoring                                    | [monitoring.md](monitoring.md)                           |
| Broadcasts                                    | [broadcasts.md](broadcasts.md)                           |
| Transactional email                           | [transactional-email.md](transactional-email.md)         |
| Email templates                               | [email-templates.md](email-templates.md)                 |
| Email channel setup                           | [email-channel-setup.md](email-channel-setup.md)         |
| SMS, push and Slack channels                  | [sms-push-slack-channels.md](sms-push-slack-channels.md) |
| Recipients: opt-outs, categories, suppression | [recipients.md](recipients.md)                           |
| Deliverability: reputation and sending rules  | [deliverability.md](deliverability.md)                   |
| Send calendar, setup guide and onboarding     | [calendar-and-setup.md](calendar-and-setup.md)           |

Paths in the feature files are relative to `products/workflows/` unless they start with another top-level directory.
"Messaging home" (`email-messaging-home`) is not built yet, so it has no file.
