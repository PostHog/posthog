---
name: designing-email-templates
metadata:
  audience: customer
description: 'Author, save, and edit email templates in the PostHog workflows library — compose the email editor document with Liquid personalization and create and edit templates over MCP. Use when asked to design, build, update, or fix an email template for workflows, broadcasts, or campaigns.'
---

# Designing email templates

Use this skill when creating or editing email templates for PostHog workflows — broadcast campaigns and `function_email` workflow actions send the rendered template.

## How authoring works

You write the email editor's **document** (`content.email.design.emailDocument.doc`) and save it with `workflows-create-email-template`. The server renders the sent html and plain text from it with the same renderer PostHog's email editor uses, so the template opens as editable blocks for humans and sends exactly what the document describes. The blocks, their styles and a working example are in [references/email-document-json.md](references/email-document-json.md).

When talking to the user, call it the template's **design** — the document format is an internal implementation detail. Always share the template's `_posthogUrl` edit link in your reply after creating or updating, so the user can open it in PostHog directly.

Read [references/design-guidelines.md](references/design-guidelines.md) before composing — it covers committing to a design direction, typography, color, and the patterns that make an email look designed rather than generated. For one fragment the blocks can't express, use an `emailHtml` block.

## Personalization with Liquid

Email content uses Liquid templating. Liquid tags pass through the renderer as plain text, so use them anywhere — block text, subject, links:

```liquid
Hi {{ person.properties.first_name | default: 'there' }},
```

Marketing emails must include an unsubscribe link — render it with the built-in variables:

```html
<a href="{{ unsubscribe_url }}">Unsubscribe</a>
```

(`{{ unsubscribe_url_one_click }}` is also available for one-click list-unsubscribe flows.)
A template written for Customer.io can keep its `{% unsubscribe_url %}` tag, which renders the same link as `{{ unsubscribe_url }}`.

Output is HTML-escaped by default, so a value renders as text even when it contains markup:

- Don't add `| escape`. It escapes a second time, and `&` reaches the inbox as `&amp;amp;`.
- For HTML your own backend builds, such as a summary list, add `| raw`: `{{ variables.summary_html | raw }}`. Never use `raw` on text a person typed.
- Format money with `currency`: `{{ variables.amount | currency: "USD" }}` renders `$1,234.50`. A value that isn't a number renders unchanged.

## Click tracking and opt-out

Every link is automatically rewritten through a click-tracking redirect. This breaks mobile universal links / app deeplinks, which only resolve when the href stays on their own domain. To keep a link untracked, mark its anchor (use an `emailHtml` block) with `clicktracking="off"` or `data-ph-no-track`:

```html
<a href="https://app.example.com/deeplink" data-ph-no-track>Open in app</a>
```

The marker must be on the `<a>` tag itself, not a child element. Opted-out links get no click metrics.

## Images

Call `media-images-list` with `purpose="email"` first — reuse an existing image (a logo, a header banner) instead of uploading a duplicate.

To add a new image, upload it with the presigned flow rather than embedding bytes in the document:

1. `media-image-upload-start` with the file's name and `purpose="email"` — returns `id`, `upload_url`, and `form_fields`.
2. From a shell, POST the local file to `upload_url`: `curl -X POST <upload_url> -F key=value... -F file=@/path/to/image.png` (the `form_fields` from the response, `file` last). Never base64-encode image bytes into a tool call — a flipped token corrupts the image.
3. `media-image-upload-complete` with the `id` — returns the permanent `url`.

Put that `url` in an `emailImage` block's `src` (see [references/email-document-json.md](references/email-document-json.md)). The block also takes `naturalWidth`/`naturalHeight`; the media tools don't return dimensions, so if you have shell access to the local file, measure it yourself rather than guessing.

Images must be under 4MB and decode as PNG, JPEG, GIF, WebP, AVIF or BMP.

## Creating a template

Call `workflows-create-email-template` with:

```json
{
  "name": "Welcome email",
  "description": "Sent to new signups on day 0",
  "type": "email",
  "content": {
    "templating": "liquid",
    "email": {
      "subject": "Welcome to {{ person.properties.company | default: 'our product' }}",
      "design": {
        "emailDocument": {
          "doc": {
            "type": "doc",
            "attrs": { "page": { "previewText": "Three short steps to get you set up" } },
            "content": ["…"]
          }
        }
      }
    }
  }
}
```

- `subject` is required for email templates.
- Put the preview text that most inboxes show after the subject in the page's `previewText`. The rendered html carries it, so it reaches the inbox on every send path. Leave `content.email.preheader` unset, so the email carries one preview text.
- Send only `emailDocument.doc` in `design`, and omit `html` - the server renders html, plain text and the rest of the design from the document. Sending hand-written html without a document produces an email the editor can only show as one raw block.
- Leave out `text`: the server writes the plain text part from the document, so it always matches the html.
- The tool result returns an edit link into the PostHog library.
- After creating (or updating), call `workflows-show-email-template` — it renders an inline preview so the user sees the result.

### Payload mechanics

Pass the document directly in the tool call — no scratch files, no pre-validation subprocesses, no payload preview rounds. Liquid tags (`{{ }}`, `{% %}`), apostrophes, single quotes, and emoji are ordinary characters inside JSON strings; only standard JSON escaping applies. Never rewrite content to avoid them — converting Liquid's single quotes to double quotes inside markup attributes breaks the markup. If the tool call is rejected as malformed, fix the JSON escaping and resend the same content unchanged.

## Converting an existing HTML email

To move an email from another platform, rebuild it from native blocks instead of pasting its HTML into one `emailHtml` block, so people can still edit it:

- Each part of the source becomes the block it shows: a `heading`, a `paragraph` per paragraph, an `emailButton` per call to action, an `emailImage` per picture, `emailColumns` for side-by-side content. Keep the source's colors, font sizes, and padding in each block's `emailStyle`.
- Re-host every image through the media library (see Images). Put the file's real dimensions in `naturalWidth` and `naturalHeight`, and set the displayed width with `emailStyle.width`. Source HTML often declares a height that doesn't match the file.
- A section the source wraps in `{% if %}` becomes a block with a condition in `emailVisibility` (see [references/email-document-json.md](references/email-document-json.md)).
- Rename the source platform's Liquid variables to the ones this send provides. A transactional API send provides everything the caller passes in `message_data` as `{{ variables.* }}`.
- Buttons have no `box-shadow`. A thicker bottom border in a darker shade (`emailStyle.borderSides` with `borderColor`) gives the same raised look.
- To keep a row of custom social icons, put it in an `emailHtml` block with the re-hosted images.

## Editing a template (read–modify–write)

`content` is replaced as a whole on update, never merged — and humans may have edited the design in PostHog's visual editor since you last saw it:

1. `workflows-get-email-template` — always fetch fresh; the returned `design.emailDocument.doc` is the current source of truth.
2. Modify the document. Keep every other field of `content.email` as fetched, set `design` to only `{"emailDocument": {"doc": ...}}`, and drop `html`.
3. `workflows-update-email-template` — send the complete `content` back. The server renders the sent email from the edited document.
4. `workflows-show-email-template` — render the updated template so the user sees the change; its response carries the final rendered html, so read it before describing the result.

For small changes, prefer `workflows-patch-email-template`: operations that address blocks by their path in the document, so you send only the edit instead of the whole document (see "Edits by path" in [references/email-document-json.md](references/email-document-json.md)).

A template saved by the old email editor has no `emailDocument` in its design. Rebuild it as a document with `workflows-update-email-template` rather than editing the old design.

## Editing the email inside a workflow step

A `function_email` step carries its own email snapshot (`config.inputs.email.value` with subject/text/html/design), independent of any library template.
Edit it with `workflows-patch-action-email`: the same document operations as `workflows-patch-email-template`, plus an `email_patch` merge for subject, preheader, and recipients.

1. Use `workflows-get` with `expand` set to `actions.*.config.inputs.email.value.design` to get the document. For a staged draft, use `draft.actions.*.config.inputs.email.value.design`.
2. `workflows-patch-action-email` with the workflow id, the step's `action_id`, and your operations and/or `email_patch`.
3. The html and plain text are rendered server-side from the edited document, so they never go stale.
4. On an active workflow the edit stages a draft — test with `workflows-test-run` (`use_draft=true`) and apply it with `workflows-publish`.

To write a new step's email, put `{"emailDocument": {"doc": ...}}` in `config.inputs.email.value.design` and leave out `html` and `text`; the server renders them when it saves the workflow.

## Using templates

- List what exists with `workflows-list-email-templates` (metadata only; fetch one for its content).
- When the user asks to see a template, call `workflows-show-email-template` — it renders an inline preview.
- Reference a template from a workflow's `function_email` action (its UUID in `config.template_uuid`), or start a broadcast from it in the PostHog UI. The step takes a snapshot of the template's body at save - editing the library template later does not change steps that already used it. To change a step's email, patch that step with `workflows-patch-action-email`.
- Templates are soft-deleted by setting `deleted: true` via `workflows-update-email-template`.
