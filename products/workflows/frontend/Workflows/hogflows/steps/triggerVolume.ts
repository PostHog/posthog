import { matchingFiltersToPropertyGroup } from 'scenes/hog-functions/filters/matchingFilters'

import { setLatestVersionsOnQuery } from '~/queries/schema/query-versions'
import { EventsNode, NodeKind, TrendsQuery } from '~/queries/schema/schema-general'
import { BaseMathType, ChartDisplayType } from '~/types'

import { HogFlowAction } from '../types'

type TriggerAction = Extract<HogFlowAction, { type: 'trigger' }>

export type EventTriggerFilters = Extract<TriggerAction['config'], { type: 'event' }>['filters']

export const TRIGGER_VOLUME_DAYS = 7

export const DEFAULT_AI_TASKS_PER_WORKFLOW_PER_DAY = 100

const AI_TASK_TEMPLATE_ID = 'template-posthog-create-task'
const SCOUT_TEMPLATE_ID = 'template-posthog-run-scout'
const VISION_SCAN_TEMPLATE_ID = 'template-posthog-replay-vision'

export const DEFAULT_VISION_SCANS_PER_WORKFLOW_PER_DAY = 100

function countStepsOfTemplate(workflow: { actions?: HogFlowAction[] } | null | undefined, templateId: string): number {
    return (workflow?.actions ?? []).filter(
        (action) => action.type === 'function' && action.config.template_id === templateId
    ).length
}

export function countAiTaskSteps(workflow?: { actions?: HogFlowAction[] } | null): number {
    return countStepsOfTemplate(workflow, AI_TASK_TEMPLATE_ID)
}

export function countScoutSteps(workflow?: { actions?: HogFlowAction[] } | null): number {
    return countStepsOfTemplate(workflow, SCOUT_TEMPLATE_ID)
}

export function countVisionScanSteps(workflow?: { actions?: HogFlowAction[] } | null): number {
    return countStepsOfTemplate(workflow, VISION_SCAN_TEMPLATE_ID)
}

export function exceedsAiTaskLimit(peakPerDay: number, taskSteps: number): boolean {
    return taskSteps > 0 && peakPerDay * taskSteps > DEFAULT_AI_TASKS_PER_WORKFLOW_PER_DAY
}

export function eventTriggerVolumeFilters(action: HogFlowAction): EventTriggerFilters | null {
    if (action.type !== 'trigger' || action.config.type !== 'event') {
        return null
    }
    const filters = action.config.filters ?? {}
    const configured =
        (filters.events?.length ?? 0) > 0 || (filters.actions?.length ?? 0) > 0 || (filters.properties?.length ?? 0) > 0
    return configured ? filters : null
}

export function eventTriggerVolumeQuery(filters: EventTriggerFilters): TrendsQuery {
    return setLatestVersionsOnQuery({
        kind: NodeKind.TrendsQuery,
        filterTestAccounts: filters.filter_test_accounts,
        series: [
            {
                kind: NodeKind.EventsNode,
                event: null,
                name: 'All events',
                math: BaseMathType.TotalCount,
            } satisfies EventsNode,
        ],
        properties: matchingFiltersToPropertyGroup(filters),
        interval: 'day',
        dateRange: {
            date_from: `-${TRIGGER_VOLUME_DAYS}d`,
            date_to: '-1d',
        },
        trendsFilter: {
            display: ChartDisplayType.ActionsBar,
        },
        modifiers: {
            personsOnEventsMode: 'person_id_no_override_properties_on_events',
        },
    })
}
