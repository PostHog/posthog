# Mirror Unlayer's adapter in the TipTap email editor with rendered-HTML drift guards and sandboxed previews

Status: Accepted | Date: 2026-12-01

## Context

Workflows and message templates originally embedded Unlayer for drag-and-drop email editing, while the team is rolling out a native TipTap-based `EmailDocumentEditor` (`products/workflows/frontend/EmailDocumentEditor/`). Hosts (template library, workflow steps, broadcast wizard, transactional wizard) need to switch between the two editors without losing content, overwriting edits made via the API, Unlayer, or AI agents, or exposing the PostHog app to scripts inside user-authored or AI-generated email HTML.

## Decision

1. **Shared editor adapter and dual-format persistence**:
   - `EmailDocumentEditor` exposes the same save/export adapter contract as Unlayer so hosts using `emailTemplaterLogic` swap editors transparently.
   - Saved TipTap documents live under a pinned key (`emailDocument.ts`) inside `design` (never rename it; renaming orphans saved documents), carry page style in `attrs.page` so page changes participate in undo/redo, and write a higher document version only when using sections so older editors ignore unreadable documents and fall back to stored HTML.
   - On save, `emailDocumentToUnlayer.ts` also emits a matching Unlayer design representation (converting sections to rows and preserving image auto-width semantics) so disabling the new editor flag leaves every email editable in Unlayer while keeping the new editor's rendered HTML until someone edits in Unlayer.
2. **Rendered-HTML drift detection**:
   - Every saved TipTap document stores the HTML it rendered alongside the document tree (`emailDocument.ts`). When loading, if the stored HTML differs from the document's recorded HTML (because Unlayer, the REST API, or an agent edited the email out of band), the editor refuses to overwrite it with a stale document and falls back to the raw HTML / old editor view instead.
   - Unlayer-to-TipTap conversion falls back losslessly to raw HTML blocks for unsupported rows while carrying over the old editor's page-wide CSS.
3. **Email-client-safe rendering and clean paste**:
   - `renderEmailHtml` produces table- and VML-based HTML compatible with Outlook and Gmail (recording natural image dimensions without marking untouched emails dirty), while HTML-to-plain-text conversion scans linearly and stays Liquid-aware (`emailCommands.ts`, `cleanPastedHtml.ts`).
   - Pasting from Word, Google Docs, and web pages strips layout tables, `<o:p>` markers, inline data/local file images, and foreign styling while preserving internal editor copies (verified by both `data-pm-slice` and PostHog's own attributes).
4. **Sandboxed previews and CSP isolation**:
   - Rendered email previews, Assets tab iframes (`EmailViewerModal.tsx`, `TransactionalEmailRendered.tsx`, `EmailTemplateView.tsx`), and AI-suggested email comparisons (`WorkflowSuggestionEmailCompareModal.tsx`, `suggestionEmailPreview.ts`) render inside `sandbox=""` frames (no `allow-scripts`).
   - Raw HTML blocks inside the editor use `sandbox="allow-same-origin"` (still without `allow-scripts`) solely to measure content height via a shrink-then-measure pass.
   - AI-suggested HTML comparisons parse the document via the browser DOM parser to inject a strict CSP `<meta>` into the real `<head>`, stripping `<meta http-equiv="refresh">`, `<base>`, nested frames, and plugins, and blocking remote subresources (images/fonts/stylesheets) until the user explicitly requests loading them.
   - The backend asset endpoint (`hog_flow.py`) enforces `Content-Security-Policy: sandbox` at the HTTP response layer so direct navigation outside the iframe remains sandboxed.

## Consequences

- The canvas renders using the email's own colors rather than PostHog's app theme, and renders email previews under a per-second render budget (`canvasRenderBudget.ts`) so a workflow with dozens of heavy email steps cannot freeze the browser tab.
- Editor modals that only persist on Save hold edits inside the canvas ref; switching editors or closing must flush or warn before discarding canvas state.
- Any new email block attribute saved in `EmailDocumentEditor` must consider both Outlook/Gmail rendering and round-tripping through `emailDocumentToUnlayer.ts`.
