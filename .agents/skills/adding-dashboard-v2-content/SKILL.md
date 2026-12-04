---
name: adding-dashboard-v2-content
description: >
  Picks how to put new content in a dashboards v2 tile, then guides building it: a chart kind,
  custom content (a product's own React component in a content package via `defineContentPackage`
  and `createCustomPanel`), or a new panel type (`definePanel`, config schema, tile slots, menuActions,
  lazy loading under `frontend/panels/`). Use when adding or migrating a component, banner, list,
  prompt or filter control into a dashboards v2 tile, creating or changing a panel type or content package,
  or reviewing a diff under `frontend/panels/` or a content package. Not for v1 dashboard widgets (`manage-dashboard-widgets`).
---

# Adding content to a dashboards v2 tile

Read `products/dashboards_v2/.agents/primitives.md` ("Which to build for new content") and `.agents/composing.md` first.

## Intake: pick the path

Ask in order and stop at the first yes. If the request doesn't answer a question, ask the person rather than guess.

1. **Does it draw a query result as a chart, number or table?** Add a chart kind, as `composing.md` describes in "Your own kind of chart". Charts get sample data, filters, image export and the chart menu for free. This skill ends here.
2. **Is it one product's own component**, such as a setup prompt, checklist, list with actions, banner or a control that changes the dashboard's filters? Make it custom content: follow [references/custom-content.md](references/custom-content.md).
3. **Is it a new kind of content that every host could use**, with its own saved config and loading, such as markdown? Add a panel type: follow [references/panel-type.md](references/panel-type.md).

A panel type costs the most, because its `type` and config are saved in documents forever and it owns loading, filters, snapshots and performance. When unsure between 2 and 3, pick custom content.

Say which path you picked and why in one line before you build.

If the content shows data from a product with its own access level, such as session replay, also follow [references/panel-access-rules.md](references/panel-access-rules.md).
