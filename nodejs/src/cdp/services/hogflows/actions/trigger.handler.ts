import { DateTime } from 'luxon'

import {
    DWH_SOURCE_TABLE_PROPERTY,
    GITHUB_EVENT_RECEIVED_EVENT,
    HogFlowAction,
    SLACK_MESSAGE_RECEIVED_EVENT,
    getInternalEventFilterEventIds,
    isRowScopedTrigger,
    rowScopedTriggerTypeForEvent,
} from '~/cdp/schema/hogflow'
import { filterFunctionInstrumented } from '~/cdp/utils/hog-function-filtering'

import { findContinueAction } from '../hogflow-utils'
import { ActionHandler, ActionHandlerOptions, ActionHandlerResult } from './action.interface'

export interface SlackAppLookup {
    getMany(
        integrationIds: number[]
    ): Promise<Record<number, { team_id: number; config?: { app_id?: string | null } } | null>>
}

export class TriggerHandler implements ActionHandler {
    constructor(private integrationManager: SlackAppLookup) {}

    async execute({
        invocation,
        action,
        result,
    }: ActionHandlerOptions<Extract<HogFlowAction, { type: 'trigger' }>>): Promise<ActionHandlerResult> {
        const trigger = action.config
        const event = invocation.state.event

        if (trigger.type === 'internal-event') {
            const eventIds = getInternalEventFilterEventIds(trigger.filters)
            if (!eventIds) {
                result.logs.push({
                    level: 'info',
                    timestamp: DateTime.now(),
                    message:
                        "This trigger's filters do not name any internal events, so no event would trigger this workflow.",
                })
                return { finished: true, skipped: true }
            }
            if (!event?.event || !eventIds.includes(event.event)) {
                result.logs.push({
                    level: 'info',
                    timestamp: DateTime.now(),
                    message: `This workflow triggers on '${eventIds.join("', '")}' events. A '${event?.event}' event would not trigger this workflow.`,
                })
                return { finished: true, skipped: true }
            }

            if (
                event.event === SLACK_MESSAGE_RECEIVED_EVENT &&
                (await this.isOwnSlackMessage(event.properties, invocation.teamId))
            ) {
                result.logs.push({
                    level: 'info',
                    timestamp: DateTime.now(),
                    message: "Messages PostHog's own connected Slack app posted would not trigger this workflow.",
                })
                return { finished: true, skipped: true }
            }

            if (event.event === GITHUB_EVENT_RECEIVED_EVENT && event.properties?.own_app === true) {
                result.logs.push({
                    level: 'info',
                    timestamp: DateTime.now(),
                    message: "Activity from PostHog's own GitHub App would not trigger this workflow.",
                })
                return { finished: true, skipped: true }
            }
        }

        if (trigger.type === 'data-warehouse-table' || trigger.type === 'data-warehouse-view') {
            const sourceTable = event?.properties?.[DWH_SOURCE_TABLE_PROPERTY]
            const rowTriggerType = rowScopedTriggerTypeForEvent(event?.event)
            if (rowTriggerType !== trigger.type || sourceTable !== trigger.table_name) {
                result.logs.push({
                    level: 'info',
                    timestamp: DateTime.now(),
                    message: `This workflow triggers on rows from '${trigger.table_name}'. A '${event?.event}' event with source table '${sourceTable ?? 'none'}' would not trigger it.`,
                })
                return { finished: true, skipped: true }
            }
        }

        if (trigger.type !== 'event' && !isRowScopedTrigger(trigger)) {
            return { nextAction: findContinueAction(invocation) }
        }

        const filterResults = await filterFunctionInstrumented({
            fn: invocation.hogFlow,
            filters: trigger.filters,
            filterGlobals: invocation.filterGlobals,
            caller: 'hogflow_trigger_action',
        })

        if (filterResults.error) {
            throw new Error(filterResults.error as string)
        }

        if (!filterResults.match) {
            result.logs.push({
                level: 'info',
                timestamp: DateTime.now(),
                message: 'Workflow trigger did not match the event.',
            })
            return { finished: true, skipped: true }
        }

        return { nextAction: findContinueAction(invocation) }
    }

    private async isOwnSlackMessage(properties: Record<string, any> | undefined, teamId: number): Promise<boolean> {
        const integrationId = properties?.integration_id
        const appId = properties?.app_id
        if (typeof integrationId !== 'number' || typeof appId !== 'string') {
            return false
        }
        const integrations = await this.integrationManager.getMany([integrationId])
        const integration = integrations[integrationId]
        return integration?.team_id === teamId && integration?.config?.app_id === appId
    }
}
