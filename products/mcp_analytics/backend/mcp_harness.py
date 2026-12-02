"""Canonical harness (MCP client) labelling, shared by every backend query runner.

A "harness" is the friendly product label for the MCP client that made a call —
"Claude Agent SDK", "OpenAI Codex", "Cursor", … An event carries only raw,
self-reported identity signals; resolving them to a label is a two-step,
query-time computation:

  1. Resolve a normalized token from the strongest available signal, over exactly
     three properties — the ones the `@posthog/mcp` / `posthog.mcp` SDK schemas can
     emit: the x-anthropic-client vendor header (`$mcp_vendor_client`, with the
     legacy server-stamped `mcp_vendor_client` as a fallback for historical rows),
     then Claude Code's User-Agent surface, then the PostHog Wizard User-Agent, then the
     User-Agents in `_UA_FIRST_PRODUCTS`, then the clientInfo.name (`$mcp_client_name`),
     then the generic User-Agent product token (`$mcp_client_user_agent`) — `HARNESS_TOKEN_SQL`.
  2. Bucket that token into a customer label — `harness_label_sql` when the result must
     stay inside `HARNESS_LABELS`, or `harness_label_or_token_sql` when an unrecognized
     client is better named by its own self-report than collapsed into "Other".

Read the token, never a raw property: `$mcp_client_name` is absent on every call that
isn't the session's `initialize`, so anything grouping on it alone leaves the bulk of
traffic unattributed.

This module is the single source of truth for harness classification. HogQL exposes its
result as the `$virt_mcp_harness` event property, so SQL, docs and skills select that
property instead of copying the logic. `products/mcp_analytics/frontend/dashboard/harnessRegistry.ts`
keeps only a label-to-logo/colour map (`HARNESS_BY_LABEL`) keyed by the labels this module
emits. A label with no entry there gets the generic "Other harnesses" mark, so give each
new label an entry.

Because the token appears many times in the bucketing `multiIf`, callers compute
it once as a column (`{HARNESS_TOKEN_SQL} AS h`, or `argMax(..., timestamp)` for a
per-session value) and pass that column name to `harness_label_sql` — never inline
the token into the `multiIf`. `token_col` is always a SQL identifier the caller
controls, never request input.
"""

from collections.abc import Sequence

from posthog.hogql.escape_sql import escape_hogql_string

from products.mcp_analytics.backend.facade.contracts import CustomHarnessRule

_PROPERTY_INPUTS = (
    "toString(properties.$mcp_vendor_client)",
    "toString(properties.mcp_vendor_client)",
    "toString(properties.$mcp_client_user_agent)",
    "toString(properties.$mcp_client_name)",
)

HARNESS_INPUT_COLUMNS = ("harness_vendor", "harness_vendor_legacy", "harness_user_agent", "harness_client_name")

HARNESS_INPUTS_SQL = ", ".join(
    f"{value} AS {column}" for value, column in zip(_PROPERTY_INPUTS, HARNESS_INPUT_COLUMNS, strict=True)
)

# Prefer these User-Agents because the client name can identify a shared transport or SDK.
_UA_FIRST_PRODUCTS = ("grok", "kimchi", "devin", "cloudflare-mcp-portal", "opencode")


def _raw_token_sql(vendor: str, vendor_legacy: str, user_agent: str, client_name: str) -> str:
    # Leading product token of the User-Agent, e.g. "claude-code" from "claude-code/2.1.x (cli)".
    ua_product = f"extract({user_agent}, '^([^/]+)')"

    # Product token + first parenthetical (the surface) with the version dropped,
    # e.g. "claude-code cli", "openai-mcp chatgpt". Used both gated to claude-code
    # (step 2, to keep the CLI/SDK/IDE split) and as the generic fallback (step 4).
    ua_token = f"trim(concat({ua_product}, ' ', extract({user_agent}, '[(]([^,)]+)')))"

    # The x-anthropic-client vendor header, coalesced across both wire keys it is
    # captured under: `$mcp_vendor_client` (the SDK name) and the unprefixed
    # `mcp_vendor_client` (PostHog's own server). The unprefixed arm is load-bearing,
    # not cosmetic: rows carrying only it often self-report a wrong clientInfo.name
    # (Claude Code as "Anthropic/ClaudeAI"), so without it they misattribute.
    vendor_header = f"lower(coalesce(nullIf({vendor}, ''), nullIf({vendor_legacy}, '')))"

    ua_first = " OR ".join(f"startsWith(lower({ua_product}), '{product}')" for product in _UA_FIRST_PRODUCTS)

    return f"""coalesce(
    multiIf(
        -- The header is captured verbatim and its value arrives in both spellings
        -- ('ClaudeCode' and 'claude-code'), so each vendor matches both.
        {vendor_header} IN ('claudecode', 'claude-code'), 'claude-code',
        {vendor_header} IN ('claudeai', 'claude-ai'), 'claude-ai',
        {vendor_header} = 'cowork', 'cowork',
        {vendor_header} IN ('claudedesign', 'claude-design'), 'claude-design',
        {vendor_header} IN ('claudeartifacts', 'claude-artifacts'), 'claude-artifacts',
        NULL
    ),
    if(lower({ua_product}) = 'claude-code', {ua_token}, NULL),
    -- The Wizard runs on pi and reports pi-mcp's `pi-mcp-posthog`. Its UA product
    -- token is the bare "posthog", which PostHog's SDKs share, so match the full prefix.
    if(startsWith(lower({user_agent}), 'posthog/wizard'), 'posthog-wizard', NULL),
    if({ua_first}, {ua_token}, NULL),
    nullIf(nullIf({client_name}, ''), 'mcp'),
    nullIf({ua_token}, ''),
    ''
)"""


def _token_sql(raw_token: str) -> str:
    # The normalized token: lower-cased first, then the "(via mcp-remote …)" proxy
    # suffix stripped and trimmed, matching categorizeHarness's normalization so the
    # bucketing comparisons below are case- and proxy-insensitive. Lower-casing before
    # the strip keeps the pattern case-flag-free; the doubled backslashes survive HogQL
    # string parsing to reach RE2 as `\s` / `\(`.
    return f"trim(replaceRegexpAll(lower({raw_token}), '\\\\s*\\\\(via mcp-remote[^)]*\\\\)\\\\s*', ''))"


def _display_name_sql(raw_token: str) -> str:
    # The same resolution and proxy-suffix strip, but with the client's own capitalization
    # intact, so an unrecognized client can be shown under the name it actually reported
    # rather than a lower-cased one. Matching still uses the token above; this is display
    # only. `(?i)` does the case-insensitive strip that `lower()` made unnecessary there.
    return f"trim(replaceRegexpAll({raw_token}, '(?i)\\\\s*\\\\(via mcp-remote[^)]*\\\\)\\\\s*', ''))"


HARNESS_TOKEN_SQL = _token_sql(_raw_token_sql(*_PROPERTY_INPUTS))
HARNESS_DISPLAY_NAME_SQL = _display_name_sql(_raw_token_sql(*_PROPERTY_INPUTS))

HARNESS_TOKEN_FROM_INPUTS_SQL = _token_sql(_raw_token_sql(*HARNESS_INPUT_COLUMNS))
HARNESS_DISPLAY_NAME_FROM_INPUTS_SQL = _display_name_sql(_raw_token_sql(*HARNESS_INPUT_COLUMNS))

# Shown by `harness_label_or_token_sql` when an event carries no identity signal at
# all — not a client anyone runs, unlike every other label this module emits.
UNIDENTIFIED_HARNESS_LABEL = "Unidentified client"

# Tokens are self-reported and unbounded; cap one before it can widen a grouping key.
_MAX_TOKEN_LABEL_LENGTH = 200


def harness_label_sql(token_col: str = "h", custom_rules: Sequence[CustomHarnessRule] = ()) -> str:
    """Bucket a normalized harness token column into a customer label.

    Every unrecognized token collapses into "Other", so the result is always one of
    `HARNESS_LABELS` or a team's custom rule names. A custom rule is tried before the built-in
    buckets, so a team can also rename a built-in client. Callers that aggregate labels into a per-row array need that
    bound; callers that rank a top-N list should prefer `harness_label_or_token_sql`,
    which names an unrecognized client instead of discarding it.

    `token_col` is the name of a column already holding `HARNESS_TOKEN_SQL`
    (or an argMax of it) — pass the alias, not the token expression itself.
    Surface-specific entries are listed before the generic prefix matches so
    `find`-style first-match precedence matches the frontend registry order.
    """
    return _label_multi_if(token_col, "'Other'", custom_rules)


def harness_label_or_token_sql(
    token_col: str = "h", display_col: str = "client_display", custom_rules: Sequence[CustomHarnessRule] = ()
) -> str:
    """Same bucketing as `harness_label_sql`, but names unrecognized clients verbatim.

    An unrecognized token is not noise — it is the client's own self-reported name
    (for example, "example-unrecognized-mcp"), which is strictly more
    useful in a ranked list of callers than "Other". `display_col` holds
    `HARNESS_DISPLAY_NAME_SQL` so that name keeps its own capitalization; matching still
    happens on the lower-cased `token_col`. The name is event-supplied and unbounded, so
    it is capped before it can reach a grouping key. Only a genuinely identity-free event
    (the empty token) falls through to a placeholder.

    Unlike `harness_label_sql`, the result is NOT confined to `HARNESS_LABELS` — never
    use this where labels accumulate into an array or an unbounded GROUP BY.
    """
    if not display_col.isidentifier():
        raise ValueError(f"display_col must be a SQL identifier, got {display_col!r}")
    fallback = (
        f"if({token_col} = '', '{UNIDENTIFIED_HARNESS_LABEL}', substring({display_col}, 1, {_MAX_TOKEN_LABEL_LENGTH}))"
    )
    return _label_multi_if(token_col, fallback, custom_rules)


def custom_arms_sql(token_col: str, custom_rules: Sequence[CustomHarnessRule]) -> str:
    # Rule fields are team-supplied. They are escaped here and also restricted to a safe character set on save.
    return "".join(
        f"position({token_col}, {escape_hogql_string(rule.pattern.lower())}) > 0, {escape_hogql_string(rule.name)},\n        "
        for rule in custom_rules
    )


def _label_multi_if(token_col: str, fallback_sql: str, custom_rules: Sequence[CustomHarnessRule] = ()) -> str:
    """The shared bucketing `multiIf`, parameterized by its final (else) arm.

    `token_col` is interpolated into SQL, so it must be a bare identifier — never
    request input. The guard makes that impossible to violate by accident.
    """
    if not token_col.isidentifier():
        raise ValueError(f"token_col must be a SQL identifier, got {token_col!r}")
    return f"""multiIf(
        {custom_arms_sql(token_col, custom_rules)}{token_col} = 'claude-code claude-desktop', 'Claude Desktop',
        {token_col} = 'claude-code claude-vscode', 'Claude Code (VS Code)',
        startsWith({token_col}, 'claude-code sdk'), 'Claude Agent SDK',
        startsWith({token_col}, 'claude-code'), 'Claude Code',
        {token_col} IN ('claude-ai', 'anthropic/claudeai', 'claude-user'), 'Claude.ai',
        {token_col} = 'anthropic/api', 'Anthropic API',
        {token_col} = 'cowork', 'Cowork',
        {token_col} = 'claude-design', 'Claude Design',
        {token_col} IN ('claude-artifacts', 'claudeartifacts'), 'Claude Artifacts',
        {token_col} = 'openai-mcp chatgpt', 'ChatGPT',
        {token_col} = 'openai-mcp agent builder', 'OpenAI Agent Builder',
        {token_col} = 'openai-mcp responses api', 'OpenAI Responses API',
        -- Codex reports itself two ways: `codex-mcp-client` as its clientInfo.name, and
        -- the `openai-mcp/… (Codex)` User-Agent surface. The surface has to be matched
        -- before the generic `openai-mcp` prefix below, and the `codex` prefix further
        -- down can never catch it, so both spellings need their own branch.
        {token_col} = 'openai-mcp codex', 'OpenAI Codex',
        startsWith({token_col}, 'openai-mcp'), 'OpenAI',
        startsWith({token_col}, 'codex'), 'OpenAI Codex',
        startsWith({token_col}, 'grok'), 'Grok',
        startsWith({token_col}, 'cursor'), 'Cursor',
        startsWith({token_col}, 'visual studio code'), 'VS Code',
        {token_col} = 'windsurf', 'Windsurf',
        startsWith({token_col}, 'replit'), 'Replit',
        startsWith({token_col}, 'lovable'), 'Lovable',
        {token_col} = 'manus', 'Manus',
        {token_col} = 'coderabbit', 'CodeRabbit',
        startsWith({token_col}, 'notion'), 'Notion',
        startsWith({token_col}, 'linear'), 'Linear',
        position({token_col}, 'librechat') > 0, 'LibreChat',
        {token_col} = 'pi' OR startsWith({token_col}, 'pi-client'), 'Pi',
        {token_col} IN ('omp', 'omp-coding-agent'), 'Oh My Pi',
        startsWith({token_col}, 'kimchi'), 'Kimchi',
        startsWith({token_col}, 'antigravity'), 'Antigravity',
        {token_col} = 'poke', 'Poke',
        {token_col} = 'opencode', 'opencode',
        startsWith({token_col}, 'kiro'), 'Kiro',
        startsWith({token_col}, 'desktop-commander'), 'Desktop Commander',
        -- PostHog's own CLI (`services/mcp/src/cli/context.ts` hard-codes this name).
        -- It is a wrapper, not a terminal client: agents are told to shell out to it by
        -- the AGENTS.md snippet it installs, and it forwards no identity for whoever
        -- invoked it, so these calls can only ever be attributed to the CLI itself.
        {token_col} = 'posthog-cli', 'PostHog CLI',
        {token_col} = 'posthog-wizard', 'PostHog Wizard',
        {token_col} = 'posthog-webmcp', 'PostHog WebMCP',
        {token_col} = 'posthog-harness-mcp', 'PostHog Harness',
        startsWith({token_col}, 'devin'), 'Devin',
        startsWith({token_col}, 'amp-'), 'Amp',
        startsWith({token_col}, 'copilot-cli'), 'Copilot CLI',
        startsWith({token_col}, 'gemini-cli'), 'Gemini CLI',
        startsWith({token_col}, 'openclaw'), 'OpenClaw',
        {token_col} = 'hermes-agent', 'Hermes Agent',
        {token_col} = 'mcporter', 'MCPorter',
        {token_col} IN ('executor-mcp', 'executor-apps'), 'Executor',
        {token_col} = 'paperclip', 'Paperclip',
        startsWith({token_col}, 'perplexity'), 'Perplexity',
        startsWith({token_col}, 'cloudflare-mcp-portal'), 'Cloudflare MCP Portal',
        -- SDK defaults: a client built on an SDK that never set its own name. The Python
        -- SDK reports clientInfo.name "mcp", which the token skips for its httpx UA.
        {token_col} = 'ai-sdk-mcp-client', 'Vercel AI SDK',
        {token_col} = '@langchain/mcp-adapters', 'LangChain',
        startsWith({token_col}, 'python-httpx'), 'Python MCP SDK',
        {token_col} = 'rmcp', 'Rust MCP SDK',
        {fallback_sql}
    )"""


# Every customer label `harness_label_sql` can emit. A unit test asserts this tuple
# stays in step with the multiIf branches; the frontend registry's logo/colour keys
# are cross-checked against it when the dashboard is rewired onto this runner.
# `harness_label_or_token_sql` can also emit a raw token or UNIDENTIFIED_HARNESS_LABEL.
HARNESS_LABELS: tuple[str, ...] = (
    "Claude Desktop",
    "Claude Code (VS Code)",
    "Claude Agent SDK",
    "Claude Code",
    "Claude.ai",
    "Anthropic API",
    "Cowork",
    "Claude Design",
    "Claude Artifacts",
    "ChatGPT",
    "OpenAI Agent Builder",
    "OpenAI Responses API",
    "OpenAI",
    "OpenAI Codex",
    "Grok",
    "Cursor",
    "VS Code",
    "Windsurf",
    "Replit",
    "Lovable",
    "Manus",
    "CodeRabbit",
    "Notion",
    "Linear",
    "LibreChat",
    "Pi",
    "Oh My Pi",
    "Kimchi",
    "Antigravity",
    "Poke",
    "opencode",
    "Kiro",
    "Desktop Commander",
    "PostHog CLI",
    "PostHog Wizard",
    "PostHog WebMCP",
    "PostHog Harness",
    "Devin",
    "Amp",
    "Copilot CLI",
    "Gemini CLI",
    "OpenClaw",
    "Hermes Agent",
    "MCPorter",
    "Executor",
    "Paperclip",
    "Perplexity",
    "Cloudflare MCP Portal",
    "Vercel AI SDK",
    "LangChain",
    "Python MCP SDK",
    "Rust MCP SDK",
    "Other",
)

# Client names the classifier keeps as they are, but that the frontend shows with a brand mark
# (`HARNESS_BY_LABEL` in harnessRegistry.ts). A frontend test pins that map to these two tuples.
MARKED_CLIENT_NAMES: tuple[str, ...] = ("PostHog AI", "Slack")
