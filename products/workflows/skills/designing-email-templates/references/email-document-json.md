# Email document JSON

PostHog's email editor stores an email as a document: a tree of blocks in TipTap's JSON format.
You write that document, and the server renders the sent html and plain text from it with the editor's own renderer, so the email opens in the editor exactly as you wrote it.

## What you send

Send the document as `content.email.design.emailDocument.doc`, and nothing else in `design`:

```json
{
  "emailDocument": {
    "doc": {
      "type": "doc",
      "attrs": { "page": {} },
      "content": [{ "type": "paragraph", "content": [{ "type": "text", "text": "Hi there" }] }]
    }
  }
}
```

A document needs at least one block, and a text node can't be empty.

- Leave out `html`. The server writes `html`, `text` and the rest of `design` when it saves.
- The server writes `text` from the document too. To keep a plain text part you wrote yourself, set `doc.attrs.ownPlainText` to `true` and send `text`.
- A document with a block type or mark the editor doesn't have is refused, and the error names the block.

## The page

`doc.attrs.page` holds the email's page-wide style. Leave out any key to use its default.

| Key                                                              | Default                   | What it sets                                         |
| ---------------------------------------------------------------- | ------------------------- | ---------------------------------------------------- |
| `previewText`                                                    | `""`                      | The line inboxes show after the subject              |
| `backgroundColor`                                                | `#ffffff`                 | Behind the email                                     |
| `bodyBackgroundColor`                                            | `#ffffff`                 | The email's body                                     |
| `bodyWidth`                                                      | `600`                     | Body width in px                                     |
| `bodyPadding`                                                    | 24 on each side           | `{top, right, bottom, left}` in px                   |
| `bodyBorderRadius`, `bodyBorderWidth`, `bodyBorderColor`         | `0`, `0`, `#e5e5e5`       | The body's corners and border                        |
| `fontFamily`, `fontUrl`                                          | System sans-serif, none   | Default font, and the https stylesheet of a web font |
| `textColor`, `fontSize`, `lineHeight`                            | `#111111`, `16`, `150`    | Default text; line height is a percentage            |
| `linkColor`                                                      | `#1d4aff`                 | Links                                                |
| `h1Size`, `h2Size`, `h3Size`                                     | `32`, `24`, `20`          | Heading sizes in px                                  |
| `buttonBackgroundColor`, `buttonTextColor`, `buttonBorderRadius` | `#3aaee0`, `#ffffff`, `4` | Default button look                                  |

Colors are hex (`#1d4aff`), `rgb()`/`rgba()`, or a color name.

## Blocks

`doc.content` is a list of blocks. A block may carry `attrs.emailStyle` (its style) and `attrs.emailVisibility` (who sees it).

| Type                        | Holds                                      | Its own attrs                                                                                                              |
| --------------------------- | ------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------- |
| `paragraph`                 | Inline content                             |                                                                                                                            |
| `heading`                   | Inline content                             | `level`: 1, 2 or 3                                                                                                         |
| `bulletList`, `orderedList` | `listItem` blocks, each holding paragraphs |                                                                                                                            |
| `blockquote`                | Paragraphs                                 |                                                                                                                            |
| `horizontalRule`            | Nothing                                    |                                                                                                                            |
| `emailButton`               | Inline text, the label                     | `href`                                                                                                                     |
| `emailImage`                | Nothing                                    | `src` (https), `alt`, `href`, `naturalWidth`, `naturalHeight`                                                              |
| `emailSocial`               | Nothing                                    | `icons`: list of `{network, url}`, `iconStyle`, `iconSize`, `spacing` in px                                                |
| `emailMenu`                 | Nothing                                    | `items`: list of `{text, url}`, `layout`: `horizontal` or `vertical`, `separator` (up to 10 characters, side by side only) |
| `emailSpacer`               | Nothing                                    | `height` in px, `backgroundColor`                                                                                          |
| `emailHtml`                 | Nothing                                    | `html`, raw markup for something the other blocks can't do                                                                 |
| `emailColumns`              | Two or more `emailColumn` blocks           |                                                                                                                            |
| `emailColumn`               | Blocks                                     | `ratio`, its share of the width (default 1)                                                                                |
| `emailSection`              | Blocks, columns included                   | A colored box around them. Sections don't nest.                                                                            |

A social `network` is one of `facebook`, `instagram`, `linkedin`, `x`, `twitter`, `youtube`, `tiktok`, `discord`, `github`, `reddit`, `whatsapp`, `pinterest`, `medium`, `spotify`, `slack`, `dribbble`, `behance` or `email`.
`iconStyle` is one of `circle`, `circle-black`, `circle-white`, `rounded`, `rounded-black`, `squared` or `squared-black`.

Inline content is `text` nodes (`{"type": "text", "text": "Hi", "marks": [...]}`), `hardBreak`, and `variable`.
A `variable` renders Liquid output: `{"type": "variable", "attrs": {"expression": "person.properties.first_name", "fallback": "there"}}` renders `{{ person.properties.first_name | default: 'there' }}`.
Liquid typed straight into text, such as `{{ unsubscribe_url }}` in a link's `href`, works too.

Marks on text: `bold`, `italic`, `underline`, `strike`, `code`, `link` (`attrs`: `href`, `color`, `underline: false` to drop the underline), and `textStyle` (`attrs`: `color`, `fontSize` as a number of px such as `16`, `fontFamily`, `fontWeight`, `letterSpacing` as a CSS length such as `"1px"`).

### Block style

`attrs.emailStyle` overrides the page style for one block. Every key is optional.

- Text: `color`, `fontFamily`, `fontSize`, `lineHeight` (a percentage, such as `150`), `fontWeight`, `letterSpacing`, `uppercase`, `textAlign` (`left`, `center`, `right`), `linkColor`.
- Box: `backgroundColor`, `padding` (`{top, right, bottom, left}` in px), `borderRadius`, `borderWidth`, `borderColor`. A button can take `borderSides` (`{top, right, bottom, left}` in px) in place of `borderWidth`, such as a thicker bottom edge.
- Button: `buttonWidth` (a percentage), `innerPaddingX`, `innerPaddingY`, `hoverColor`, `hoverBackgroundColor`.
- Image: `width` in px, `imageScale` (a percentage of the space).
- Columns: `columnGap` in px, `noStack` to keep columns side by side on a phone.
- `phone`: the same keys, applied on a phone only, such as `{"phone": {"fontSize": 14}}`.

### Who sees a block

`attrs.emailVisibility` takes `hideDesktop`, `hideMobile`, and a Liquid `condition` that wraps the block:

```json
{
  "condition": {
    "label": "Paying customers",
    "before": "{% if person.properties.plan == 'paid' %}",
    "after": "{% endif %}"
  }
}
```

## Example

```json
{
  "type": "doc",
  "attrs": {
    "page": {
      "previewText": "Three short steps to get you set up",
      "backgroundColor": "#f4f4f5",
      "bodyBackgroundColor": "#ffffff",
      "bodyBorderRadius": 8,
      "buttonBackgroundColor": "#1d4aff"
    }
  },
  "content": [
    {
      "type": "heading",
      "attrs": { "level": 1 },
      "content": [
        { "type": "text", "text": "Welcome, " },
        { "type": "variable", "attrs": { "expression": "person.properties.first_name", "fallback": "there" } }
      ]
    },
    {
      "type": "paragraph",
      "content": [{ "type": "text", "text": "Here's how to get the most out of your first week." }]
    },
    {
      "type": "orderedList",
      "content": [
        {
          "type": "listItem",
          "content": [{ "type": "paragraph", "content": [{ "type": "text", "text": "Invite your team" }] }]
        },
        {
          "type": "listItem",
          "content": [{ "type": "paragraph", "content": [{ "type": "text", "text": "Connect your data" }] }]
        },
        {
          "type": "listItem",
          "content": [{ "type": "paragraph", "content": [{ "type": "text", "text": "Build your first dashboard" }] }]
        }
      ]
    },
    {
      "type": "emailButton",
      "attrs": { "href": "https://example.com/start", "emailStyle": { "textAlign": "center" } },
      "content": [{ "type": "text", "text": "Get started" }]
    },
    {
      "type": "paragraph",
      "attrs": { "emailStyle": { "fontSize": 12, "color": "#71717a", "textAlign": "center" } },
      "content": [
        {
          "type": "text",
          "text": "Unsubscribe",
          "marks": [{ "type": "link", "attrs": { "href": "{{ unsubscribe_url }}" } }]
        }
      ]
    }
  ]
}
```

## Edits by path

`workflows-patch-email-template` and `workflows-patch-action-email` take document operations.
Each one names a node by its path: the child indexes from the document down, so `[0]` is the first block and `[3, 1, 0]` is the first block in the second column of the fourth block.
Operations apply in order, and each path is read after the operations before it.

```json
{
  "op": "replace_node",
  "path": [1],
  "node": { "type": "paragraph", "content": [{ "type": "text", "text": "Your first week, in three steps." }] }
}
```

`replace_node` swaps the whole node, its attrs included, so copy any attrs you keep from the fetched document.
To change only a block's words, replace its text node, which keeps the block's attrs:

```json
{ "op": "replace_node", "path": [0, 0], "node": { "type": "text", "text": "Welcome aboard, " } }
```

```json
{
  "op": "update_node_attrs",
  "path": [3],
  "patch": { "href": "https://example.com/welcome", "emailStyle": { "backgroundColor": "#16a34a" } }
}
```

```json
{ "op": "insert_node", "path": [4], "node": { "type": "emailSpacer", "attrs": { "height": 16 } } }
```

```json
{ "op": "update_page", "patch": { "bodyBackgroundColor": "#fafafa" } }
```

`remove_node` takes only a `path`. In `update_node_attrs` and `update_page` a patch merges into what's there, and a `null` value removes a key. A list, such as `icons` or `items`, is replaced whole, so send the full list.
