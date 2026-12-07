# Contributing to PostHog MCP Server

This guide covers local development setup for the PostHog MCP server, including the ext-apps UI integration.

## Prerequisites

- Flox environment (see repo root for setup)
- A PostHog account with a personal API key

## Project Structure

```bash
services/mcp/
├── src/
│   ├── integrations/mcp/     # MCP server implementation
│   ├── tools/                # Tool definitions and handlers
│   ├── resources/            # MCP resources (skills, UI apps)
│   │   ├── ui-apps.ts        # Registers UI apps with MCP server
│   │   └── ui-apps.generated.ts  # URI constants for each UI app
│   ├── ui-apps/
│   │   ├── apps/             # UI apps (auto-discovered, one folder per app)
│   │   │   ├── query-results/    # For query-run & insight-query tools
│   │   │   │   ├── index.html
│   │   │   │   └── main.tsx
│   │   │   └── demo/         # Demo app for testing
│   │   ├── components/       # Shared visualization components
│   │   ├── hooks/            # Shared React hooks (useToolResult)
│   │   └── styles/           # Base CSS with CSS variables
│   └── schema/               # Zod schemas for API types
├── public/ui-apps/           # Built UI app static assets (generated, gitignored)
├── dist/                     # npm package output (generated)
├── vite.ui-apps.config.ts    # Vite config for UI apps
├── tsup.config.ts            # tsup config for npm package
└── wrangler.jsonc            # Cloudflare edge-proxy worker config
```

## Local Development

### 1. Start via phrocs (Recommended)

The MCP server is already configured in our phrocs setup. From the repo root:

```bash
# Start the full stack (includes MCP server)
hogli start

# Or start with the minimal stack
hogli start --minimal
```

The MCP server will be available at `http://localhost:8787`.

### 2. Manual Start

If you need to run the MCP server standalone:

```bash
cd services/mcp

# Copy env file if needed
cp .env.example .env

# Install dependencies
pnpm install

# Build UI apps (required before running)
pnpm run build:ui-apps

# Start the server (needs a local Redis on port 6379 for session state)
pnpm run dev
```

### 3. Test with MCP Inspector

Use the MCP Inspector to test tools:

```bash
cd services/mcp
pnpm run inspector
```

This opens a web interface where you can call tools and see responses.

## Testing with Claude Desktop (macOS)

Claude Desktop supports MCP servers with ext-apps UI rendering. To test the visualizations:

### 1. Configure Claude Desktop

Edit `~/Library/Application Support/Claude/claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "posthog-dev": {
      "command": "npx",
      "args": [
        "mcp-remote",
        "http://localhost:8787/mcp",
        "--header",
        "Authorization: Bearer <your_local_personal_posthog_key>"
      ]
    }
  }
}
```

NOTE: Claude Desktop does not support OAuth at the moment, you'll need to use a personal key.

### 2. Restart Claude Desktop

Quit (Cmd+Q) and reopen Claude Desktop.

### 3. Test Visualizations

Ask Claude to run a query:

- "Run a trends query for pageviews in the last 7 days"
- "Show me the signup funnel"
- "Query the events table"

The UI should render inline showing charts or tables with a "View in PostHog" link.

## Development Workflow

### Hot Reload for UI Changes

**Option 1: Using phrocs (Recommended)**

In phrocs, start both `mcp-ui-apps` and `mcp`:

1. Press `a` to see all processes
2. Navigate to `mcp-ui-apps` and press `s` to start (builds UI apps and watches for changes)
3. Navigate to `mcp` and press `s` to start (runs the Hono dev server)

The `mcp-ui-apps` process runs vite in watch mode. Changes to `src/ui-apps/` trigger rebuilds, and the server picks up the new bundles from `public/ui-apps/` on the next request.

**Option 2: Manual terminals**

Run the UI build in watch mode in one terminal:

```bash
cd services/mcp
pnpm run build:ui-apps -- --watch
```

And the MCP server in another:

```bash
pnpm run dev
```

Changes to `src/ui-apps/` will trigger a rebuild. Ask Claude a new query to see updated UI.

### Running Tests

```bash
cd services/mcp

# Unit tests
pnpm run test

# Integration tests (requires TEST_* env vars)
pnpm run test:integration

# Watch mode
pnpm run test:watch
```

### Type Checking

```bash
pnpm run typecheck
```

### Building for Production

```bash
pnpm run build
```

This runs:

1. `build:ui-apps` - Builds React components to single HTML
2. `tsup` - Builds npm package (CJS + ESM)

## Product instruction sections

A product owns the text of its sections of the server instructions in `products/<name>/mcp/instructions/`.
Its own team reviews edits there, and a merged edit deploys like any other MCP change.

To change a section:

1. Edit the `.md` file. Keep its `{placeholders}`, because `src/lib/instructions-formatter.ts` fills them per client.
2. From `services/mcp`, run `pnpm test tests/unit/instructions-formatter-snapshot.test.ts -u` and commit the snapshot diff. It shows the exact text agents will read.
3. If a budget test in that file or in `tests/unit/execute-sql-description.test.ts` fails, shorten the text. Clients drop or cut text past those limits, so do not raise the budget.
4. Measure the effect with the evals that cover the behavior, for example `hogli evals eval_typed_runner_misses --trials 3` for query routing. The eval harness serves the MCP from your checkout.

A new section, or a change to where or when a section appears, is a change to the formatter.
Agree it in `#team-context-and-mcp` first, as `AGENTS.md` describes.

## Product guidance rules

A product owns its guidance rules in `products/<name>/mcp/guidance/`.
Its own team reviews edits there, and a new file needs no change to core.
Stamphog still sends a guidance change from outside the team-context-and-mcp team to a human reviewer, as it does for core guidance.

1. Read [the guidance guide](src/hono/guidance/AGENTS.md) before you add a rule.
2. Each `.ts` file there, apart from tests, default-exports a list of rules. Put shared helpers in `src/hono/guidance/`.
3. After you add or remove a file, run `hogli build:openapi` and commit `src/tools/generated/guidance-rules.ts`. `tests/hono/guidance-engine.test.ts` fails until you do.
4. Test each call shape in `tests/hono/guidance-<product>.test.ts`.

The engine, the rule schema, the shared helpers and the core rules stay in `src/hono/guidance/`, and a change there is a core change.

## Handwritten tools in a product

A handwritten tool that belongs to one product lives in `products/<name>/mcp/tools/`, so a change to it needs no MCP review.
Put the factory in `<tool-name>.ts` as a default export, and its definition in `definitions.json` next to it, in the shape of `schema/tool-definitions.json`.
`generate-tools` registers each definition with its module and copies the definition into `schema/generated-tool-definitions.json`.
A definition there cannot set `combines` or `always_available`, because both widen which tools a caller gets and need MCP review.
[The hand-written tools guide](src/tools/README.md) has the steps.

Hooks for a generated tool, input schemas in `src/schema/tool-inputs.ts`, and custom UI app entry points in `src/ui-apps/apps/` still live in this package.

## Combining query tools

A query wrapper file, such as `products/product_analytics/mcp/query-wrappers.yaml`, can define a tool that runs several query kinds.
Give it `combines` instead of `schema_ref`, and list enabled query wrappers from any product:

```yaml
query-analytics:
  combines: [query-trends, query-funnel, query-web-overview]
  enabled: true
  scopes: [query:read]
  annotations: { readOnly: true, destructive: false, idempotent: true }
  description_file: ./prompts/query-analytics.md
  ui_resource_uri: ui://posthog/query-results.html
```

The tool takes `query`, keyed on `kind`, and runs it the way the wrapper for that kind does.
A call through it skips the gates of the wrappers it combines, so the generator holds it to theirs:

- It needs every scope of those wrappers. The generator adds any you leave out.
- A wrapper behind a `feature_flag` or `feature_entitlement` can only be combined by a tool with the same gate.
- It needs a `description` or `description_file`, since that is all an agent reads to choose it.
- Each kind can come from one wrapper only. The actors wrappers all run `InsightActorsQuery`, so combine at most one of them.

The combined wrappers stay registered.
To compare layouts, put the combined tool behind a boolean `feature_flag`, and set `hidden_when_flag_on` to that flag on each wrapper it replaces.

The `features` and `tools` URL filters and an API key's `mcp_allowed_tools` judge a combined tool by what it runs.
It passes a filter that admits it by its own name or feature, or that admits every wrapper it combines.
Excluding any wrapper it combines (`excludeTools`) drops it too.
A wrapper hidden behind the combined tool's flag stays listed when the combined tool is filtered out for the caller, so the caller keeps that query kind.
Every query tool lists the kinds it runs in `_meta`, and core code that sends an agent or a UI app to a query kind, such as guidance rules and `explain-chart` redraws, picks the tool from the caller's roster with `queryToolFor` in `src/tools/query-tools.ts`.
Hiding or renaming a wrapper therefore keeps those features working, as long as some tool in the roster runs the kind.

## Client support

The server follows the MCP spec, and that spec is the contract for every client.
Per-client code lives in `src/lib/client-detection.ts` (`MCPClientProfile`).
Client shares come from MCP analytics: the harness breakdown on PostHog's own MCP traffic, with PostHog's own surfaces (PostHog Code, PostHog AI, the CLI, the Wizard, Slack) left out of the "third-party" denominator.

### Support tiers

| Tier                  | Entry rule                                              | What it gets                                                                                                                                                            | Clients                                                                                                 |
| --------------------- | ------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------- |
| 1: actively supported | At least 5% of monthly third-party MCP users            | A smoke test before each MCP release (connect, one `exec` call, one UI app where the client renders apps), an owner for client-specific bugs, and its own harness label | Claude Code, Codex, Cursor (local and cloud agents), Claude.ai and Claude Desktop, Cowork, ChatGPT      |
| 2: best effort        | At least 0.1% of monthly third-party MCP users or calls | Reported bugs get fixed and the client gets its own harness label, but no dedicated tests and no new client-specific branches                                           | opencode, Amp, Antigravity, Devin, Grok, Gemini CLI, VS Code and Copilot, Notion, Linear, Lovable, Kiro |
| 3: unsupported        | Everything else                                         | The spec-compliant default behavior                                                                                                                                     | All other clients                                                                                       |

A client moves up a tier when it meets the entry rule for two consecutive months, or when a partnership or launch needs it.
It moves down after two consecutive months under half of its tier's threshold.
When a client reaches tier 2, add it to the harness resolver in `products/mcp_analytics/backend/mcp_harness.py`, so the dashboard names it instead of counting it as "Other".

### Client-specific behavior

A new per-client branch needs a measured breakage first, and a capability or header to detect the client by.
Prefer, in order: a capability the client declares in `initialize` (for example the MCP Apps extension), a header the client sends (`x-anthropic-client`, `x-posthog-mcp-consumer`), then the User-Agent.
Matching `clientInfo.name` is the last resort.
Every branch needs a test and a comment that names the breakage it works around.
Remove a branch once the client no longer needs it.

### Execution modes and per-client decisions

| Behavior                                                     | Where                                                    | Decision                                                                                                                                                         |
| ------------------------------------------------------------ | -------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `cli` (single `exec`) vs `tools` (one MCP tool per tool)     | `resolveMode` in `src/hono/request-state-resolver.ts`    | Keep both. `cli` is the default. Cursor defaults to `tools` unless the `mcp-cursor-exec-mode` flag is on. An explicit mode takes precedence over either default. |
| Read-only mode (`?readonly=`, `x-posthog-read-only`)         | Tool filtering                                           | Keep. It is a customer-facing safety switch.                                                                                                                     |
| SSE endpoint redirect                                        | `/sse`                                                   | Keep, but plan a sunset. New installs use Streamable HTTP.                                                                                                       |
| Drop `structuredContent` when a formatted table is available | `prefersFormattedText()`                                 | Default to text. Cursor, Claude Artifacts, and non-Anthropic render-ui hosts keep structured results. Apps can also read their data from `_meta`.                |
| `render-ui` tool                                             | `isRenderUiHost()`                                       | Detect by the declared MCP Apps capability. The name and vendor fallbacks only cover hosts that do not declare it yet.                                           |
| UI apps inline on the `exec` response                        | `isInlineExecUiHost()`, PostHog Code consumer            | Keep.                                                                                                                                                            |
| Environment context on the `exec` description                | `isClaudeChatHost()`                                     | Keep while Claude web and desktop do not show `instructions` to the model.                                                                                       |
| No `instructions` payload for Codex                          | `supportsInstructions` capability override               | Keep, and re-test on each Codex release, because it depends on client behavior.                                                                                  |
| Legacy handshake only (Antigravity)                          | `isLegacyDialectOnly()`                                  | Keep until the client completes the stateless dialect, then remove the entry.                                                                                    |
| No `learn` for `consumer=plugin` and PostHog Code            | `getExecLearnCapabilities` in `src/hono/instructions.ts` | Keep. Those surfaces bundle their own skills. Eligible clients get the `learn` command in `cli` mode or the `learn` tool in `tools` mode.                        |

## UI Apps Architecture

The visualization system is designed to be extractable to a standalone `@posthog/query-visualizer` package:

### Components (src/ui-apps/components/)

**Smart visualizers** - Transform structured API data into charts:

- **Component** - Main entry point, infers visualization type from data structure
- **TrendsVisualizer** - Renders TrendsQuery results as line/bar/number
- **FunnelVisualizer** - Renders FunnelsQuery results as horizontal bars
- **TableVisualizer** - Renders HogQLQuery results, auto-detects simple formats

**Dumb chart components** (src/ui-apps/components/charts/) - Receive pre-processed data:

- **LineChart** - SVG line chart
- **BarChart** - SVG vertical bar chart
- **BigNumber** - Large number display
- **DataTable** - HTML table with pagination

**Other**:

- **PostHogLink** - "View in PostHog" button
- **PostHogLogo** - Logo mark shared by the app resolution states
- **AppErrorState** / **AppLoadingState** - The states an app shows before, or instead of, content

### Stories

Storybook compiles these stories from the `common/storybook` workspace, which cannot resolve this package's own dependencies.
A story may therefore only import components that never reach `@modelcontextprotocol/ext-apps`.
The visualizers and the resolution states above are safe; `AppWrapper` and `useToolResult` are not.
Keep presentational components in their own module rather than importing them from an SDK-coupled one.

The Storybook dev server resolves the SDK anyway, so it renders such a story happily and only the production build fails.
Verify with `pnpm --filter=@posthog/storybook build` rather than `start`.

### Theming

Components use CSS variables from the ext-apps SDK that the host provides:

- `--color-text-primary`, `--color-text-secondary`
- `--color-background-primary`, `--color-background-secondary`
- `--color-border-primary`
- `--font-sans`, `--font-mono`
- `--border-radius-sm`, `--border-radius-md`, `--border-radius-lg`

Chart colors are PostHog-specific (`--posthog-chart-1` through `--posthog-chart-5`) since the ext-apps SDK doesn't provide chart colors.

Default values are provided for light/dark mode via `prefers-color-scheme`.

### Adding UI to an Existing Tool

Use `withUiApp(appKey, config)` to wrap a tool definition with UI app metadata,
`WithPostHogUrl<T>` for result types, and `withPostHogUrl(context, data, path)` to add the URL at runtime:

```typescript
import { withUiApp } from '@/resources/ui-apps'
import { withPostHogUrl, type WithPostHogUrl } from '@/tools/tool-utils'
import type { Context, ToolBase } from '@/tools/types'

type Result = WithPostHogUrl<{ results: MyData[] }>

export default (): ToolBase<typeof schema, Result> =>
  withUiApp('my-app', {
    name: 'my-tool',
    schema,
    handler: async (context, params) => {
      const data = await fetchData(context, params)
      return withPostHogUrl(context, { results: data }, '/my-feature')
    },
  })
```

`withUiApp` accepts the full tool config and injects `_meta` — you never construct `_meta` manually.
The `appKey` parameter is type-checked against the generated `UiAppKey` union (invalid keys are compile-time errors).
Valid keys are defined in `products/*/mcp/tools.yaml` under `ui_apps`.

### Adding a New UI App (Generated)

Most UI apps (detail and list views) are auto-generated from YAML.
Add a `ui_apps` section to your product's `mcp/tools.yaml`.
Most fields are derived by convention — you only specify what differs.

**Detail app** — only `view_prop` is required (the prop name your view component accepts):

```yaml
ui_apps:
  my-entity:
    type: detail
    view_prop: data
```

**List app** — only `detail_tool` is required (the tool to call when clicking an item):

```yaml
ui_apps:
  my-entity-list:
    type: list
    detail_tool: my-entity-get
```

Convention defaults (derived from the app key and product directory):

- `app_name` → `"PostHog My Entity"` / `"PostHog My Entity List"`
- `component_import` → `products/{product}/mcp/apps`
- `data_type` → `MyEntityData`, `view_component` → `MyEntityView`
- `list_data_type` → `MyEntityListData`, `item_data_type` → `MyEntityData`
- `click_prop` → `onMyEntityClick`, `detail_args` → `{ id: item.id }`
- `item_name_field` → `name`, `entity_label` → `my entity`

Override any field explicitly when the convention doesn't match
(e.g. `click_prop: onEntityClick`, `detail_args: "{ entityId: item.id }"`).
`generate:ui-apps` checks `detail_tool` and the top-level keys of `detail_args`
against the tool's input schema snapshot in `tests/unit/__snapshots__/tool-schemas/`.
Generation fails for a tool without a snapshot, unknown argument names, and missing
required arguments. For example, passing `flagId` to a tool that requires `id` reports
both the unknown key and the missing argument, with the app and tool names.

`detail_args` must be an object literal with explicit keys; spreads and computed keys
are rejected because their names cannot be checked statically. The expression is
parsed, not executed, so dynamic values and nested fields are still validated by the
tool at call time. After adding a tool or changing its input schema, run
`pnpm test tests/unit/tool-schema-snapshots.test.ts -u` to refresh the snapshot, then
regenerate the UI apps.

**Link tools to apps** with `ui_app`:

```yaml
tools:
  my-entity-get:
    ui_app: my-entity # references the key in ui_apps above
```

Then regenerate and build:

```bash
pnpm run generate:ui-apps   # generates entry points + registry
pnpm run build               # builds all apps
```

### Adding a New UI App (Custom / Manual)

For apps that need fully custom logic (like `debug.tsx` or `query-results.tsx`):

1. **Add a `type: custom` entry** in the YAML to register the URI and app name. If the app has a reusable view component, add `render_ui` so the umbrella tool can render it too:

   ```yaml
   ui_apps:
     my-custom-app:
       type: custom
       app_name: My Custom App
       description: Custom visualization for X
       render_ui:
         component_import: ../components/MyCustomView
         view_component: MyCustomView
         view_prop: data
   ```

   A view that opens links also names `link_prop`, the prop that receives the host's link opener.
   A view that calls server tools names `app_prop`, the prop that receives the host app.

2. **Create the entry point** manually at `src/ui-apps/apps/my-custom-app.tsx`.
   This file will NOT be overwritten by the generator.

3. **Regenerate** to pick up the registry entry:

   ```bash
   pnpm run generate:ui-apps
   ```

4. **Reference from your tool**:

   ```typescript
   export default () => withUiApp('my-custom-app', { name: 'my-tool', schema, handler })
   ```

   When the app is the whole answer, set `renderedNote` on the tool. `render-ui` appends it to its result, so the model knows what the app already shows and keeps its reply short.

## Deployment

The MCP server ships as the `posthog-mcp` Docker image to PostHog's US and EU Kubernetes clusters:

- **CI** (`.github/workflows/ci-mcp.yml`): Runs tests on PRs and master
- **CD** (`.github/workflows/cd-mcp-image.yml`): Builds and pushes the image on master, then dispatches a deploy to the charts repo

The Cloudflare edge-proxy worker in front of it (`mcp.posthog.com`, see [ARCHITECTURE.md](ARCHITECTURE.md)) is deployed separately:

```bash
pnpm run deploy
```

## Troubleshooting

### "No loader configured for .html files"

The HTML import only works with wrangler's Text rule. If you see this error during `tsup` build, ensure:

- Tools import `withUiApp` from `@/resources/ui-apps.generated` (not `ui-apps.ts`)
- The HTML import is only in `src/resources/ui-apps.ts`

### UI not rendering in Claude Desktop

1. Verify the tunnel is running (`cloudflared tunnel --url ...`)
   - If OAuth metadata or the `WWW-Authenticate` challenge names `localhost` instead of the tunnel host, set `MCP_TRUST_FORWARDED_HOST=true` in `.env` (see `.env.example`)
2. Check Claude Desktop config has correct URL
3. Restart Claude Desktop after config changes
4. Verify tool has `_meta.ui.resourceUri` set

### Tests failing

Ensure you've built the UI apps first:

```bash
pnpm run build:ui-apps
```
