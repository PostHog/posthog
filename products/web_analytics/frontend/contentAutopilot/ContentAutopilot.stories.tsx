import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import type { Decorator, Meta, StoryFn } from '@storybook/react'
import { useActions } from 'kea'
import { useEffect } from 'react'

import { FEATURE_FLAGS } from 'lib/constants'
import { teamLogic } from 'scenes/teamLogic'

import { mswDecorator } from '~/mocks/browser'

import type { AEOKeywordApi } from '../generated/api.schemas'
import { ContentAutopilot } from './ContentAutopilot'
import { type CitationsLookup, contentAutopilotCitationsModalLogic } from './contentAutopilotCitationsModalLogic'
import { contentAutopilotFiltersLogic } from './contentAutopilotFiltersLogic'
import { contentAutopilotHeadToHeadModalLogic } from './contentAutopilotHeadToHeadModalLogic'
import { contentAutopilotKeywordsLogic } from './contentAutopilotKeywordsLogic'
import { type ContentAutopilotWorkspaceTab, contentAutopilotLogic } from './contentAutopilotLogic'
import { contentAutopilotPromptDetailLogic } from './contentAutopilotPromptDetailLogic'
import { contentAutopilotPromptsLogic } from './contentAutopilotPromptsLogic'
import { contentAutopilotRankingsLogic } from './contentAutopilotRankingsLogic'
import {
    EXAMPLE_HEAD_TO_HEAD_PROMPTS,
    EXAMPLE_KEYWORD_MODIFIERS,
    EXAMPLE_KEYWORD_REPORT,
    EXAMPLE_KEYWORDS,
    EXAMPLE_PROMPT_SET_CITATION_RESPONSE,
    EXAMPLE_PROMPT_SET_MOVERS,
    EXAMPLE_PROMPT_SET_OVERVIEW,
    EXAMPLE_PROMPT_SET_RANKINGS,
    EXAMPLE_PROMPT_SET_SOURCES_RESPONSE,
    EXAMPLE_PROMPT_TOPICS,
    EXAMPLE_COMPETITOR_BRANDS,
    EXAMPLE_ENGINE_SETTINGS,
    EXAMPLE_SETUP_CONTEXT,
    EXAMPLE_PROMPTS,
    EXAMPLE_FULL_CHECK,
    EXAMPLE_PROMPT_CHECKS,
    EXAMPLE_PROMPT_CITATIONS,
    EXAMPLE_PROMPT_VERSIONS,
    EXAMPLE_PROMPT_STATS,
    EXAMPLE_TOPIC_BRAND_PROMPTS,
    examplePromptsWithCoverage,
} from './contentAutopilotStoryFixtures'
import { contentAutopilotTopicBrandModalLogic } from './contentAutopilotTopicBrandModalLogic'

const echoedFilters = (url: string): { branded: string; engine: string | null; topic: string | null } => {
    const params = new URL(url).searchParams
    return {
        branded: params.get('branded') ?? 'all',
        engine: params.get('engine'),
        topic: params.get('topic'),
    }
}

// The overview's two tiles run HogQL: the daily citation rate per engine and the most cited sites.
const queryResponse =
    (hasSearchConsole: boolean) =>
    async ({ request }: { request: Request }): Promise<[number, Record<string, unknown>]> => {
        const body = await request.json()
        const sql: string = body?.query?.query ?? ''
        // The keyword report looks for a Search Console table, then reads each keyword's Google impressions from it.
        if (body?.query?.kind === 'DatabaseSchemaQuery') {
            const name = 'googlesearchconsole.search_analytics_by_query'
            const tables = hasSearchConsole ? { [name]: { type: 'data_warehouse', id: name, name, fields: {} } } : {}
            return [200, { tables, joins: [] }]
        }
        if (sql.includes('search_analytics_by_query')) {
            const results = EXAMPLE_KEYWORD_REPORT.keywords.map(({ keyword }, index) => [
                keyword,
                26200 - index * 4300,
                510 - index * 90,
                480 - index * 70,
                6.1 + index,
            ])
            return [200, { results, columns: ['keyword', 'impressions', 'clicks', 'searches', 'position'], hogql: sql }]
        }
        const response = sql.includes('domain(url)')
            ? EXAMPLE_PROMPT_SET_SOURCES_RESPONSE
            : EXAMPLE_PROMPT_SET_CITATION_RESPONSE
        return [200, { ...response, hogql: sql, is_cached: true, query_status: null }]
    }

const workspaceHandlers = ({
    keywords = EXAMPLE_KEYWORDS,
    competitorsOnly = true,
    competitors = true,
    sendsData = true,
}: {
    keywords?: AEOKeywordApi[]
    // Whether any prompt names only a competitor, and whether any competitor ranks.
    competitorsOnly?: boolean
    competitors?: boolean
    sendsData?: boolean
} = {}): ReturnType<typeof mswDecorator> =>
    mswDecorator({
        get: {
            '/api/projects/:team_id/event_definitions/': () => [
                200,
                {
                    count: sendsData ? 1 : 0,
                    next: null,
                    previous: null,
                    results: sendsData
                        ? [{ id: 'pageview', name: '$pageview', last_seen_at: '2026-09-29T10:00:00Z' }]
                        : [],
                },
            ],
            '/api/projects/:team_id/aeo_prompts/': ({ request }) => {
                const coverage = new URL(request.url).searchParams.get('coverage')
                const results =
                    !competitorsOnly && coverage === 'competitors_only' ? [] : examplePromptsWithCoverage(coverage)
                return [200, { count: results.length, next: null, previous: null, results }]
            },
            '/api/projects/:team_id/aeo_prompts/topics/': () => [200, EXAMPLE_PROMPT_TOPICS],
            '/api/projects/:team_id/aeo_prompts/citations/': () => [
                200,
                {
                    count: EXAMPLE_PROMPT_CITATIONS.length,
                    next: null,
                    previous: null,
                    results: EXAMPLE_PROMPT_CITATIONS,
                },
            ],
            // The tabs read the filters back from the response, so the mocks echo the requested ones.
            '/api/projects/:team_id/aeo_prompts/overview/': ({ request }) => [
                200,
                { ...EXAMPLE_PROMPT_SET_OVERVIEW, ...echoedFilters(request.url) },
            ],
            '/api/projects/:team_id/aeo_prompts/rankings/': ({ request }) => [
                200,
                {
                    ...EXAMPLE_PROMPT_SET_RANKINGS,
                    brands: EXAMPLE_PROMPT_SET_RANKINGS.brands.filter((brand) => competitors || brand.is_target),
                    ...echoedFilters(request.url),
                },
            ],
            '/api/projects/:team_id/aeo_prompts/topic_brand_prompts/': () => [200, EXAMPLE_TOPIC_BRAND_PROMPTS],
            '/api/projects/:team_id/aeo_prompts/head_to_head_prompts/': ({ request }) => [
                200,
                {
                    ...EXAMPLE_HEAD_TO_HEAD_PROMPTS,
                    ...echoedFilters(request.url),
                    topic: new URL(request.url).searchParams.get('topic') ?? '',
                },
            ],
            '/api/projects/:team_id/aeo_prompts/movers/': ({ request }) => [
                200,
                { ...EXAMPLE_PROMPT_SET_MOVERS, ...echoedFilters(request.url) },
            ],
            '/api/projects/:team_id/aeo_keywords/': () => [200, keywords],
            '/api/projects/:team_id/aeo_keywords/report/': () => [
                200,
                {
                    ...EXAMPLE_KEYWORD_REPORT,
                    keywords: keywords.length ? EXAMPLE_KEYWORD_REPORT.keywords : [],
                },
            ],
            '/api/projects/:team_id/aeo_keywords/modifiers/': () => [200, EXAMPLE_KEYWORD_MODIFIERS],
            '/api/projects/:team_id/aeo_brands/': () => [
                200,
                {
                    count: EXAMPLE_COMPETITOR_BRANDS.length,
                    next: null,
                    previous: null,
                    results: EXAMPLE_COMPETITOR_BRANDS,
                },
            ],
            '/api/projects/:team_id/aeo_engines/': () => [200, EXAMPLE_ENGINE_SETTINGS],
            '/api/projects/:team_id/aeo_engines/last_run/': () => [200, { ended_at: '2026-09-29T21:00:00Z' }],
            '/api/projects/:team_id/aeo_setup/context/': () => [200, EXAMPLE_SETUP_CONTEXT],
            '/api/projects/:team_id/aeo_prompts/:id/': () => [200, EXAMPLE_PROMPTS[0]],
            '/api/projects/:team_id/aeo_prompts/:id/stats/': () => [200, EXAMPLE_PROMPT_STATS],
            '/api/projects/:team_id/aeo_prompts/:id/versions/': () => [200, EXAMPLE_PROMPT_VERSIONS],
            '/api/projects/:team_id/aeo_prompts/:id/checks/': () => [
                200,
                { count: EXAMPLE_PROMPT_CHECKS.length, next: null, previous: null, results: EXAMPLE_PROMPT_CHECKS },
            ],
            '/api/projects/:team_id/aeo_prompts/:id/checks/:check_id/': () => [200, EXAMPLE_FULL_CHECK],
        },
        post: {
            '/api/environments/:team_id/query/:query_kind/': queryResponse(sendsData),
            '/api/projects/:team_id/aeo_prompts/create_dashboard/': () => [
                201,
                { id: 1, name: 'AI visibility weekly' },
            ],
        },
    })

const logsSetUp =
    (setUp: boolean): Decorator =>
    (Story) => {
        teamLogic.mount()
        teamLogic.actions.loadCurrentTeamSuccess({
            ...MOCK_DEFAULT_TEAM,
            has_completed_onboarding_for: { ...MOCK_DEFAULT_TEAM.has_completed_onboarding_for, logs: setUp },
        })
        return <Story />
    }

const meta: Meta<typeof ContentAutopilot> = {
    title: 'Products/Web Analytics/Content autopilot/Workspace',
    component: ContentAutopilot,
    decorators: [logsSetUp(true)],
    parameters: {
        layout: 'fullscreen',
        featureFlags: [FEATURE_FLAGS.WEB_ANALYTICS_CONTENT_AUTOPILOT],
        // The fixtures carry fixed dates and the UI shows them relative to now, so the clock is pinned near them.
        mockDate: '2026-09-30',
    },
}

export default meta

const WorkspaceTabStory = ({ tab }: { tab: ContentAutopilotWorkspaceTab }): JSX.Element => {
    const { setWorkspaceTab } = useActions(contentAutopilotLogic)
    useEffect(() => {
        setWorkspaceTab(tab)
    }, [setWorkspaceTab, tab])
    return (
        <div className="p-6">
            <ContentAutopilot />
        </div>
    )
}

// Needs improvement is the prompts tab's own toggle, so the date range and engine filters join the bar.
const NeedsImprovementStory = (): JSX.Element => {
    const { setWorkspaceTab } = useActions(contentAutopilotLogic)
    const { setEngine } = useActions(contentAutopilotFiltersLogic)
    const { setNeedsImprovement } = useActions(contentAutopilotPromptsLogic)
    useEffect(() => {
        setWorkspaceTab('prompts')
        setEngine('claude-web-search', 'prompts')
        setNeedsImprovement(true)
    }, [setWorkspaceTab, setEngine, setNeedsImprovement])
    return (
        <div className="p-6">
            <ContentAutopilot />
        </div>
    )
}

export const Settings: StoryFn<typeof ContentAutopilot> = () => <WorkspaceTabStory tab="settings" />
Settings.decorators = [workspaceHandlers()]

export const PromptsTab: StoryFn<typeof ContentAutopilot> = () => <WorkspaceTabStory tab="prompts" />
PromptsTab.decorators = [workspaceHandlers()]

// The prompts whose answers name a tracked competitor and never the own brand.
const CompetitorsOnlyStory = (): JSX.Element => {
    const { setWorkspaceTab } = useActions(contentAutopilotLogic)
    const { setCoverage } = useActions(contentAutopilotPromptsLogic)
    useEffect(() => {
        setWorkspaceTab('prompts')
        setCoverage('competitors_only')
    }, [setWorkspaceTab, setCoverage])
    return (
        <div className="p-6">
            <ContentAutopilot />
        </div>
    )
}

export const PromptsTabCompetitorsOnly: StoryFn<typeof ContentAutopilot> = () => <CompetitorsOnlyStory />
PromptsTabCompetitorsOnly.decorators = PromptsTab.decorators
PromptsTabCompetitorsOnly.parameters = { testOptions: { viewportWidths: ['narrow', 'wide'] } }

export const PromptsTabNoCompetitorsOnly: StoryFn<typeof ContentAutopilot> = () => <CompetitorsOnlyStory />
PromptsTabNoCompetitorsOnly.decorators = [workspaceHandlers({ competitorsOnly: false })]

export const PromptsTabCompetitorsOnlyWithoutCompetitors: StoryFn<typeof ContentAutopilot> = () => (
    <CompetitorsOnlyStory />
)
PromptsTabCompetitorsOnlyWithoutCompetitors.decorators = [
    workspaceHandlers({ competitorsOnly: false, competitors: false }),
]

export const PromptsTabNeedsImprovement: StoryFn<typeof ContentAutopilot> = () => <NeedsImprovementStory />
PromptsTabNeedsImprovement.decorators = PromptsTab.decorators

export const OverviewTab: StoryFn<typeof ContentAutopilot> = () => <WorkspaceTabStory tab="overview" />
OverviewTab.decorators = [workspaceHandlers()]
// The visibility chart animates as it draws, so the overview tab stays out of the snapshots.
OverviewTab.parameters = { testOptions: { snapshotBrowsers: [] } }

// A shared link carries the filters in the URL.
export const OverviewTabFiltered: StoryFn<typeof ContentAutopilot> = () => <WorkspaceTabStory tab="overview" />
OverviewTabFiltered.decorators = OverviewTab.decorators
OverviewTabFiltered.parameters = {
    pageUrl: '/web/ai-visibility?date_from=-7d&engine=claude-web-search&topic=Product%20analytics',
    testOptions: { snapshotBrowsers: [] },
}

export const RankingsTab: StoryFn<typeof ContentAutopilot> = () => <WorkspaceTabStory tab="rankings" />
RankingsTab.decorators = [workspaceHandlers()]

// A project that sends no pageviews and has not set up logs: both prompts sit under the cited pages.
export const RankingsTabMissingData: StoryFn<typeof ContentAutopilot> = () => <WorkspaceTabStory tab="rankings" />
RankingsTabMissingData.decorators = [workspaceHandlers({ sendsData: false }), logsSetUp(false)]
RankingsTabMissingData.parameters = { testOptions: { snapshotBrowsers: [] } }

// A link that narrows to branded prompts names that segment on the filter, since it lifts visibility close to 100%.
export const RankingsTabBrandedOnly: StoryFn<typeof ContentAutopilot> = () => <WorkspaceTabStory tab="rankings" />
RankingsTabBrandedOnly.decorators = RankingsTab.decorators
RankingsTabBrandedOnly.parameters = { pageUrl: '/web/ai-visibility?branded=branded' }

const TopicBrandStory = (): JSX.Element => {
    const { setWorkspaceTab } = useActions(contentAutopilotLogic)
    const { openTopicBrand } = useActions(contentAutopilotTopicBrandModalLogic)
    useEffect(() => {
        setWorkspaceTab('rankings')
        openTopicBrand(
            {
                topic: EXAMPLE_TOPIC_BRAND_PROMPTS.topic,
                domain: EXAMPLE_TOPIC_BRAND_PROMPTS.domain,
                label: EXAMPLE_TOPIC_BRAND_PROMPTS.domain,
                dateFrom: EXAMPLE_TOPIC_BRAND_PROMPTS.window_from,
                dateTo: EXAMPLE_TOPIC_BRAND_PROMPTS.window_to,
                branded: 'non_branded',
                engine: null,
                rankingsTopic: null,
            },
            'visibility'
        )
    }, [setWorkspaceTab, openTopicBrand])
    return (
        <div className="p-6">
            <ContentAutopilot />
        </div>
    )
}

const HeadToHeadStory = ({ topic, narrow }: { topic?: string; narrow?: boolean }): JSX.Element => {
    const { setWorkspaceTab } = useActions(contentAutopilotLogic)
    const { toggleCompetitor } = useActions(contentAutopilotRankingsLogic)
    const { openHeadToHead } = useActions(contentAutopilotHeadToHeadModalLogic)
    useEffect(() => {
        setWorkspaceTab('rankings')
        toggleCompetitor('rival.example.org')
        if (topic) {
            openHeadToHead({
                domain: 'rival.example.org',
                name: 'rival.example.org',
                topic,
                dateFrom: EXAMPLE_PROMPT_SET_RANKINGS.window_from,
                dateTo: EXAMPLE_PROMPT_SET_RANKINGS.window_to,
                branded: 'non_branded',
                engine: null,
            })
        }
    }, [setWorkspaceTab, toggleCompetitor, openHeadToHead, topic])
    return (
        // A phone's width, so the brands table drops its optional columns.
        <div className={narrow ? 'w-[390px] p-2' : 'p-6'}>
            <ContentAutopilot />
        </div>
    )
}

// A cell of the brands by topic matrix opens that topic's prompts, your brand next to the cell's brand.
export const RankingsTopicBrandPrompts: StoryFn<typeof ContentAutopilot> = () => <TopicBrandStory />
RankingsTopicBrandPrompts.decorators = [workspaceHandlers()]
RankingsTopicBrandPrompts.parameters = {
    testOptions: { snapshotBrowsers: [], waitForSelector: '[data-attr="content-autopilot-topic-brand-prompt"]' },
}

export const RankingsHeadToHead: StoryFn<typeof ContentAutopilot> = () => <HeadToHeadStory />
RankingsHeadToHead.decorators = [workspaceHandlers()]

export const RankingsHeadToHeadNarrow: StoryFn<typeof ContentAutopilot> = () => <HeadToHeadStory narrow />
RankingsHeadToHeadNarrow.decorators = [workspaceHandlers()]

export const RankingsHeadToHeadTopic: StoryFn<typeof ContentAutopilot> = () => (
    <HeadToHeadStory topic="Product analytics" />
)
RankingsHeadToHeadTopic.decorators = [workspaceHandlers()]
RankingsHeadToHeadTopic.parameters = { testOptions: { snapshotBrowsers: [] } }

export const KeywordsTab: StoryFn<typeof ContentAutopilot> = () => <WorkspaceTabStory tab="keywords" />
KeywordsTab.decorators = [workspaceHandlers()]

// A project without a Search Console source.
export const KeywordsTabMissingData: StoryFn<typeof ContentAutopilot> = () => <WorkspaceTabStory tab="keywords" />
KeywordsTabMissingData.decorators = [workspaceHandlers({ sendsData: false })]
KeywordsTabMissingData.parameters = { testOptions: { snapshotBrowsers: [] } }

export const KeywordsTabEmpty: StoryFn<typeof ContentAutopilot> = () => <WorkspaceTabStory tab="keywords" />
KeywordsTabEmpty.decorators = [workspaceHandlers({ keywords: [] })]
KeywordsTabEmpty.parameters = { testOptions: { snapshotBrowsers: [] } }

const PromptPageStory = (): JSX.Element => {
    const { openPromptDetail } = useActions(contentAutopilotPromptDetailLogic)
    useEffect(() => {
        openPromptDetail(EXAMPLE_PROMPTS[0].id)
    }, [openPromptDetail])
    return (
        <div className="p-6">
            <ContentAutopilot />
        </div>
    )
}

export const PromptPage: StoryFn<typeof ContentAutopilot> = () => <PromptPageStory />
PromptPage.decorators = [workspaceHandlers()]
PromptPage.parameters = { testOptions: { snapshotBrowsers: [] } }

const CitationsStory = ({
    tab,
    lookup,
}: {
    tab: ContentAutopilotWorkspaceTab
    lookup: CitationsLookup
}): JSX.Element => {
    const { setWorkspaceTab } = useActions(contentAutopilotLogic)
    const { openCitations } = useActions(contentAutopilotCitationsModalLogic)
    useEffect(() => {
        setWorkspaceTab(tab)
        openCitations(lookup, 'storybook')
    }, [setWorkspaceTab, openCitations, tab, lookup])
    return (
        <div className="p-6">
            <ContentAutopilot />
        </div>
    )
}

const CITED_SITE: CitationsLookup = {
    kind: 'domain',
    value: 'analytics-review.example.com',
    dateFrom: '-30d',
    dateTo: null,
    branded: 'non_branded',
}
export const CitationsOfACitedSite: StoryFn<typeof ContentAutopilot> = () => (
    <CitationsStory tab="overview" lookup={CITED_SITE} />
)
CitationsOfACitedSite.decorators = OverviewTab.decorators
CitationsOfACitedSite.parameters = { testOptions: { snapshotBrowsers: [] } }

const OWN_PAGE: CitationsLookup = {
    kind: 'url',
    value: 'https://example.com/docs/product-analytics',
    dateFrom: '-30d',
    dateTo: null,
    branded: 'non_branded',
}
export const CitationsOfYourPage: StoryFn<typeof ContentAutopilot> = () => (
    <CitationsStory tab="rankings" lookup={OWN_PAGE} />
)
CitationsOfYourPage.decorators = OverviewTab.decorators
CitationsOfYourPage.parameters = { testOptions: { snapshotBrowsers: [] } }

const SEARCH: CitationsLookup = {
    kind: 'search',
    value: 'open source product analytics',
    dateFrom: '-30d',
    dateTo: null,
    branded: 'all',
}
export const CitationsOfASearch: StoryFn<typeof ContentAutopilot> = () => (
    <CitationsStory tab="overview" lookup={SEARCH} />
)
CitationsOfASearch.decorators = OverviewTab.decorators
CitationsOfASearch.parameters = { testOptions: { snapshotBrowsers: [] } }

const KeywordsEditorStory = (): JSX.Element => {
    const { setWorkspaceTab } = useActions(contentAutopilotLogic)
    const { openKeywordsModal } = useActions(contentAutopilotKeywordsLogic)
    useEffect(() => {
        setWorkspaceTab('keywords')
        openKeywordsModal()
    }, [setWorkspaceTab, openKeywordsModal])
    return (
        <div className="p-6">
            <ContentAutopilot />
        </div>
    )
}

export const KeywordsEditorQuill: StoryFn<typeof ContentAutopilot> = () => <KeywordsEditorStory />
KeywordsEditorQuill.decorators = KeywordsTab.decorators
