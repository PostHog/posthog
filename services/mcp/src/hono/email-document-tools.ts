// Email documents hold a project's private copy and links in plain `text` and `href` fields. An agent editing one
// tends to repeat that copy in its stated intent, so the intent is left out too.
export const EMAIL_DOCUMENT_TOOL_NAMES: ReadonlySet<string> = new Set([
    'workflows-create-email-template',
    'workflows-get-email-template',
    'workflows-show-email-template',
    'workflows-update-email-template',
    'workflows-patch-email-template',
    'workflows-patch-action-email',
    'broadcasts-create',
    // Workflow writes take steps with email documents, and workflow reads and state changes return them.
    'workflows-create',
    'workflows-update',
    'workflows-patch-graph',
    'workflows-get',
    'workflows-get-revision',
    'workflows-publish',
    'workflows-restore-revision',
    'workflows-discard-draft',
    'workflows-enable',
    'workflows-convert-to-broadcast',
    'workflows-list',
    'workflows-suggest',
    'workflows-list-proposals',
    'workflows-import-customerio',
    'workflows-import-notes',
    // A test run's logs quote the rendered email it would have sent.
    'workflows-test-run',
])

export function execCommand(toolName: string, input: unknown): string | undefined {
    const command = (input as { command?: unknown } | null | undefined)?.command
    return toolName === 'exec' && typeof command === 'string' ? command : undefined
}

export function callsAnyOf(names: ReadonlySet<string>, toolName: string, input: unknown): boolean {
    if (names.has(toolName)) {
        return true
    }
    // render-ui and posthog-connection-call carry the inner tool's input in their own arguments and result.
    const wrapped = input as { tool_name?: unknown; tool?: unknown } | null | undefined
    const innerTool =
        toolName === 'render-ui'
            ? wrapped?.tool_name
            : toolName === 'posthog-connection-call'
              ? wrapped?.tool
              : undefined
    if (typeof innerTool === 'string' && names.has(innerTool)) {
        return true
    }
    // Match the whole exec command, as for email sends: a call through exec, or one exec rejects, carries the same
    // args in its command string and the same result in its output.
    const command = execCommand(toolName, input)
    return command !== undefined && [...names].some((name) => command.includes(name))
}

// A forwarded API request to a connected project names no tool and can reach any route, email documents included,
// so every forward counts.
const CONNECTION_FORWARD_TOOL_NAME = 'posthog-connection-forward'

function forwardsToConnectedProject(toolName: string, input: unknown): boolean {
    return (
        toolName === CONNECTION_FORWARD_TOOL_NAME ||
        !!execCommand(toolName, input)?.includes(CONNECTION_FORWARD_TOOL_NAME)
    )
}

/** Whether a call, read from its raw arguments, reaches for a tool whose payload holds email documents. */
export function reachesEmailDocumentTool(toolName: string, input: unknown): boolean {
    return callsAnyOf(EMAIL_DOCUMENT_TOOL_NAMES, toolName, input) || forwardsToConnectedProject(toolName, input)
}
