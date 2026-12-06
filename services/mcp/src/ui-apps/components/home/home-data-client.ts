import type { App } from '@modelcontextprotocol/ext-apps'
import { ErrorCode } from '@modelcontextprotocol/sdk/types.js'

import {
    type HomeBriefing,
    type HomeDashboard,
    type HomeDashboardList,
    type HomeEvents,
    type HomePartError,
    type HomePartRequest,
    type HomePartResult,
    type HomeTileLoad,
    homeDataCall,
} from '../../apps/home-data'
import { parseToolResultContent } from '../../hooks/useToolResult'

export const HOME_DATA_TIMEOUT_MS = 30_000

export interface HomePartFailure extends HomePartError {
    // The host cannot call app tools, so asking again can never succeed.
    unsupported: boolean
}

interface HomePartResults {
    briefing: HomeBriefing
    events: HomeEvents
    dashboards: HomeDashboardList
    dashboard: HomeDashboard
    tile: HomeTileLoad
}

export type HomePartAnswer<R extends HomePartRequest> = HomePartResults[R['part']] | HomePartFailure

export type HomeDataCaller = Pick<App, 'callServerTool'>

function hasErrorCode(error: unknown, code: ErrorCode): boolean {
    return typeof error === 'object' && error !== null && 'code' in error && error.code === code
}

function failure(part: HomePartRequest['part'], message: string, unsupported = false): HomePartFailure {
    return { part, state: 'error', message, unsupported }
}

export async function callHomeData<R extends HomePartRequest>(
    app: HomeDataCaller,
    request: R,
    signal?: AbortSignal
): Promise<HomePartAnswer<R>> {
    const options = signal ? { timeout: HOME_DATA_TIMEOUT_MS, signal } : { timeout: HOME_DATA_TIMEOUT_MS }
    try {
        const result = await app.callServerTool(homeDataCall(request), options)
        if (result.isError) {
            return failure(request.part, "PostHog couldn't load this.")
        }
        const data = parseToolResultContent<HomePartResult>(result.structuredContent, result._meta)
        if (!data || data.part !== request.part) {
            return failure(request.part, "PostHog couldn't load this.")
        }
        if (data.state === 'error') {
            return { ...data, unsupported: false }
        }
        return data as HomePartResults[R['part']]
    } catch (error) {
        if (hasErrorCode(error, ErrorCode.MethodNotFound)) {
            return failure(request.part, "This chat app can't load live data.", true)
        }
        if (hasErrorCode(error, ErrorCode.RequestTimeout)) {
            return failure(request.part, 'PostHog took too long to answer.')
        }
        return failure(request.part, "Couldn't reach PostHog.")
    }
}
