import { Button, Callout, CalloutActions, CalloutContent, CalloutDescription, CalloutIcon } from '@posthog/quill'

import type { HomeAction, HomeBriefingDays, HomeData, HomeInsight, HomeTile } from '../../apps/home-data'
import { ActivityTail } from './activity/ActivityTail'
import { KpiStrip } from './briefing/KpiStrip'
import { WhatChanged } from './briefing/WhatChanged'
import { ChartGallery } from './ChartGallery'
import { DashboardSection } from './dashboard/DashboardSection'
import {
    askAboutHighlightMessage,
    askAboutInsightMessage,
    askAboutMetricMessage,
    GALLERY_LIMIT,
    type HomeRetry,
} from './home-view'
import type { InsightAsk } from './InsightCard'
import { type HomeTrack, trackAction } from './track'
import type { AskInChat } from './useAskInChat'
import type { HomeSections } from './useHomeSections'

export type HomeAsk = (target: string, text: string, action: HomeAction, properties?: Record<string, unknown>) => void

const summaryKind = (insight: HomeInsight): string => insight.summary?.kind ?? 'none'
const insightTarget = (insight: HomeInsight): string => `insight:${insight.short_id}`

export function HomeDataState({
    data,
    sections,
    days,
    chat,
    ask,
    openLink,
    track,
    retry,
}: {
    data: HomeData
    // `null` when the host can't call tools, so only the charts that came with the page can show.
    sections: HomeSections | null
    days: HomeBriefingDays
    chat: AskInChat
    ask: HomeAsk
    openLink: (url: string) => void
    track: HomeTrack
    retry: HomeRetry | null
}): JSX.Element {
    const projectId = data.project_id
    const shownDays = sections?.briefing.briefing?.days ?? days

    const retryFrom = (via: string): HomeRetry | null =>
        retry && {
            retrying: retry.retrying,
            onRetry: () => {
                trackAction(track, 'refresh', { via })
                retry.onRetry()
            },
        }

    const askFor = (insight: HomeInsight): InsightAsk | null => {
        if (chat.mode !== 'message') {
            return null
        }
        const target = insightTarget(insight)
        const state =
            chat.pending === target
                ? 'sending'
                : chat.outcome?.target === target
                  ? chat.outcome.sent
                      ? 'sent'
                      : 'failed'
                  : 'ready'
        return { state, busy: chat.pending !== null }
    }

    const askAboutTile = (tile: HomeTile): void => {
        if (tile.url) {
            ask(`tile:${tile.id}`, askAboutInsightMessage({ url: tile.url }), 'ask_about_tile')
        }
    }

    const gallery = (
        <ChartGallery
            insights={data.insights.slice(0, GALLERY_LIMIT)}
            failed={data.insights_failed}
            retry={retryFrom('charts')}
            askFor={askFor}
            onOpen={(insight) => {
                openLink(insight.url)
                trackAction(track, 'open_insight', { summary_kind: summaryKind(insight) })
            }}
            onAsk={(insight) =>
                ask(insightTarget(insight), askAboutInsightMessage(insight), 'ask_about_insight', {
                    summary_kind: summaryKind(insight),
                })
            }
        />
    )
    const eventsRetry = retryFrom('events_check')

    return (
        <div className="flex flex-col gap-8">
            {data.has_events === null ? (
                <Callout tone="warning">
                    <CalloutIcon />
                    <CalloutContent>
                        <CalloutDescription>
                            {eventsRetry
                                ? "Couldn't check whether this project has events."
                                : "Couldn't check whether this project has events. Open PostHog to check."}
                        </CalloutDescription>
                    </CalloutContent>
                    {eventsRetry ? (
                        <CalloutActions>
                            <Button
                                variant="outline"
                                size="sm"
                                loading={eventsRetry.retrying}
                                onClick={eventsRetry.onRetry}
                            >
                                Try again
                            </Button>
                        </CalloutActions>
                    ) : null}
                </Callout>
            ) : null}
            {sections ? (
                <>
                    {sections.briefing.unsupported ? null : (
                        <div className="flex flex-col gap-4">
                            <KpiStrip
                                briefing={sections.briefing.briefing}
                                state={sections.briefing.state}
                                listening={false}
                                onAsk={(metric) =>
                                    ask(
                                        `metric:${metric.key}`,
                                        askAboutMetricMessage(projectId, metric, shownDays),
                                        'ask_about_metric',
                                        { metric: metric.key }
                                    )
                                }
                                onRetry={sections.briefing.retry}
                            />
                            <WhatChanged
                                briefing={sections.briefing.briefing}
                                state={sections.briefing.state}
                                onAsk={(highlight) =>
                                    ask(
                                        `highlight:${highlight.id}`,
                                        askAboutHighlightMessage(projectId, highlight, shownDays),
                                        'ask_about_highlight',
                                        { kind: highlight.kind }
                                    )
                                }
                                onOpen={openLink}
                                track={track}
                            />
                        </div>
                    )}
                    <DashboardSection
                        dashboard={sections.dashboard}
                        onAskTile={askAboutTile}
                        onOpen={openLink}
                        track={track}
                        fallback={gallery}
                    />
                    {sections.feed.status === 'unsupported' ? null : (
                        <ActivityTail feed={sections.feed} listening={false} onOpen={openLink} track={track} />
                    )}
                </>
            ) : (
                gallery
            )}
        </div>
    )
}
