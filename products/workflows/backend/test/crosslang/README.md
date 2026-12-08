# Cross-runtime workflow definitions

`workflow_definitions.json` holds workflow steps that three runtimes must agree on: Django's `HogFlowActionSerializer`, the frontend `HogFlowActionSchema` in `products/workflows/frontend/Workflows/hogflows/steps/types.ts`, and Node's `HogFlowActionSchema` in `nodejs/src/cdp/schema/hogflow.ts`.

Each case has a `name`, a `group` (`canonical_trigger`, `canonical_action`, `legacy`, `drift` or `negative`), an `about`, the `action` itself, and an `expect` verdict per runtime: `accept` or `reject`. A runtime that rejects also lists the dotted paths it must reject at in `reject_paths`, so a case cannot pass by failing for another reason.

- `canonical_*`: one per step type and trigger type. Every runtime accepts them, and the tests check the list matches each runtime's vocabulary.
- `legacy`: steps copied from a saved workflow.
- `drift`: known disagreements, pinned so a change to any one of them is a deliberate edit here.
- `negative`: a case every runtime refuses.

Django's test runs the serializer in lenient draft mode (`is_draft: True`), as the web builder re-saves a stored flow. It checks the step envelope, `type`, and the shape rules a stored step must keep, not the completeness checks of publishing. A follow-up test, `nodejs/src/cdp/schema/hogflow.contract.test.ts`, checks `expect.node` and `reject_paths.node`. It lands on its own because Node is a separate merge queue lane.

The file lives here so a change to it triggers every lane that reads it: Node's `**/crosslang/**` filter, Django's `products/**/backend/**/*`, and the frontend's `products/**/*.json`.

Node's `HogFlowActionSchema` is the TypeScript type source for a workflow. The worker does not decode stored rows with it, so a Node rejection here means the type disagrees with what Django stores, not that the worker refuses the row.
