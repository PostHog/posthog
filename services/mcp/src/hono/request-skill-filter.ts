import { isSkillServed, type ServedSkills } from '@/skills/served-skills'
import type { SkillCatalog } from '@/skills/skill-catalog'

import { getEffectiveMCPClientContext } from './mcp-context'
import type { ResolvedState } from './request-state-resolver'

export type SkillPredicate = (name: string) => boolean

export function servedSkillFilter(state: ResolvedState, served: ServedSkills): SkillPredicate {
    const consumer = getEffectiveMCPClientContext(state.requestContext, state.sessionContext).mcpConsumer
    return (name) => isSkillServed(name, { featureFlags: state.toolFeatureFlags, consumer }, served)
}

export function servedSkillCatalog(
    catalog: SkillCatalog | undefined,
    state: ResolvedState,
    served: ServedSkills
): SkillCatalog | undefined {
    return catalog?.filter(servedSkillFilter(state, served))
}
