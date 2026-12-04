import { POSTHOG_META_KEY, type ToolMeta } from '@/tools/types'

interface RosterTool {
    name: string
    _meta?: ToolMeta | undefined
}

export function runsQueryKind(tool: RosterTool | undefined, kind: string): boolean {
    return tool?._meta?.[POSTHOG_META_KEY]?.queryKinds?.includes(kind) === true
}

/** The tool in `tools` that runs `kind`. A tool that runs only that kind wins over one that runs several. */
export function queryToolFor<T extends RosterTool>(tools: readonly T[], kind: string): T | undefined {
    const runners = tools.filter((tool) => runsQueryKind(tool, kind))
    return runners.find((tool) => !tool._meta?.[POSTHOG_META_KEY]?.queryArgument) ?? runners[0]
}

/** The arguments that make `tool` run `query` as `kind`. */
export function queryToolArgs(tool: RosterTool, kind: string, query: Record<string, unknown>): Record<string, unknown> {
    const argument = tool._meta?.[POSTHOG_META_KEY]?.queryArgument
    return argument ? { [argument]: { ...query, kind } } : query
}
