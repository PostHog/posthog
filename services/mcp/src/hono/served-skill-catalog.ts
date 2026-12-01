import { isSkillServed } from '@/skills/served-skills'
import type { SkillCatalog } from '@/skills/skill-catalog'

import { MCP_SERVED_SKILLS_LIST_FLAG } from './constants'
import { getEffectiveMCPClientContext } from './mcp-context'
import type { ResolvedState } from './request-state-resolver'

export type SkillPredicate = (name: string) => boolean

// Undefined while the served-list flag is off: the caller then gets every skill in the catalog.
export function servedSkillFilter(state: ResolvedState): SkillPredicate | undefined {
    if (state.toolFeatureFlags?.[MCP_SERVED_SKILLS_LIST_FLAG] !== true) {
        return undefined
    }
    const consumer = getEffectiveMCPClientContext(state.requestContext, state.sessionContext).mcpConsumer
    return (name) => isSkillServed(name, { featureFlags: state.toolFeatureFlags, consumer })
}

export function servedSkillCatalog(catalog: SkillCatalog | undefined, state: ResolvedState): SkillCatalog | undefined {
    const isServed = servedSkillFilter(state)
    return catalog && isServed ? catalog.filter(isServed) : catalog
}
