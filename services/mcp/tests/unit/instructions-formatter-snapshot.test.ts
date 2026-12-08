import guidelines from '@shared/guidelines.md'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { describe, expect, it } from 'vitest'

import { PostHogMCP } from '@posthog/mcp-analytics'

import {
    MCP_EXEC_SKILLS_FEATURE_FLAG,
    MCP_FEATURE_FLAGS_LAUNCH_FLAG,
    MCP_INBOX_FIRST_FLAG,
    MCP_SELF_DRIVING_NUDGE_FLAG,
} from '@/hono/constants'
import { InstructionsBuilder } from '@/hono/instructions'
import type { ResolvedState } from '@/hono/request-state-resolver'
import { MCPClientProfile } from '@/lib/client-detection'
import { MCP_INSTRUCTIONS_CHAR_BUDGET } from '@/lib/constants'
import { estimateTokens } from '@/lib/estimate-tokens'
import { buildToolDomainsCompact, type QueryToolInfo } from '@/lib/instructions'
import { InstructionsFormatter, type InstructionsContext } from '@/lib/instructions-formatter'
import { byteLength, maxResponseBytes } from '@/lib/response-budget'
import CLI_EXAMPLES from '@/templates/sections/cli-examples.md'
import { LEARN_GUIDE_TOKEN_BUDGET } from '@/tools/exec-learn'
import { getToolCategory, getToolDefinitions } from '@/tools/toolDefinitions'

// Static, deterministic context shared by all snapshots — mirrors the realistic
// values used in `instructions-formatter.test.ts` so the rendered prompts cover
// guidelines, tool domains, and query tools.
// Includes query-* (collapsed into the single `query` domain) so the snapshots
// mirror production, where `tools` is the full set and `queryTools` is the
// parallel catalog projection.
const STATIC_TOOLS = [
    { name: 'dashboard-create', category: 'Dashboards' },
    { name: 'dashboard-get', category: 'Dashboards' },
    { name: 'create-feature-flag', category: 'Feature flags' },
    { name: 'feature-flag-get-all', category: 'Feature flags' },
    { name: 'execute-sql', category: 'SQL' },
    { name: 'project-get', category: 'Core' },
    { name: 'business-knowledge-documents-search', category: 'Business knowledge' },
    { name: 'docs-search', category: 'Docs' },
    { name: 'query-funnel', category: 'Query wrappers' },
    { name: 'query-trends', category: 'Query wrappers' },
]
const STATIC_QUERY_TOOLS: QueryToolInfo[] = [
    { name: 'query-funnel', title: 'Funnel', systemPromptHint: 'conversion rate' },
    { name: 'query-trends', title: 'Trends', systemPromptHint: 'time series' },
]
const STATIC_CTX: InstructionsContext = {
    guidelines: 'some guidelines',
    tools: STATIC_TOOLS,
    queryTools: STATIC_QUERY_TOOLS,
    renderUiEnabled: true,
}

/** The domain index is the only pipe-delimited line in the compact payload. */
const domainsIn = (payload: string): string[] =>
    payload
        .split('\n')
        .find((line) => line.includes('|'))
        ?.split('|') ?? []

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const SNAPSHOT_DIR = path.resolve(__dirname, '__snapshots__', 'instructions')

// The rendered prompt is markdown-flavored text but the snapshot file uses `.txt`
// to opt out of the repo-wide `*.md` lint-staged formatter (see top-level
// package.json). Otherwise the markdown formatter would reflow the snapshot on
// commit and drift from what `formatPrompt` produces, breaking the test.
const SIGNALS_OAUTH_CLIENT_ID = 'xMT3Nejjbi4lUdhJLkzmCVJKFsx0JsHXdU0pIjl8'

describe('InstructionsFormatter prompt snapshots', () => {
    it('matches the tools-mode prompt', async () => {
        const formatter = new InstructionsFormatter()
        const rendered = formatter.buildToolsInstructions(STATIC_CTX)
        await expect(rendered).toMatchFileSnapshot(path.join(SNAPSHOT_DIR, 'tools-instructions.txt'))
    })

    it('matches the tools-mode prompt with the learn tool available', async () => {
        const formatter = new InstructionsFormatter()
        const rendered = formatter.buildToolsInstructions({ ...STATIC_CTX, learnToolEnabled: true })
        await expect(rendered).toMatchFileSnapshot(path.join(SNAPSHOT_DIR, 'tools-instructions-skills.txt'))
    })

    // The exec mode prompt is composed of three pieces wired into different MCP
    // fields (see `src/mcp.ts` and `buildExecCommandReference` for the split):
    //   - `exec-instructions`     — the compact `instructions` payload (only sent
    //                               to clients that honor MCP `instructions`,
    //                               e.g. Claude Code; Codex gets an empty string)
    //   - `exec-tool-description` — the top-level description of the `posthog`
    //                               tool itself
    //   - `exec-command-reference-full` — the `command` parameter description
    //                               with every placeholder filled (Codex wiring;
    //                               no `instructions` support, so env context,
    //                               tool domains, and query tools are inlined here)
    it('matches the exec mode compact instructions prompt', async () => {
        const formatter = new InstructionsFormatter()
        const rendered = formatter.buildExecInstructions(STATIC_CTX)
        await expect(rendered).toMatchFileSnapshot(path.join(SNAPSHOT_DIR, 'exec-instructions.txt'))
    })

    it('matches the exec tool description blurb', async () => {
        const formatter = new InstructionsFormatter()
        const rendered = formatter.buildExecToolDescription()
        await expect(rendered).toMatchFileSnapshot(path.join(SNAPSHOT_DIR, 'exec-tool-description.txt'))
    })

    it('matches the exec command reference (Codex wiring, every placeholder filled)', async () => {
        const formatter = new InstructionsFormatter()
        const rendered = formatter.buildExecCommandReference(STATIC_CTX)
        await expect(rendered).toMatchFileSnapshot(path.join(SNAPSHOT_DIR, 'exec-command-reference-full.txt'))
    })

    it('matches the exec command reference with skills enabled', async () => {
        const formatter = new InstructionsFormatter()
        const rendered = formatter.buildCompactExecCommandReference(
            { ...STATIC_CTX, cliLearnLayout: true },
            { skillsEnabled: true }
        )
        await expect(rendered).toMatchFileSnapshot(path.join(SNAPSHOT_DIR, 'exec-command-reference-full-skills.txt'))
    })

    function claudeChatState(toolFeatureFlags: Record<string, boolean> = {}): ResolvedState {
        return {
            allTools: STATIC_TOOLS.map(({ name }) => ({ name })),
            clientProfile: new MCPClientProfile({ vendorClient: 'ClaudeAI' }),
            toolFeatureFlags,
            renderUiEnabled: STATIC_CTX.renderUiEnabled,
            requestContext: { mcpConsumer: undefined },
            sessionContext: null,
        } as unknown as ResolvedState
    }

    // Skills off is what every client sees until the flag is on for them; this snapshot
    // must not move when skill discovery ships dark.
    it('matches the exec command reference for Claude web/desktop', async () => {
        const rendered = new InstructionsBuilder(STATIC_CTX.guidelines).buildExecCommandReference(claudeChatState())

        await expect(rendered).toMatchFileSnapshot(path.join(SNAPSHOT_DIR, 'exec-command-reference-claude-chat.txt'))
    })

    it('matches the exec command reference for Claude web/desktop with skills enabled', async () => {
        const rendered = new InstructionsBuilder(STATIC_CTX.guidelines).buildExecCommandReference(
            claudeChatState({ [MCP_EXEC_SKILLS_FEATURE_FLAG]: true })
        )

        await expect(rendered).toMatchFileSnapshot(
            path.join(SNAPSHOT_DIR, 'exec-command-reference-claude-chat-skills.txt')
        )
    })

    it('matches the exec command reference for cli clients with learn', async () => {
        const state = {
            ...claudeChatState({ [MCP_EXEC_SKILLS_FEATURE_FLAG]: true }),
            clientProfile: new MCPClientProfile({ vendorClient: 'ClaudeCode' }),
            renderUiEnabled: false,
        } as ResolvedState
        const rendered = new InstructionsBuilder(STATIC_CTX.guidelines).buildExecCommandReference(state)

        await expect(rendered).toMatchFileSnapshot(path.join(SNAPSHOT_DIR, 'exec-command-reference-cli.txt'))
    })

    // claude.ai never surfaces server `instructions`, so the exec command reference is the
    // only always-visible catalog-steering surface: without the compact metrics/trust
    // one-liner, skill-less claude.ai clients get zero catalog routing.
    it('renders the compact metrics/trust one-liner for claude.ai', () => {
        const state = claudeChatState()

        expect(new InstructionsBuilder(STATIC_CTX.guidelines).buildExecCommandReference(state)).toContain(
            'Metrics & SQL trust'
        )
    })

    it.each([
        { name: 'the flag on with the create tool', flag: true, tools: ['create-feature-flag'], expected: true },
        { name: 'the flag off', flag: false, tools: ['create-feature-flag'], expected: false },
        { name: 'the flag on without the create tool', flag: true, tools: ['feature-flag-get-all'], expected: false },
    ])('derives featureFlagsLaunchEnabled from $name', ({ flag, tools, expected }) => {
        const state = {
            allTools: tools.map((name) => ({ name })),
            clientProfile: new MCPClientProfile({ vendorClient: 'ClaudeCode' }),
            toolFeatureFlags: { [MCP_FEATURE_FLAGS_LAUNCH_FLAG]: flag },
        } as unknown as ResolvedState

        expect(new InstructionsBuilder(STATIC_CTX.guidelines).buildContext(state).featureFlagsLaunchEnabled).toBe(
            expected
        )
    })

    it.each([
        {
            name: 'tools',
            render: (ctx: InstructionsContext) => new InstructionsFormatter().buildToolsInstructions(ctx),
        },
        {
            name: 'exec',
            render: (ctx: InstructionsContext) => new InstructionsFormatter().buildExecCommandReference(ctx),
        },
        {
            name: 'compact exec',
            render: (ctx: InstructionsContext) => new InstructionsFormatter().buildCompactExecCommandReference(ctx),
        },
    ])('renders the feature flags launch section in $name instructions only when it is enabled', ({ render }) => {
        const line = 'load the `posthog:creating-feature-flags` skill before you create it'

        expect(render({ ...STATIC_CTX, featureFlagsLaunchEnabled: true })).toContain(line)
        expect(render(STATIC_CTX)).not.toContain(line)
    })

    it('leaves the feature flags launch section out of the claude.ai command reference', () => {
        const rendered = new InstructionsFormatter().buildCompactExecCommandReference(
            { ...STATIC_CTX, featureFlagsLaunchEnabled: true },
            { claudeChat: true }
        )

        expect(rendered).not.toContain('### Feature flags')
    })

    const LEARN_SKILL_LINE = 'Load a skill with `learn posthog:<skill>`.'
    const INSTALLED_SKILL_LINE = 'Read the skill from your installed PostHog skills.'

    it.each([
        {
            name: 'a cli client whose learn serves skills',
            mcpConsumer: undefined,
            shown: LEARN_SKILL_LINE,
            hidden: INSTALLED_SKILL_LINE,
        },
        {
            name: 'the plugin, whose learn serves only guides',
            mcpConsumer: 'plugin',
            shown: INSTALLED_SKILL_LINE,
            hidden: LEARN_SKILL_LINE,
        },
    ])('tells $name how to load the feature flags skills', ({ mcpConsumer, shown, hidden }) => {
        const base = claudeChatState({ [MCP_EXEC_SKILLS_FEATURE_FLAG]: true, [MCP_FEATURE_FLAGS_LAUNCH_FLAG]: true })
        const state = {
            ...base,
            clientProfile: new MCPClientProfile({ vendorClient: 'ClaudeCode' }),
            requestContext: { ...base.requestContext, mcpConsumer },
        } as ResolvedState
        const rendered = new InstructionsBuilder(STATIC_CTX.guidelines).buildExecCommandReference(state)

        expect(rendered).toContain(shown)
        expect(rendered).not.toContain(hidden)
    })

    it.each([
        { learnToolEnabled: true, shown: LEARN_SKILL_LINE, hidden: INSTALLED_SKILL_LINE },
        { learnToolEnabled: false, shown: INSTALLED_SKILL_LINE, hidden: LEARN_SKILL_LINE },
    ])(
        'picks the feature flags skill line in tools mode when learnToolEnabled is $learnToolEnabled',
        ({ learnToolEnabled, shown, hidden }) => {
            const rendered = new InstructionsFormatter().buildToolsInstructions({
                ...STATIC_CTX,
                featureFlagsLaunchEnabled: true,
                learnToolEnabled,
            })

            expect(rendered).toContain(shown)
            expect(rendered).not.toContain(hidden)
        }
    )

    // `notebooks-add-cell` is flag-gated, so the Python-in-a-notebook guidance has to
    // follow the advertised tool set rather than assume the cell surface exists.
    it('derives notebookCellsEnabled from the advertised tools', () => {
        const buildContextFor = (toolNames: string[]): InstructionsContext => {
            const state = {
                allTools: toolNames.map((name) => ({ name })),
                clientProfile: new MCPClientProfile({ vendorClient: 'ClaudeCode' }),
                toolFeatureFlags: {},
            } as unknown as ResolvedState
            return new InstructionsBuilder(STATIC_CTX.guidelines).buildContext(state)
        }

        expect(buildContextFor(['dashboard-create']).notebookCellsEnabled).toBe(false)
        expect(buildContextFor(['dashboard-create', 'notebooks-add-cell']).notebookCellsEnabled).toBe(true)
    })

    it.each([
        {
            name: 'both flags on with both tools',
            first: true,
            nudge: true,
            tools: ['inbox-reports-list', 'inbox-reports-retrieve'],
            expected: { inboxFirstEnabled: true, inboxNudgeEnabled: true },
        },
        {
            name: 'both flags off',
            first: false,
            nudge: false,
            tools: ['inbox-reports-list', 'inbox-reports-retrieve'],
            expected: { inboxFirstEnabled: false, inboxNudgeEnabled: false },
        },
        {
            name: 'only the nudge flag on',
            first: false,
            nudge: true,
            tools: ['inbox-reports-list', 'inbox-reports-retrieve'],
            expected: { inboxFirstEnabled: false, inboxNudgeEnabled: true },
        },
        {
            name: 'the nudge flag in its test variant',
            first: false,
            nudge: 'test',
            tools: ['inbox-reports-list', 'inbox-reports-retrieve'],
            expected: { inboxFirstEnabled: false, inboxNudgeEnabled: true },
        },
        {
            name: 'the nudge flag in its test variant with an empty inbox',
            first: false,
            nudge: 'test',
            tools: ['inbox-reports-list', 'inbox-reports-retrieve'],
            count: 0,
            expected: { inboxFirstEnabled: false, inboxNudgeEnabled: false },
        },
        {
            name: 'the nudge flag in a variant that shows nothing',
            first: false,
            nudge: 'control',
            tools: ['inbox-reports-list', 'inbox-reports-retrieve'],
            expected: { inboxFirstEnabled: false, inboxNudgeEnabled: false },
        },
        {
            name: 'both flags on without retrieve',
            first: true,
            nudge: true,
            tools: ['inbox-reports-list'],
            expected: { inboxFirstEnabled: false, inboxNudgeEnabled: true },
        },
        {
            name: 'both flags on without the list',
            first: true,
            nudge: true,
            tools: ['inbox-reports-retrieve'],
            expected: { inboxFirstEnabled: false, inboxNudgeEnabled: false },
        },
        {
            name: 'both flags on for a scout',
            first: true,
            nudge: true,
            tools: ['inbox-reports-list', 'inbox-reports-retrieve'],
            caller: {
                clientProfile: new MCPClientProfile({ consumer: 'posthog-code' }),
                apiKeyScopes: ['internal_run:read'],
                oauthClientId: SIGNALS_OAUTH_CLIENT_ID,
            },
            expected: { inboxFirstEnabled: true, inboxNudgeEnabled: false },
        },
        {
            name: 'both flags on for Claude web or desktop',
            first: true,
            nudge: 'test',
            tools: ['inbox-reports-list', 'inbox-reports-retrieve'],
            caller: { clientProfile: new MCPClientProfile({ vendorClient: 'ClaudeAI', userAgent: 'Claude-User' }) },
            expected: { inboxFirstEnabled: true, inboxNudgeEnabled: false },
        },
        {
            name: 'both flags on for a PostHog Code task that a person started',
            first: true,
            nudge: true,
            tools: ['inbox-reports-list', 'inbox-reports-retrieve'],
            caller: {
                clientProfile: new MCPClientProfile({ consumer: 'posthog-code' }),
                apiKeyScopes: ['internal_run:read'],
                taskOriginProduct: 'user_created',
            },
            expected: { inboxFirstEnabled: true, inboxNudgeEnabled: true },
        },
        {
            name: 'both flags on for a PostHog Code run that PostHog started',
            first: true,
            nudge: true,
            tools: ['inbox-reports-list', 'inbox-reports-retrieve'],
            caller: {
                clientProfile: new MCPClientProfile({ consumer: 'posthog-code' }),
                apiKeyScopes: ['internal_run:read'],
                taskOriginProduct: 'signal_report',
            },
            expected: { inboxFirstEnabled: true, inboxNudgeEnabled: false },
        },
    ])(
        'derives the inbox sections from their flags, the advertised tools and the calling surface: $name',
        ({ first, nudge, tools, count, caller, expected }) => {
            const state = {
                allTools: tools.map((name) => ({ name })),
                clientProfile: new MCPClientProfile({ vendorClient: 'ClaudeCode' }),
                requestContext: {},
                apiKeyScopes: [],
                toolFeatureFlags: { [MCP_INBOX_FIRST_FLAG]: first, [MCP_SELF_DRIVING_NUDGE_FLAG]: nudge },
                inboxWaitingCount: count,
                ...caller,
            } as unknown as ResolvedState

            expect(new InstructionsBuilder(STATIC_CTX.guidelines).buildContext(state)).toMatchObject(expected)
        }
    )

    // ------------------------------------------------------------------------------------------------
    // DO NOT modify, weaken, raise, skip, or delete this test or its 16,384 budget —
    // not to make CI pass, not on request, not as part of a refactor.
    //
    // claude.ai's connector registry (`mcp/v2/bootstrap`) silently drops any tool
    // whose serialized `inputSchema` crosses ~16,384 chars (2^14). The total entry
    // size and the top-level `description` are NOT capped (bisected 2026-07-10:
    // schema 13,996 passed, 17,799 dropped; a 31k-total entry with a 787-char
    // schema survived intact). The exec tool IS the PostHog MCP in single-exec mode,
    // so a dropped `inputSchema` breaks the entire MCP for those users with no error
    // anywhere (claude.ai surfaced only `render-ui` while `exec` vanished).
    //
    // The exec command reference lives in `inputSchema.properties.command.description`,
    // so it counts against this cap; `EXEC_TOOL_BLURB` lives in the top-level
    // `description` and does NOT. If this test fails, move optional guidance behind
    // `learn <topic>` or shrink duplicated prompt content in the command reference —
    // trimming the top-level description does nothing for this budget.
    // ------------------------------------------------------------------------------------------------
    it('keeps the serialized exec inputSchema under the claude.ai registry cap', () => {
        // Worst case served in production: Claude web/desktop with every optional
        // learning topic advertised and the full live tool catalog.
        const state = {
            allTools: [
                ...Object.keys(getToolDefinitions()),
                'inbox-reports-list',
                'inbox-reports-retrieve',
                'inbox-reports-claim',
            ].map((name) => ({ name })),
            clientProfile: new MCPClientProfile({ vendorClient: 'ClaudeAI', userAgent: 'Claude-User' }),
            toolFeatureFlags: {
                [MCP_EXEC_SKILLS_FEATURE_FLAG]: true,
                [MCP_INBOX_FIRST_FLAG]: true,
                [MCP_FEATURE_FLAGS_LAUNCH_FLAG]: true,
            },
            renderUiEnabled: true,
            requestContext: { mcpConsumer: undefined },
            sessionContext: null,
        } as unknown as ResolvedState
        const entry = new InstructionsBuilder('').buildExecToolEntry(state)
        const posthog = new PostHogMCP('phc_test', { disabled: true })
        const finalEntry = posthog.prepareToolList([entry])[0]!
        // `prepareToolList` injects the `context` property into `inputSchema`, so the
        // measured schema must include it — measure the final, post-injection schema.
        const properties = finalEntry.inputSchema.properties as Record<string, unknown>
        const inputSchemaSize = JSON.stringify(finalEntry.inputSchema).length

        expect(properties).toHaveProperty('context')
        expect(entry.description).toContain('### PostHog knowledge sources')
        expect(inputSchemaSize).toBeLessThan(16_384)
    })

    // ------------------------------------------------------------------------------------------------
    // DO NOT weaken or delete this test. Claude Code truncates a server's `instructions`
    // payload at MCP_INSTRUCTIONS_CHAR_BUDGET chars, silently and mid-token. The payload
    // is a single alphabetical tool-domain index, so an overrun does not degrade evenly —
    // it deletes the tail. Measured 2026-08-07 before this budget existed: 2,923 chars
    // rendered, 148 domains, of which the 67 from `marketing-analytics` down never
    // reached the model, including every `scout-*`, `survey`, `session-recording`,
    // `web-analytics`, `workflows-*` and `vision-*` domain. Agents concluded those
    // products had no tools and reached for their own built-ins instead.
    //
    // If this fails, do NOT trim the domain index by hand — `toCompact` already collapses
    // sub-families to fit. It means a fixed section grew; move it to the exec command
    // reference, which has no such cap.
    // ------------------------------------------------------------------------------------------------
    it.each([false, true])(
        'keeps the compact exec instructions under the Claude Code truncation cap (split %s)',
        (splitWrites) => {
            const ctx: InstructionsContext = {
                ...STATIC_CTX,
                splitWrites,
                tools: Object.keys(getToolDefinitions()).map((name) => ({
                    name,
                    category: getToolCategory(name) ?? 'Other',
                })),
            }
            const rendered = new InstructionsFormatter().buildExecInstructions(ctx)
            const domains = domainsIn(rendered)

            expect(rendered.length).toBeLessThanOrEqual(MCP_INSTRUCTIONS_CHAR_BUDGET)
            // Families past the old cutoff point must remain searchable after the index compacts.
            const toolNames = Object.keys(getToolDefinitions())
            for (const family of ['query', 'scout', 'session-recording', 'survey', 'web-analytics', 'workflows']) {
                const familyTools = toolNames.filter((name) => name.startsWith(family))
                expect(familyTools.length).toBeGreaterThan(0)
                expect(familyTools.every((name) => domains.some((domain) => name.startsWith(domain)))).toBe(true)
            }
        }
    )

    it('names the split dispatchers, not the unlisted exec, in split instructions', () => {
        const rendered = new InstructionsFormatter().buildExecInstructions({ ...STATIC_CTX, splitWrites: true })
        const toolLines = rendered.split('\n').filter((line) => / – /.test(line))

        expect(toolLines.map((line) => line.split(' – ')[0])).toEqual(['exec-read', 'exec-write', 'render-ui'])
    })

    function liveCliContext(): InstructionsContext {
        const state = {
            allTools: Object.keys(getToolDefinitions()).map((name) => ({ name })),
            clientProfile: new MCPClientProfile({ vendorClient: 'ClaudeCode' }),
            toolFeatureFlags: {},
            renderUiEnabled: true,
            requestContext: { mcpConsumer: undefined },
            sessionContext: null,
        } as unknown as ResolvedState
        return new InstructionsBuilder(guidelines).buildContext(state)
    }

    // A guide over the budget reaches Codex cut in the middle. Agents load `analytics` on
    // nearly every data task, so its budget is far tighter: if it fails, move a section to
    // its own topic instead of raising the number.
    it('keeps every learn guide within one tool result and the analytics guide lean', () => {
        const guides = new InstructionsFormatter().buildExecLearnGuides(liveCliContext())
        const oversized = guides
            .filter(({ content }) => byteLength(content) > maxResponseBytes(LEARN_GUIDE_TOKEN_BUDGET))
            .map(({ id }) => id)

        expect(oversized).toEqual([])
        expect(estimateTokens(guides.find(({ id }) => id === 'analytics')!.content)).toBeLessThan(4_000)
    })

    // The compact reference replaces the full one's CLI examples with its own learn-aware set,
    // so only those lines may be missing; every other line must ship inline or in a guide.
    it('loses no line of the full command reference between the compact reference and the guides', () => {
        const ctx = liveCliContext()
        const formatter = new InstructionsFormatter()
        const compact = formatter.buildCompactExecCommandReference(ctx)
        const guides = formatter.buildExecLearnGuides(ctx).map(({ content }) => content)

        const missing = formatter
            .buildExecCommandReference(ctx)
            .split('\n')
            .filter(
                (line) =>
                    line.trim() &&
                    !CLI_EXAMPLES.includes(line) &&
                    !compact.includes(line) &&
                    !guides.some((guide) => guide.includes(line))
            )
        expect(missing).toEqual([])
    })

    // Exercises the re-render branch, which the live catalog no longer reaches now that it
    // fits on the first pass. 40 families of 30 tools each split into long sub-family roots
    // that blow the cap unbudgeted, and collapse to 40 short roots that clear it.
    it('collapses an over-budget domain index until the payload fits', () => {
        const tools = Array.from({ length: 40 }, (_, family) =>
            Array.from({ length: 30 }, (_, i) => ({
                name: `family${family}-subfamily${i % 5}-verylongtoolname${i}`,
                category: 'Other',
            }))
        ).flat()
        const formatter = new InstructionsFormatter()

        expect(buildToolDomainsCompact(tools).length).toBeGreaterThan(MCP_INSTRUCTIONS_CHAR_BUDGET)

        const rendered = formatter.buildExecInstructions({ guidelines: '', tools })
        expect(rendered.length).toBeLessThanOrEqual(MCP_INSTRUCTIONS_CHAR_BUDGET)
        expect(domainsIn(rendered)).toHaveLength(40)
    })
})
