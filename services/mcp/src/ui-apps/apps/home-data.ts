import type { ShellAccess } from '../../lib/client-detection'
import type { SetupCloud } from '../../lib/setup-prompt'

export const HOME_TOOL_NAME = 'home'

export type HomeResult = HomeData | HomeUnavailable

export interface HomeUnavailable {
    state: 'unavailable'
}

export interface HomeData {
    state: 'ready'
    project_id: number
    project_name: string
    // `null` means the event check failed, so the page cannot tell setup from data.
    has_events: boolean | null
    issued_at: string
    conversation_id: string | null
    _posthogUrl: string
    analytics_groups: Record<string, string>
    other_project: HomeProjectRef | null
    setup: HomeSetup | null
    insights: HomeInsight[]
    insights_failed: boolean
}

export interface HomeProjectRef {
    id: number
    name: string
}

export interface HomeSetup {
    shell_access: ShellAccess
    exec_tools: HomeExecTools
    cloud: SetupCloud | null
    snippet: string
    github: HomeGitHub
    data_source_url: string
}

// The dispatchers this connection lists, so the page calls only tools the host can reach.
export interface HomeExecTools {
    read: string
    write: string
}

export type HomeGitHub =
    | { state: 'unavailable' }
    | { state: 'not_connected'; connect_url: string }
    | { state: 'connected' }

export interface HomeInsight {
    short_id: string
    name: string
    url: string
    last_refresh: string | null
    summary: HomeInsightSummary | null
}

export type HomeInsightSummary =
    | { kind: 'trend'; label: string; values: number[]; labels: string[]; total: number }
    | { kind: 'funnel'; conversion_rate: number; steps: { name: string; count: number }[] }
    | { kind: 'number'; label: string; value: number }

export type HomeAction =
    | 'refresh'
    | 'brief_me'
    | 'change_period'
    | 'ask_about_metric'
    | 'ask_about_highlight'
    | 'open_highlight'
    | 'switch_dashboard'
    | 'open_dashboard'
    | 'expand_tile'
    | 'ask_about_tile'
    | 'open_tile'
    | 'retry_tile'
    | 'open_activity'
    | 'pause_activity'
    | 'open_insight'
    | 'ask_about_insight'
    | 'show_other_project'
    | 'show_other_setup_paths'
    | 'set_up_here'
    | 'copy_hog_prompt'
    | 'connect_github'
    | 'start_setup_agent'
    | 'open_pull_request'
    | 'copy_snippet'
    | 'open_site_builder_guide'
    | 'open_data_source'
    | 'check_again'
    | 'continue_in_chat'
    | 'toggle_hedgehog_mode'

export const HOME_DATA_TOOL_NAME = 'home-data'

// The web analytics recap that the briefing reads accepts 1 to 90 days.
export const HOME_BRIEFING_MIN_DAYS = 1
export const HOME_BRIEFING_MAX_DAYS = 90

export type HomeBriefingDays = number
export type HomeTileMode = 'fill' | 'poll' | 'force'

// A briefing period is whole days that end at the start of today, so a one-day period is yesterday.
export function homePeriodLabel(days: HomeBriefingDays): string {
    return days === 1 ? 'Yesterday' : `Last ${days} days`
}

export type HomePartRequest =
    | { part: 'home'; project_id: number | null }
    | { part: 'briefing'; project_id: number; days: HomeBriefingDays }
    | { part: 'events'; project_id: number; after: string | null }
    | { part: 'revision'; project_id: number }
    | { part: 'dashboards'; project_id: number }
    | { part: 'dashboard'; project_id: number; dashboard_id: number | null }
    | {
          part: 'tile'
          project_id: number
          dashboard_id: number
          insight_id: number
          mode: HomeTileMode
          // From the tile's last `computing` result, so a poll can see an async run that failed.
          query_id: string | null
          // The last refresh of the result that the tile shows, so a poll waits for a newer result.
          refreshed_after: string | null
      }

export type HomePartResult =
    | HomeProjectLoad
    | HomeBriefing
    | HomeEvents
    | HomeRevision
    | HomeDashboardList
    | HomeDashboard
    | HomeTileLoad
    | HomePartError
    | HomePartUnavailable

// The page's own reads of `home`, so that the `home` tool answers only a launcher or a model.
export interface HomeProjectLoad {
    part: 'home'
    state: 'ready'
    home: HomeResult
}

// The connection no longer serves the page, so asking again cannot succeed.
export interface HomePartUnavailable {
    part: HomePartRequest['part']
    state: 'unavailable'
}

export interface HomePartError {
    part: HomePartRequest['part']
    state: 'error'
    message: string
}

export type HomeMetricFormat = 'number' | 'percent' | 'duration'

export interface HomeMetric {
    key: string
    label: string
    value: number | null
    previous: number | null
    // Fractional change against the previous period: 0.18 means up 18%. `null` when there is nothing to compare.
    change: number | null
    format: HomeMetricFormat
    higher_is_better: boolean
    // One value a day, oldest first.
    series: number[]
}

export interface HomeHighlight {
    id: string
    kind: 'milestone' | 'rising' | 'source' | 'error' | 'other'
    title: string
    value: string
    detail: string | null
    url: string | null
}

export interface HomeBriefing {
    part: 'briefing'
    state: 'ready'
    // `web` when the project captures pageviews, `product` for a project with events but no web sessions.
    kind: 'web' | 'product'
    days: HomeBriefingDays
    period_label: string
    metrics: HomeMetric[]
    highlights: HomeHighlight[]
    url: string
}

export interface HomeEvent {
    uuid: string
    event: string
    timestamp: string
    distinct_id: string
    url: string | null
    browser: string | null
    os: string | null
    city: string | null
    country_code: string | null
}

export interface HomeEvents {
    part: 'events'
    state: 'ready'
    // Newest first.
    events: HomeEvent[]
    url: string
}

export interface HomeRevision {
    part: 'revision'
    state: 'ready'
    // Changes when a tool call changes the user's dashboards or insights in this project, and is 0 until one has. Null
    // when the server couldn't read it.
    rev: number | null
}

export interface HomeDashboardRef {
    id: number
    name: string
    pinned: boolean
    last_viewed_at: string | null
}

export interface HomeDashboardList {
    part: 'dashboards'
    state: 'ready'
    dashboards: HomeDashboardRef[]
}

export type HomeDashboardSource = 'argument' | 'homepage' | 'primary' | 'pinned' | 'recent'

export interface HomeTileLayout {
    x: number
    y: number
    w: number
    h: number
}

export type HomeTileResult =
    | {
          status: 'ready'
          // The insight's query and results as `QueryVisualization` takes them.
          query: Record<string, unknown> | null
          results: unknown
          columns: string[] | null
          last_refresh: string | null
          // Cached results older than the insight's target age. The page refreshes these after drawing them.
          stale: boolean
          // The results were cut to fit the size limit, so the page says that it shows part of the data.
          truncated: boolean
      }
    | { status: 'missing' }
    | { status: 'computing'; query_id: string | null }
    | { status: 'error'; message: string }

export interface HomeTile {
    id: number
    kind: 'insight' | 'text'
    insight_id: number | null
    short_id: string | null
    name: string
    description: string | null
    url: string | null
    text: string | null
    layout: HomeTileLayout | null
    result: HomeTileResult
}

export interface HomeDashboard {
    part: 'dashboard'
    state: 'ready'
    // `null` when no dashboard resolved, so the page shows the saved insights instead.
    dashboard: {
        id: number
        name: string
        description: string | null
        url: string
        source: HomeDashboardSource
    } | null
    // In layout order: by y, then x.
    tiles: HomeTile[]
    more_tiles: number
}

export interface HomeTileLoad {
    part: 'tile'
    state: 'ready'
    dashboard_id: number
    insight_id: number
    result: HomeTileResult
}

export function homeDataCall(
    request: HomePartRequest,
    conversationId: string | null = null
): { name: string; arguments: Record<string, unknown> } {
    const args: Record<string, unknown> = { ...request }
    if (conversationId) {
        args.conversation_id = conversationId
    }
    return { name: HOME_DATA_TOOL_NAME, arguments: args }
}
