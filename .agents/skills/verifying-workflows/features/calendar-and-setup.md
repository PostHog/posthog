---
covers:
  api_routes:
    - projects:hog_flows
    - projects:workflow_setup
    - projects:workflow_data_suggestions
  scenes:
    - Workflows
---

# Send calendar, setup guide and onboarding

The user sees everything scheduled on the Calendar tab, and follows a setup checklist or the onboarding wizard.

## Sub-features

- `send-calendar`: month, week and list views; drag to reschedule.
- `setup-guide`: channel, domain, opt-outs, email template, first journey.
- `onboarding-wizard`: messaging, automation and broadcast paths.
- `data-suggestions`.

## How to get to it

- UI: `/workflows/calendar` and `/workflows/onboarding` (`frontend/SendCalendar/SendCalendar.tsx`, `frontend/setupGuide/wizard/WorkflowsOnboardingWizard.tsx`, `frontend/setupGuide/setupGuideSteps.ts`).
- API: `hog_flows/send_calendar`, `workflow_setup`, `workflow_data_suggestions`.
- MCP: `workflows-setup-status`, `workflows-data-suggestions-*`.
- Flags: `workflows-wizard-journey-first`, `workflows-destination-suggestion`.

## Driving it with control

Unproven.

## Gotchas

- None recorded yet.
