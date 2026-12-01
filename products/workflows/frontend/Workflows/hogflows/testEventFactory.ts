import { dayjs } from 'lib/dayjs'
import { uuid } from 'lib/utils/dom'

import { CyclotronJobInvocationGlobals } from '~/types'

import {
    SlackTriggerFilters,
    decodeSlackFilters,
    isSlackMessageTriggerConfig,
} from './registry/triggers/slackTriggerFilters'

export const createExampleEvent = (
    teamId?: number,
    workflowName?: string | null,
    eventName: string = '$pageview',
    email: string = 'example@posthog.com'
): CyclotronJobInvocationGlobals => {
    const resolvedTeamId = teamId || 1
    const projectUrl = `${window.location.origin}/project/${resolvedTeamId}`
    const eventUuid = uuid()
    const eventTimestamp = dayjs().toISOString()
    return {
        event: {
            uuid: eventUuid,
            distinct_id: uuid(),
            timestamp: eventTimestamp,
            elements_chain: '',
            url: `${projectUrl}/events/${encodeURIComponent(eventUuid)}/${encodeURIComponent(eventTimestamp)}`,
            event: eventName,
            properties: {
                $current_url: window.location.href.split('#')[0],
                $browser: 'Chrome',
                this_is_an_example_event: true,
            },
        },
        person: {
            id: uuid(),
            properties: {
                email,
            },
            name: 'Example person',
            url: `${window.location.origin}/person/${uuid()}`,
        },
        groups: {},
        project: {
            id: resolvedTeamId,
            name: 'Default project',
            url: projectUrl,
        },
        source: {
            name: workflowName ?? 'Unnamed',
            url: window.location.href.split('#')[0],
        },
    }
}

export const createExampleSlackMessageEvent = (
    teamId?: number,
    workflowName?: string | null,
    filters: Partial<SlackTriggerFilters> = {}
): CyclotronJobInvocationGlobals => {
    const resolvedTeamId = teamId || 1
    const projectUrl = `${window.location.origin}/project/${resolvedTeamId}`
    const channel = filters.channels?.[0] ?? 'C0123456789'
    const posterId = filters.posterIds?.[0]
    let user: string | null = 'U0123456789'
    let botId: string | null = null
    let appId: string | null = null
    switch (filters.posterMode) {
        case 'apps':
            botId = 'B0123456789'
            appId = 'A0123456789'
            user = null
            break
        case 'specific_apps':
            appId = posterId ?? 'A0123456789'
            botId = 'B0123456789'
            user = null
            break
        case 'specific_people':
            user = posterId ?? user
            break
    }
    const text = 'This is an example Slack message'
    const ts = `${dayjs().unix()}.000100`
    return {
        event: {
            uuid: uuid(),
            distinct_id: user ?? botId ?? channel,
            timestamp: dayjs().toISOString(),
            elements_chain: '',
            url: '',
            event: '$slack_message_received',
            properties: {
                integration_id: 1,
                channel,
                channel_type: 'channel',
                slack_team_id: 'T0123456789',
                user,
                bot_id: botId,
                app_id: appId,
                subtype: null,
                text,
                ts,
                thread_ts: null,
                is_thread_reply: false,
                is_ext_shared_channel: false,
                slack_event: { type: 'message', channel, channel_type: 'channel', user, text, ts },
                this_is_an_example_event: true,
            },
        },
        groups: {},
        project: {
            id: resolvedTeamId,
            name: 'Default project',
            url: projectUrl,
        },
        source: {
            name: workflowName ?? 'Unnamed',
            url: window.location.href.split('#')[0],
        },
    }
}

export const createExampleEventForTrigger = (
    triggerConfig: unknown,
    teamId?: number,
    workflowName?: string | null
): CyclotronJobInvocationGlobals => {
    if (isSlackMessageTriggerConfig(triggerConfig)) {
        const decoded = decodeSlackFilters(triggerConfig.filters.properties)
        return createExampleSlackMessageEvent(teamId, workflowName, decoded)
    }
    return createExampleEvent(teamId, workflowName)
}
