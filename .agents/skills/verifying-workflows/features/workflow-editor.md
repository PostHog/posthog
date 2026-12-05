---
covers:
  action_types:
    - trigger
    - conditional_branch
    - random_cohort_branch
    - delay
    - wait_until_condition
    - wait_until_time_window
    - function_email
    - function
    - function_sms
    - function_push
    - exit
  api_routes:
    - projects:hog_flows
    - projects:workflow_email_drafts
    - projects:workflow_tasks
    - projects:workflow_classifications
    - projects:workflow_scout_runs
    - projects:workflow_vision_requests
    - projects:workflow_slack_team_member_messages
    - projects:workflow_static_cohort_members
    - projects:workflow_message_opt_outs
  scenes:
    - Workflow
---

# Workflow editor and steps

The user builds a graph of steps on a canvas. The right panel has Build, Test, Metrics and Logs tabs.

## Sub-features

- `step-dispatch`: Email, PostHog test sender, SMS, Slack, Webhook, Push.
- `step-delays`: Delay, Time window, Wait until.
- `step-split`: Conditional branch, Cohort branch.
- `step-posthog`: Set variable, Capture event, Update person property, Set group property, Add to static cohort, Opt out of messages.
- `step-ai`: Create AI task, Run scout, Classify with AI, Replay Vision.
- `step-registry`: Support, Customer analytics and in-app steps (Show survey, Hide survey).
- `variables` and `conversion-goal`.
- `draft-publish`: "Create as draft", "Save draft", "Discard draft", "Enable" and "Disable"; autosave shows in the status bar.
- `view-only`: the read-only banner.

## How to get to it

- UI: `/workflows/:id/workflow`, with the File, Edit and View menus.
- API: `hog_flows/:id` plus `graph`, `publish`, `discard_draft`, `revisions`, `actions/:id/email` and `schedules`.
- MCP: `workflows-get`, `workflows-update`, `workflows-patch-graph`, `workflows-patch-action-email`, `workflows-publish`, `workflows-discard-draft`, `workflows-enable`.
- Flags:

| Flag                                   | Gates                                                  |
| -------------------------------------- | ------------------------------------------------------ |
| `workflows-push-notifications`         | Push step                                              |
| `workflow-classify-action`             | Classify with AI                                       |
| `workflows-survey-step`                | In-app steps                                           |
| `workflow-slack-dm-team-member-action` | Slack DM to a team member                              |
| `workflows-keep-local-edits`           | Keep unsaved edits when the workflow changes elsewhere |
| `workflows-condition-filter-groups`    | AND and OR groups in branch conditions                 |
| `workflows-goal-event-entries`         | Event entries in goal and wait steps                   |
| `workflows-internal-event-filters`     | Internal event filters                                 |
| `workflows-email-person-preview`       | Email preview as a person                              |

- Code: `frontend/Workflows/Workflow.tsx`, `frontend/Workflows/hogflows/hogFlowEditorLogic.tsx`, `frontend/Workflows/hogflows/workflowStepCatalog.ts`, `nodejs/src/cdp/schema/hogflow.ts` (action and trigger schemas).

## Driving it with control

Unproven.
`control seed` builds a three-step graph through `POST hog_flows/` (`workflow_body` in `scripts/control_workflows.py`); copy it to add the step under test.

## Gotchas

- Run scout and Replay Vision appear only in the main environment (`isMainEnvironment` in `workflowStepCatalog.ts`).
- Saving a workflow with a test sender step fails unless `WORKFLOWS_SANDBOX_EMAIL_RUNTIME_ENABLED` is on; `control launch` sets it.
