---
covers:
  api_routes:
    - projects:messaging_templates
  scenes:
    - Workflows
    - WorkflowsLibraryTemplate
---

# Email templates

The user keeps reusable email templates and edits them in a designer.

## Sub-features

- `template-list`: "Search templates", "Transactional only", and the row menu (Duplicate, Edit tags, Delete).
- `template-editor`: tabs Design, Metrics, Sends, Run logs, Versions, API.
- `draft-publish`: "Editing draft", "Publish", "Discard draft".
- `send-test-email`.
- `ai-template-composer`.
- `workflow-from-template`.

## How to get to it

- UI: `/workflows/library`, `/workflows/library/templates/new`, `/workflows/library/templates/:id`, and the same editor under `/broadcasts/library/` and `/transactional/library/` (`frontend/TemplateLibrary/MessageTemplate.tsx`, `MessageTemplatesTable.tsx`).
- API: `messaging_templates` with `design`, `send` and `make_transactional`.
- MCP: `workflows-create-email-template`, `workflows-get-email-template`, `workflows-list-email-templates`, `workflows-update-email-template` and their siblings.
- Flags: `email-templates-ai-first-new`, `workflows-email-document-editor` (the TipTap editor instead of Unlayer), `workflows-email-impact`.

## Driving it with control

Unproven.

## Gotchas

- The designer is Unlayer unless the document editor flag is on.
