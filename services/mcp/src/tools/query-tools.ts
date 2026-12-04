import { POSTHOG_META_KEY, type ToolMeta } from '@/tools/types'

interface RosterTool {
    name: string
    _meta?: ToolMeta | undefined
}

function runsQueryKind(tool: RosterTool | undefined, kind: string): boolean {
    return tool?._meta?.[POSTHOG_META_KEY]?.queryKinds?.includes(kind) === true
}

/** The tool in `tools` that runs `kind`. A tool that runs only that kind wins over one that runs several. */
export function queryToolFor<T extends RosterTool>(tools: readonly T[], kind: string): T | undefined {
    const runners = tools.filter((tool) => runsQueryKind(tool, kind))
    return runners.find((tool) => !tool._meta?.[POSTHOG_META_KEY]?.queryArgument) ?? runners[0]
}

export function queryToolArgs(tool: RosterTool, kind: string, query: Record<string, unknown>): Record<string, unknown> {
    const argument = tool._meta?.[POSTHOG_META_KEY]?.queryArgument
    return argument ? { [argument]: { ...query, kind } } : query
}

export function calledQueryKind(
    tool: RosterTool | undefined,
    args: Record<string, unknown> | undefined
): string | undefined {
    const meta = tool?._meta?.[POSTHOG_META_KEY]
    const kind = meta?.queryArgument
        ? (args?.[meta.queryArgument] as { kind?: unknown } | undefined)?.kind
        : meta?.queryKinds?.[0]
    return typeof kind === 'string' ? kind : undefined
}
