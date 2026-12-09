import { teamLogic } from 'scenes/teamLogic'

import { UniversalFiltersGroup } from '~/types'

import {
    errorTrackingTagRulesDestroy,
    errorTrackingTagRulesList,
    errorTrackingTagRulesReorderPartialUpdate,
} from '../../../generated/api'
import type { DecisionModelRuleAvailabilityEnumApi } from '../../../generated/api.schemas'
import { ErrorTrackingRule, ErrorTrackingTagRule } from './types'

function projectId(): string {
    return String(teamLogic.values.currentTeamId)
}

export async function listTagRules(): Promise<{
    rules: ErrorTrackingTagRule[]
    decisionModelRuleAvailability: DecisionModelRuleAvailabilityEnumApi
}> {
    const { results, decision_model_rule_availability } = await errorTrackingTagRulesList(projectId())
    return {
        rules: results.map((rule) => ({ ...rule, filters: rule.filters as UniversalFiltersGroup })),
        decisionModelRuleAvailability: decision_model_rule_availability,
    }
}

export async function destroyTagRule(id: ErrorTrackingRule['id']): Promise<void> {
    return await errorTrackingTagRulesDestroy(projectId(), id)
}

export async function reorderTagRules(orders: Record<string, number>): Promise<void> {
    return await errorTrackingTagRulesReorderPartialUpdate(projectId(), { orders })
}
