import { useActions, useValues } from 'kea'
import { useMemo } from 'react'

import { IconExternal } from '@posthog/icons'
import { Button, cn, Empty, EmptyContent, EmptyDescription, EmptyHeader, EmptyTitle } from '@posthog/quill'
import { TimeSeriesLineChart } from '@posthog/quill-charts'
import type { Series, TimeSeriesLineChartConfig } from '@posthog/quill-charts'

import { useChartTheme } from 'lib/charts/hooks'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { pluralize } from 'lib/utils/strings'
import { urls } from 'scenes/urls'
import { parseWebAnalyticsURL } from 'scenes/web-analytics/common'

import type {
    AEORankedBrandApi,
    AEORankedDomainApi,
    AEORankedPageApi,
} from 'products/web_analytics/frontend/generated/api.schemas'

import { pageReportPath } from '../pageReports/pageReportsUtils'
import { AiVisibilityBanner } from './AiVisibilityBanner'
import { AiVisibilityCard } from './AiVisibilityCard'
import { AiVisibilityDataCta } from './AiVisibilityDataCta'
import { AiVisibilityTable } from './AiVisibilityTable'
import { REPORT_TABLE_PAGE_SIZE } from './aiVisibilityTablePaging'
import { aiVisibilityTrafficCtasLogic } from './aiVisibilityTrafficCtasLogic'
import { contentAutopilotBrandDetailLogic } from './contentAutopilotBrandDetailLogic'
import { ContentAutopilotBrandTopicMatrix } from './ContentAutopilotBrandTopicMatrix'
import { ContentAutopilotCitationsLink } from './ContentAutopilotCitationsLink'
import { ContentAutopilotHeadToHead } from './ContentAutopilotHeadToHead'
import { contentAutopilotHeadToHeadModalLogic } from './contentAutopilotHeadToHeadModalLogic'
import { ContentAutopilotKpiDelta } from './ContentAutopilotKpiDelta'
import { contentAutopilotLogic } from './contentAutopilotLogic'
import { ContentAutopilotPromptsDisabled } from './ContentAutopilotPromptsDisabled'
import { contentAutopilotRankingsLogic } from './contentAutopilotRankingsLogic'
import { ContentAutopilotRankingsSkeleton } from './ContentAutopilotRankingsSkeleton'
import { ContentAutopilotRateBar } from './ContentAutopilotRateBar'
import { ContentAutopilotSentimentShareBar } from './ContentAutopilotSentimentShareBar'
import { ContentAutopilotSiteLabel } from './ContentAutopilotSiteLabel'
import { contentAutopilotTopicBrandModalLogic } from './contentAutopilotTopicBrandModalLogic'
import { rankingsHaveChange } from './rankingsReport'
import { formatShare, shareChange } from './shares'
import { segmentPrompts, windowRange } from './utils'
import { DAY_POINTS } from './visibilityChart'

const CHART_CONFIG: TimeSeriesLineChartConfig = {
    // The labels are calendar days, so UTC keeps each tick and tooltip date on its own day.
    xAxis: { interval: 'day', timezone: 'UTC' },
    yAxis: { format: 'percentage_scaled', showGrid: true },
    tooltip: { valueFormatter: (value: number) => (Number.isFinite(value) ? formatShare(value) : '-') },
    legend: { show: true },
    showCrosshair: true,
    // Straight segments, because a curve invents values between days.
    curve: 'linear',
}

// The table's own container: a narrow tile drops these columns before anything has to scroll sideways.
const FROM_MD = 'hidden @md/ai-visibility-table:table-cell'
const FROM_XL = 'hidden @xl/ai-visibility-table:table-cell'
const FILL = 'w-full max-w-0'

const VisibilityChart = (): JSX.Element | null => {
    const { chart, rankingsLoading } = useValues(contentAutopilotRankingsLogic)
    const theme = useChartTheme()
    const series = useMemo<Series[]>(
        () =>
            (chart?.series ?? []).map(({ domain, label, colorIndex, data }) => ({
                key: domain,
                label,
                color: theme.colors[colorIndex % theme.colors.length],
                data,
                points: DAY_POINTS,
            })),
        [chart, theme]
    )
    if (!chart) {
        return null
    }
    return (
        <div
            className={cn('flex min-h-64 min-w-0 flex-1 flex-col', rankingsLoading && 'opacity-50')}
            aria-busy={rankingsLoading}
        >
            {chart.hasData ? (
                <TimeSeriesLineChart series={series} labels={chart.labels} theme={theme} config={CHART_CONFIG} />
            ) : (
                <Empty className="flex-1" data-attr="content-autopilot-rankings-chart-empty">
                    <EmptyHeader>
                        <EmptyDescription>No answer in this date range names a brand you track.</EmptyDescription>
                    </EmptyHeader>
                </Empty>
            )}
        </div>
    )
}

const TopicMatrix = (): JSX.Element | null => {
    const { rankings, topicMatrix, matrixMetric, rankingsLoading } = useValues(contentAutopilotRankingsLogic)
    const { setMatrixMetric } = useActions(contentAutopilotRankingsLogic)
    const { openTopicBrand } = useActions(contentAutopilotTopicBrandModalLogic)
    if (!rankings || !topicMatrix) {
        return null
    }
    return (
        <ContentAutopilotBrandTopicMatrix
            matrix={topicMatrix}
            metric={matrixMetric}
            loading={rankingsLoading}
            onMetricChange={setMatrixMetric}
            onOpenCell={(cell) =>
                openTopicBrand(
                    {
                        topic: cell.topic,
                        domain: cell.domain,
                        label: cell.label,
                        dateFrom: rankings.window_from,
                        dateTo: rankings.window_to,
                        branded: rankings.branded,
                        engine: rankings.engine,
                        rankingsTopic: rankings.topic,
                    },
                    matrixMetric
                )
            }
        />
    )
}

export const ContentAutopilotRankings = (): JSX.Element => {
    const { rankings, rankingsLoading, rankingsError, expandedCompetitor } = useValues(contentAutopilotRankingsLogic)
    const { ctas: dataCtas } = useValues(aiVisibilityTrafficCtasLogic)
    const { loadRankings, toggleCompetitor } = useActions(contentAutopilotRankingsLogic)
    const { openHeadToHead } = useActions(contentAutopilotHeadToHeadModalLogic)
    const { setWorkspaceTab } = useActions(contentAutopilotLogic)
    const { openBrandDetail } = useActions(contentAutopilotBrandDetailLogic)

    if (rankingsError === 'forbidden') {
        return <ContentAutopilotPromptsDisabled />
    }
    if (rankingsError === 'failed') {
        return (
            <AiVisibilityBanner
                type="error"
                action={{ children: 'Try again', onClick: loadRankings, loading: rankingsLoading }}
            >
                Couldn't load the rankings. Try again, and if it keeps happening contact support.
            </AiVisibilityBanner>
        )
    }
    if (!rankings) {
        return <ContentAutopilotRankingsSkeleton />
    }
    const narrowed = rankings.engine !== null || rankings.topic !== null
    if (rankings.answers === 0 && (narrowed || rankings.branded !== 'all')) {
        return (
            <section className="flex flex-col gap-4" data-attr="content-autopilot-rankings">
                <Empty data-attr="content-autopilot-rankings-segment-empty">
                    <EmptyHeader>
                        <EmptyTitle>
                            No answers to {segmentPrompts(rankings.branded)} {windowRange(rankings)}
                            {narrowed ? ' that match these filters' : ''}
                        </EmptyTitle>
                        <EmptyDescription>Choose other filters above to see the other answers.</EmptyDescription>
                    </EmptyHeader>
                </Empty>
            </section>
        )
    }
    if (rankings.answers === 0) {
        return (
            <Empty data-attr="content-autopilot-rankings-empty">
                <EmptyHeader>
                    <EmptyTitle>No answers yet</EmptyTitle>
                    <EmptyDescription>
                        Rankings compare the answers to your prompts. Once you track prompts, the daily run fills this
                        in.
                    </EmptyDescription>
                </EmptyHeader>
                <EmptyContent>
                    <Button
                        variant="outline"
                        onClick={() => setWorkspaceTab('prompts')}
                        data-attr="content-autopilot-rankings-empty-prompts"
                    >
                        Go to prompts
                    </Button>
                </EmptyContent>
            </Empty>
        )
    }

    const showChange = rankingsHaveChange(rankings.brands)

    return (
        <section className="@container/rankings flex flex-col gap-4" data-attr="content-autopilot-rankings">
            <div className="grid grid-cols-1 @5xl/rankings:grid-cols-2 gap-4">
                <AiVisibilityCard title="Visibility" className="h-full">
                    <VisibilityChart />
                </AiVisibilityCard>
                <AiVisibilityCard
                    title="Brands"
                    className="h-full"
                    footer={
                        showChange || rankings.brands.length === 0
                            ? undefined
                            : 'Change appears once the earlier period has enough answers.'
                    }
                    actions={
                        <Button
                            variant="outline"
                            size="sm"
                            onClick={() => setWorkspaceTab('settings')}
                            data-attr="content-autopilot-rankings-edit-competitors"
                        >
                            Edit competitors
                        </Button>
                    }
                >
                    <AiVisibilityTable<AEORankedBrandApi>
                        size="small"
                        embedded
                        loading={rankingsLoading}
                        data-attr="content-autopilot-rankings-brands"
                        pagination={{ pageSize: REPORT_TABLE_PAGE_SIZE }}
                        emptyState="No brand was named in these answers."
                        dataSource={rankings.brands}
                        rowKey="domain"
                        rowStatus={(brand) => (brand.is_target ? 'highlighted' : null)}
                        onRow={(brand) =>
                            brand.head_to_head
                                ? {
                                      onClick: (event) => {
                                          // The brand's own link and buttons keep their click.
                                          if (!(event.target as HTMLElement).closest('a, button')) {
                                              toggleCompetitor(brand.domain)
                                          }
                                      },
                                  }
                                : {}
                        }
                        expandable={{
                            noIndent: true,
                            rowExpandable: (brand) => brand.head_to_head !== null,
                            isRowExpanded: (brand) => brand.domain === expandedCompetitor,
                            onRowExpand: (brand) => toggleCompetitor(brand.domain),
                            onRowCollapse: (brand) => toggleCompetitor(brand.domain),
                            expandedRowRender: (brand) =>
                                brand.head_to_head ? (
                                    <ContentAutopilotHeadToHead
                                        headToHead={brand.head_to_head}
                                        ownName={rankings.brands.find((ranked) => ranked.is_target)?.name ?? 'You'}
                                        name={rankings.competitors_confirmed ? brand.name : brand.domain}
                                        domain={brand.domain}
                                        onOpenTopic={(topic) =>
                                            openHeadToHead({
                                                domain: brand.domain,
                                                name: rankings.competitors_confirmed ? brand.name : brand.domain,
                                                topic,
                                                dateFrom: rankings.window_from,
                                                dateTo: rankings.window_to,
                                                branded: rankings.branded,
                                                engine: rankings.engine,
                                            })
                                        }
                                    />
                                ) : null,
                        }}
                        columns={[
                            {
                                title: '#',
                                key: 'rank',
                                width: 0,
                                render: (_, brand) => (
                                    <span className="tabular-nums text-muted-foreground">
                                        {rankings.brands.indexOf(brand) + 1}
                                    </span>
                                ),
                            },
                            {
                                title: 'Brand',
                                key: 'domain',
                                className: FILL,
                                render: (_, brand) => {
                                    const named = rankings.competitors_confirmed && !brand.is_target
                                    const label = named ? brand.name : brand.domain
                                    const brandId = brand.brand_id
                                    return (
                                        <ContentAutopilotSiteLabel
                                            domain={brand.domain}
                                            isTarget={brand.is_target}
                                            subtitle={named ? brand.domain : undefined}
                                        >
                                            {brandId ? (
                                                <Button
                                                    variant="link-foreground"
                                                    size="sm"
                                                    left
                                                    nativeButton={false}
                                                    render={
                                                        <LinkPrimitive
                                                            to={urls.webAnalyticsContentAutopilotBrand(brandId)}
                                                            onClick={(event) => {
                                                                if (
                                                                    !event.metaKey &&
                                                                    !event.ctrlKey &&
                                                                    !event.shiftKey
                                                                ) {
                                                                    event.preventDefault()
                                                                    openBrandDetail(brandId)
                                                                }
                                                            }}
                                                        />
                                                    }
                                                    // Without padding, every name starts where the domain under it does.
                                                    className="max-w-full min-w-0 shrink px-0"
                                                    title={label}
                                                    data-attr="content-autopilot-rankings-brand-open"
                                                >
                                                    <span className="truncate">{label}</span>
                                                </Button>
                                            ) : (
                                                <span className="truncate">{label}</span>
                                            )}
                                        </ContentAutopilotSiteLabel>
                                    )
                                },
                            },
                            {
                                title: 'Visibility',
                                key: 'visibility',
                                tooltip: 'The share of these answers that name the brand or cite its site.',
                                align: 'right',
                                render: (_, brand) => (
                                    <ContentAutopilotRateBar
                                        rate={brand.visibility}
                                        tooltip={`Out of ${pluralize(rankings.answers, 'answer')}`}
                                    />
                                ),
                            },
                            {
                                title: 'Change',
                                key: 'previous_visibility',
                                align: 'right',
                                className: FROM_MD,
                                isHidden: !showChange,
                                tooltip: `Change in visibility against the ${rankings.days} days before, in percentage points. Blank when the earlier days have too few answers to compare.`,
                                render: (_, brand) => {
                                    const change = shareChange(brand.visibility, brand.previous_visibility)
                                    if (change === null) {
                                        return <span className="text-muted-foreground">-</span>
                                    }
                                    return (
                                        <ContentAutopilotKpiDelta
                                            delta={{
                                                label:
                                                    change === 0
                                                        ? 'No change'
                                                        : `${change > 0 ? '+' : ''}${change} pts`,
                                                direction: change > 0 ? 'up' : change < 0 ? 'down' : 'flat',
                                                tooltip: `${change > 0 ? '+' : ''}${change} percentage points against the ${rankings.days} days before`,
                                            }}
                                        />
                                    )
                                },
                            },
                            {
                                title: 'Positive sentiment',
                                key: 'positive_share',
                                align: 'right',
                                className: FROM_XL,
                                tooltip:
                                    'How the answers naming the brand speak about it: positive in green, neutral in gray and negative in red. The number is the positive share. Blank until those answers are scored.',
                                render: (_, brand) => <ContentAutopilotSentimentShareBar brand={brand} />,
                            },
                        ]}
                    />
                </AiVisibilityCard>
            </div>
            <TopicMatrix />
            <div className="grid grid-cols-1 items-start @3xl/rankings:grid-cols-2 gap-4">
                <AiVisibilityCard title="Sites the engines cite most">
                    <AiVisibilityTable<AEORankedDomainApi>
                        size="small"
                        embedded
                        loading={rankingsLoading}
                        data-attr="content-autopilot-rankings-domains"
                        pagination={{ pageSize: REPORT_TABLE_PAGE_SIZE }}
                        emptyState="No answer cited a site in this window."
                        dataSource={rankings.top_domains}
                        rowKey="domain"
                        columns={[
                            {
                                title: 'Site',
                                key: 'domain',
                                className: FILL,
                                render: (_, domain) => (
                                    <ContentAutopilotSiteLabel
                                        domain={domain.domain}
                                        isTarget={domain.is_target}
                                        isCompetitor={domain.is_competitor}
                                    >
                                        <ContentAutopilotCitationsLink
                                            lookup={{
                                                kind: 'domain',
                                                value: domain.domain,
                                                dateFrom: rankings.window_from,
                                                dateTo: rankings.window_to,
                                                branded: rankings.branded,
                                            }}
                                            source="rankings-sites"
                                        >
                                            {domain.domain}
                                        </ContentAutopilotCitationsLink>
                                    </ContentAutopilotSiteLabel>
                                ),
                            },
                            {
                                title: 'Cited in',
                                key: 'share_of_answers',
                                align: 'right',
                                tooltip: 'Share of answers that link to at least one page on the site.',
                                render: (_, domain) => <ContentAutopilotRateBar rate={domain.share_of_answers} />,
                            },
                            {
                                title: 'Pages',
                                key: 'urls',
                                align: 'right',
                                className: FROM_MD,
                                tooltip: 'Different pages on the site that answers cited.',
                                render: (_, domain) => <span className="tabular-nums">{domain.urls}</span>,
                            },
                        ]}
                    />
                </AiVisibilityCard>
                <div className="flex flex-col gap-4">
                    <AiVisibilityCard title="Pages the engines cite most">
                        <AiVisibilityTable<AEORankedPageApi>
                            size="small"
                            embedded
                            loading={rankingsLoading}
                            data-attr="content-autopilot-rankings-pages"
                            pagination={{ pageSize: REPORT_TABLE_PAGE_SIZE }}
                            emptyState="No answer cited a page in this window."
                            dataSource={rankings.top_pages}
                            rowKey="url"
                            columns={[
                                {
                                    title: 'Page',
                                    key: 'url',
                                    className: FILL,
                                    render: (_, page) => (
                                        <ContentAutopilotSiteLabel
                                            domain={parseWebAnalyticsURL(page.url).host ?? page.url}
                                            isTarget={page.is_target}
                                        >
                                            <ContentAutopilotCitationsLink
                                                lookup={{
                                                    kind: 'url',
                                                    value: page.url,
                                                    dateFrom: rankings.window_from,
                                                    dateTo: rankings.window_to,
                                                    branded: rankings.branded,
                                                    isOwnPage: page.is_target,
                                                }}
                                                source="rankings-pages"
                                                title={page.url}
                                            >
                                                {page.url.replace(/^https?:\/\//, '')}
                                            </ContentAutopilotCitationsLink>
                                        </ContentAutopilotSiteLabel>
                                    ),
                                },
                                {
                                    title: 'Cited in',
                                    key: 'share_of_answers',
                                    align: 'right',
                                    tooltip: 'Share of answers that link to this page.',
                                    render: (_, page) => <ContentAutopilotRateBar rate={page.share_of_answers} />,
                                },
                                {
                                    key: 'page_report',
                                    width: 0,
                                    // Only your own pages have traffic in web analytics to report on, and the external
                                    // button comes last so it lines up on every row.
                                    render: (_, page) => (
                                        <span className="flex items-center justify-end gap-1">
                                            {page.is_target ? (
                                                <Button
                                                    variant="outline"
                                                    size="sm"
                                                    nativeButton={false}
                                                    render={<LinkPrimitive to={pageReportPath(page.url)} />}
                                                    tooltip="See this page's traffic, including visits from AI assistants"
                                                    data-attr="content-autopilot-rankings-page-report"
                                                >
                                                    Page report
                                                </Button>
                                            ) : null}
                                            <Button
                                                size="icon-sm"
                                                nativeButton={false}
                                                render={<LinkPrimitive to={page.url} target="_blank" />}
                                                aria-label="Open the page"
                                                tooltip="Open the page"
                                                data-attr="content-autopilot-rankings-page-open"
                                            >
                                                <IconExternal />
                                            </Button>
                                        </span>
                                    ),
                                },
                            ]}
                        />
                    </AiVisibilityCard>
                    {dataCtas.map((cta) => (
                        <AiVisibilityDataCta key={cta} cta={cta} />
                    ))}
                </div>
            </div>
        </section>
    )
}
