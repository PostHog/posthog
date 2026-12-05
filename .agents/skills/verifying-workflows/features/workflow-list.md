---
covers:
  api_routes:
    - projects:hog_flows
    - projects:hog_flow_templates
    - root:public_hog_flow_templates
    - projects:workflow_imports
  scenes:
    - Workflows
---

# Workflow list and creation

The user lists workflows and clicks "New workflow", which opens the "Create a workflow" chooser: blank, template, or the AI composer.

## Sub-features

- `list-filters`: type (All, Messaging, Automations, Loops), status (All, Active, Draft, Archived), search ("Search for workflows") and tags.
- `new-workflow-modal`: the "Create a workflow" chooser.
- `workflow-templates`: start from a workflow template.
- `import-from-other-tool`: "Import from another tool".
- `ai-composer`: describe a workflow and let the AI draft it.

## How to get to it

- UI: `/workflows` (tabs Workflows, Calendar, Templates, Messaging) and `/workflows/new/workflow`.
- API: `hog_flows`, `hog_flow_templates`, `workflow_imports` under `/api/projects/:id/`.
- MCP: `workflows-list`, `workflows-create`, `workflows-import-customerio`.
- Flag: `workflows-ai-first-new`.
- Code: `frontend/WorkflowsScene.tsx`, `frontend/Workflows/WorkflowsTable.tsx`, `backend/presentation/views/hog_flow.py`.

## Driving it with control

Unproven.
Start from `control seed`, which creates one draft workflow through `POST hog_flows/`, then list it with `GET hog_flows/?status=draft` and compare with the table.

## Gotchas

- `/workflows/<id>` redirects to `/workflows/<id>/workflow`, and `/messaging*` paths redirect to the new ones.
- Every "New …" button renders with Quill or Lemon depending on the `today-rail-nav` flag; the labels stay the same.
