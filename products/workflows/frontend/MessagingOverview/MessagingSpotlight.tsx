import { useActions, useValues } from 'kea'

import { IconTrending, IconWarning } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import { humanFriendlyNumber, percentage } from 'lib/utils/numbers'

import type { MessagingHighlightApi, MessagingOverviewApi } from 'products/workflows/frontend/generated/api.schemas'

import { KIND_LABELS, ratio } from './messagingMetrics'
import { messagingOverviewLogic } from './messagingOverviewLogic'
import { messagingPeekLogic } from './messagingPeekLogic'

interface SpotlightCard {
    key: string
    title: string
    tone: 'good' | 'warning' | 'neutral'
    value: string
    caption: string
    highlight: MessagingHighlightApi | null
}

type Highlights = MessagingOverviewApi['highlights']

function leadCard(highlights: Highlights): SpotlightCard {
    const lead = highlights.top_conversions
    if (lead && lead.value > 0) {
        return {
            key: 'top-conversions',
            title: 'Most conversions',
            tone: 'good',
            value: humanFriendlyNumber(lead.value),
            caption: lead.name,
            highlight: lead,
        }
    }
    return {
        key: 'top-volume',
        title: 'Most sent',
        tone: 'neutral',
        value: highlights.top_volume ? humanFriendlyNumber(highlights.top_volume.value) : '-',
        caption: highlights.top_volume?.name ?? 'Nothing sent in this period',
        highlight: highlights.top_volume,
    }
}

function watchOutCard(highlights: Highlights, needsAttention: number): SpotlightCard {
    const card = { key: 'watch-out', title: 'Watch out', highlight: highlights.watch_out } as const
    if (highlights.watch_out) {
        return {
            ...card,
            tone: 'warning',
            value: percentage(highlights.watch_out.value, 1),
            caption: `${highlights.watch_out.name} has the highest hard bounce or failure rate of the messages that need attention`,
        }
    }
    if (needsAttention > 0) {
        return {
            ...card,
            tone: 'warning',
            value: humanFriendlyNumber(needsAttention),
            caption: 'Messages need attention. See the Needs attention tab.',
        }
    }
    return { ...card, tone: 'neutral', value: 'All clear', caption: 'No message needs attention' }
}

function spotlightCards(overview: MessagingOverviewApi): SpotlightCard[] {
    const { highlights, totals, tab_counts } = overview
    const delivered = ratio(totals.email_delivered, totals.email_sent)
    const pushOpened = ratio(totals.push_opened, totals.push_sent)
    return [
        leadCard(highlights),
        {
            key: 'top-click-rate',
            title: 'Most clicks per send',
            tone: 'good',
            value: highlights.top_click_rate ? percentage(highlights.top_click_rate.value, 1) : '-',
            caption: highlights.top_click_rate?.name ?? 'No clicks yet on a message with enough sends',
            highlight: highlights.top_click_rate,
        },
        watchOutCard(highlights, tab_counts.needs_attention),
        {
            key: 'delivery',
            title: 'Delivery',
            tone: 'neutral',
            value: delivered === null ? '-' : percentage(delivered, 1),
            caption:
                pushOpened === null
                    ? 'Deliveries per email sent in this period'
                    : `Deliveries per email sent, and ${percentage(pushOpened, 1)} push opens per push sent`,
            highlight: null,
        },
    ]
}

export function MessagingSpotlight({ overview }: { overview: MessagingOverviewApi }): JSX.Element {
    const { openPeek, openPeekForHighlight } = useActions(messagingPeekLogic)
    const { openingHighlightId } = useValues(messagingPeekLogic)
    const { overviewLoading, selectionPending } = useValues(messagingOverviewLogic)

    return (
        <section className="grid gap-3 @min-[48rem]/main-content:grid-cols-4" data-attr="messaging-overview-spotlight">
            {spotlightCards(overview).map((card) => {
                const highlight = card.highlight
                const message = highlight
                    ? overview.messages.find((candidate) => candidate.workflow_id === highlight.workflow_id)
                    : undefined
                return (
                    <div
                        key={card.key}
                        className="flex min-w-0 flex-col gap-1 rounded-lg border bg-surface-primary p-3"
                        data-attr={`messaging-overview-spotlight-card-${card.key}`}
                    >
                        <span className="flex items-center gap-1 text-xs text-secondary">
                            {card.tone === 'warning' ? (
                                <IconWarning className="text-warning" />
                            ) : card.tone === 'good' ? (
                                <IconTrending className="text-success" />
                            ) : null}
                            <span>{card.title}</span>
                        </span>
                        <span className="text-xl font-semibold tabular-nums">{card.value}</span>
                        <span className="truncate text-xs text-secondary" title={card.caption}>
                            {card.caption}
                        </span>
                        {highlight && (
                            <LemonButton
                                size="xsmall"
                                type="tertiary"
                                className="mt-auto self-start"
                                loading={openingHighlightId === highlight.workflow_id}
                                disabledReason={
                                    openingHighlightId && openingHighlightId !== highlight.workflow_id
                                        ? 'Another message is still opening.'
                                        : overviewLoading || selectionPending
                                          ? 'The overview is still loading.'
                                          : undefined
                                }
                                onClick={() =>
                                    message
                                        ? openPeek(message)
                                        : openPeekForHighlight(highlight, {
                                              date_from: overview.date_from,
                                              date_to: overview.date_to,
                                          })
                                }
                                data-attr={`messaging-overview-spotlight-${card.key}`}
                            >
                                {`Open ${KIND_LABELS[highlight.kind].toLowerCase()}`}
                            </LemonButton>
                        )}
                    </div>
                )
            })}
        </section>
    )
}
