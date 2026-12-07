# Email document editor

The TipTap editor that replaces Unlayer for native emails, behind the `workflows-email-document-editor` flag.

## What is stored

Nothing about the send path changes: `content.email.html` and `.text` are still what goes out.
The editor's state lives in `design`, which is never compiled or sent:

```text
design = {
  ...an old-editor design with one HTML block holding the rendered html,
  emailDocument: { version: 1, 2, 3, 4 or 5, doc: <TipTap JSON, page style in doc.attrs.page> }
}
```

A document with a section has version 2, one with social icons version 3, one with a menu version 4, and one with a video version 5 (`emailDocumentVersion`). An editor from before that block would open it empty, so it skips a version it doesn't know and opens the stored html as one HTML block instead.

This shape does three things:

- Everything that reads `design` keeps working: the old editor, the MCP tools, `validate_design`, and save with flag off. With the flag off, the email opens in the old editor as one HTML block.
- A stale document is detectable. The HTML block holds the html the document rendered. If `html` differs, something else changed the email, so the document is ignored and the old editor opens. See `emailDocumentFromValue`.
- `html_wrap_design_needs_refresh` (backend) and `editorDesignForEmail` (frontend) refresh a stale wrap and drop the document.

## Which editor opens

`usesDocumentEditor` in `emailTemplaterLogic` decides, and only with the flag on:

| Email                                       | Editor                                                   |
| ------------------------------------------- | -------------------------------------------------------- |
| Blank, or the untouched new template sample | New                                                      |
| Has a current `emailDocument`               | New                                                      |
| Anything else with html or a design         | New, converted when opened                               |
| A design it can't rebuild and no html       | Old, with a note saying why                              |
| The person chose "Use old editor"           | Old, in this browser, until they choose "Use new editor" |

Opening never changes an email. `unlayerToEmailDocument` runs when it opens, and the stored email stays exactly as it is until someone edits it.
Saving without editing keeps the stored html, text and design as they were.
Every email converts, so the old editor can be removed once the flag is on everywhere:

- Display conditions, blocks hidden on phones or desktops, button hover colors and the body's background image convert to the new editor's own settings.
- A social block becomes the native social icons block when its style and every network are ones the editor hosts icons for. Otherwise it stays an HTML block. "Use old editor" turns the native block back into the old editor's social block.
- A menu becomes the native menu block, with its links, separator and text style. "Use old editor" turns it back into the old editor's menu. A menu the block would send differently, such as one with a link missing its `https://` or item padding that differs on each side, stays as the old editor's html.
- A video becomes the native video block, with the old editor's thumbnail, which already has a play button drawn on it. An empty one, which the old editor sent as its own placeholder image, sends nothing. "Use old editor" turns the native block back into the old editor's video, without its width, alignment, alt text or background, or a play button on a thumbnail picked by hand.
- Text the editor can't hold faithfully, such as right-to-left text, stays as an HTML block.
- A row it can't rebuild (a table, a row background image, a border on only some sides, a block type it doesn't know) becomes an HTML block holding that row's html from the old editor's export, and the export's styles go into the page CSS.
- When the rows can't be matched to the export, the whole email becomes one HTML block holding the export, and is sent exactly as before.
- Only a design it can't rebuild with no html at all stays on the old editor.

The new editor reaches `emailTemplaterLogic` through `emailEditorAdapter`, which implements the part of Unlayer's API the logic calls. Saving, live changes and external edits share one code path.

## Email output

An email that is only one HTML block holding a whole document, or html from outside the editor such as an import, goes out exactly as written. `htmlSentAsWritten` decides. The canvas then shows that html on its own at desktop width, without the page's width and padding. The style panel leaves out Page style and the block's spacing and visibility, because none of them reach the sent html. A block that already has a visibility keeps that setting, because its condition still gates the plain text.

`renderEmailHtml` writes tables and inline styles. Columns are inline-blocks capped at their width, so they stack on a phone without a media query, with ghost tables for Outlook. Liquid passes through unescaped outside attributes. A section is one table cell that carries the color and padding around its blocks, columns included. Sections don't nest.

Line heights are multiples, so larger text in a block gets its own share instead of the height of the text around it.

Social icons link to images under `/static/email/social/<style>/<network>.png`, served from `frontend/public/email/social/`. `scripts/generateSocialIcons.mjs` writes them; run it again after changing a network or a style in `emailSocialIcons.ts`.

A video is its thumbnail linked to the video. A YouTube link gets YouTube's own preview image; any other link needs a thumbnail picked by hand. The play button over it is `/static/email/video/play.png`, served from `frontend/public/email/video/`, as the cell's background image, with a VML shape for Outlook on Windows.

## Number limits

`numberLimits` holds the range of each number setting. A number outside it is corrected when the person leaves the field, and the field says so. A saved number outside it opens, renders and saves as it is until someone types another one in that field.

## Preview

Preview shows what a save stores and a send uses, as the HTML view does.

Line heights are multiples, so larger text in a block gets its own share instead of the height of the text around it.

## Number limits

`numberLimits` holds the range of each number setting. A number outside it is corrected when the person leaves the field, and the field says so. A saved number outside it opens, renders and saves as it is until someone types another one in that field.

## Preview

Preview shows what a save stores and a send uses, as the HTML view does.

## The HTML view

The HTML tab is read-only. It hands over a pending edit the way a save does, then shows `content.email.html`, so it matches what a save stores. An email nobody has edited shows its stored html, not a new render.
When the latest edit can't be read, the tab says so instead of showing older html.

## Plain text

An edit writes `text` again from the document (`renderEmailText`), with the address of every link.
`htmlToEmailText` does that for HTML blocks. It keeps every Liquid tag in its order, because one tag out of place fails the whole send.

Text that came with the html from an import or the API, and that doesn't only repeat it, stays as it is on every edit.
The document's `ownPlainText` attribute holds that, and the editor shows a button that ends it.
