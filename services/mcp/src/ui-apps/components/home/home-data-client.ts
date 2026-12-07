import type { App } from '@modelcontextprotocol/ext-apps'
import { ErrorCode } from '@modelcontextprotocol/sdk/types.js'

import {
    type HomeBriefing,
    type HomeDashboard,
    type HomeDashboardList,
    type HomeData,
    type HomeEvents,
    type HomePartError,
    type HomePartRequest,
    type HomePartResult,
    type HomeProjectLoad,
    type HomeRevision,
    type HomeTileLoad,
    homeDataCall,
} from '../../apps/home-data'
import { parseToolResultContent } from '../../hooks/useToolResult'
import { hasErrorCode, hostCannotCallTools } from '../../lib/tool-call-errors'

export const HOME_DATA_TIMEOUT_MS = 30_000

export interface HomePartFailure extends HomePartError {
    // Asking again can never succeed, because the host can't call app tools or the connection no longer serves the page.
    unsupported: boolean
    // The connection no longer serves the page, so the page shows that home isn't available.
    unavailable: boolean
}

interface HomePartResults {
    home: HomeProjectLoad
    briefing: HomeBriefing
    events: HomeEvents
    dashboards: HomeDashboardList
    dashboard: HomeDashboard
    tile: HomeTileLoad
    revision: HomeRevision
}

export type HomePartAnswer<R extends HomePartRequest> = HomePartResults[R['part']] | HomePartFailure

export type HomeDataCaller = Pick<App, 'callServerTool'>

export interface HomeDataCallOptions {
    conversationId?: string | null
    timeout?: number
}

type FinalFailure = 'unsupported' | 'unavailable'

function failure(part: HomePartRequest['part'], message: string, final: FinalFailure | null = null): HomePartFailure {
    return { part, state: 'error', message, unsupported: final !== null, unavailable: final === 'unavailable' }
}

export async function callHomeData<R extends HomePartRequest>(
    app: HomeDataCaller,
    request: R,
    signal?: AbortSignal,
    { conversationId = null, timeout = HOME_DATA_TIMEOUT_MS }: HomeDataCallOptions = {}
): Promise<HomePartAnswer<R>> {
    const options = signal ? { timeout, signal } : { timeout }
    try {
        const result = await app.callServerTool(homeDataCall(request, conversationId), options)
        if (result.isError) {
            return failure(request.part, "PostHog couldn't load this.")
        }
        const data = parseToolResultContent<HomePartResult>(result.structuredContent, result._meta)
        if (!data || data.part !== request.part) {
            return failure(request.part, "PostHog couldn't load this.")
        }
        if (data.state === 'unavailable') {
            return failure(request.part, "PostHog home isn't available here.", 'unavailable')
        }
        if (data.state === 'error') {
            return { ...data, unsupported: false, unavailable: false }
        }
        return data as HomePartResults[R['part']]
    } catch (error) {
        if (hostCannotCallTools(error)) {
            return failure(request.part, "This chat app can't load live data.", 'unsupported')
        }
        if (hasErrorCode(error, ErrorCode.RequestTimeout)) {
            return failure(request.part, 'PostHog took too long to answer.')
        }
        return failure(request.part, "Couldn't reach PostHog.")
    }
}

export type HomeLoad =
    | { state: 'loaded'; data: HomeData }
    | { state: 'unavailable' }
    | { state: 'failed' }
    | { state: 'unsupported' }

export async function loadHome(
    app: HomeDataCaller,
    projectId: number | null,
    conversationId: string | null,
    timeout: number
): Promise<HomeLoad> {
    const answer = await callHomeData(app, { part: 'home', project_id: projectId }, undefined, {
        conversationId,
        timeout,
    })
    if (answer.state === 'error') {
        if (answer.unavailable) {
            return { state: 'unavailable' }
        }
        return answer.unsupported ? { state: 'unsupported' } : { state: 'failed' }
    }
    switch (answer.home?.state) {
        case 'ready':
            return { state: 'loaded', data: answer.home }
        case 'unavailable':
            return { state: 'unavailable' }
        default:
            return { state: 'failed' }
    }
}
