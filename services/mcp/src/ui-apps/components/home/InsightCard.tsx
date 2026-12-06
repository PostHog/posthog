import { Check, MessageSquare } from 'lucide-react'

import { Button, Card, CardContent, CardFooter, Text } from '@posthog/quill'
import { type ChartTheme, Sparkline } from '@posthog/quill-charts'

import type { HomeInsight } from '../../apps/home-data'
import { colorAt } from '../charts/theme'
import { insightHeadline, insightTitle, refreshedAgo } from './home-view'

export interface InsightAsk {
    state: 'ready' | 'sending' | 'sent' | 'failed'
    busy: boolean
}

export function InsightCard({
    insight,
    theme,
    now,
    ask,
    onOpen,
    onAsk,
}: {
    insight: HomeInsight
    theme: ChartTheme
    now: number
    ask: InsightAsk | null
    onOpen: () => void
    onAsk: () => void
}): JSX.Element {
    const headline = insightHeadline(insight.summary)
    const refreshed = refreshedAgo(insight.last_refresh, now)

    return (
        <Card size="sm" className="relative">
            <CardContent className="flex min-w-0 flex-col gap-2">
                <a
                    href={insight.url}
                    target="_blank"
                    rel="noreferrer"
                    onClick={(event) => {
                        event.preventDefault()
                        onOpen()
                    }}
                    className="text-sm font-semibold text-foreground after:absolute after:inset-0 after:z-[1] after:rounded-lg hover:after:bg-fill-hover focus-visible:outline-none focus-visible:after:ring-2 focus-visible:after:ring-inset focus-visible:after:ring-ring/30"
                >
                    <span className="line-clamp-2">{insightTitle(insight)}</span>
                </a>
                {headline ? (
                    <div className="flex min-w-0 flex-col gap-1">
                        <div className="flex min-w-0 items-baseline gap-2">
                            <span className="text-2xl font-semibold tabular-nums text-foreground">
                                {headline.value}
                            </span>
                            <Text size="xs" variant="muted" render={<span />} className="truncate">
                                {headline.caption}
                            </Text>
                        </div>
                        {headline.trend ? (
                            <Sparkline data={headline.trend} height={48} theme={theme} color={colorAt(0)} />
                        ) : null}
                    </div>
                ) : null}
            </CardContent>
            {refreshed || ask ? (
                <CardFooter className="mt-auto justify-between gap-2">
                    <Text size="xs" variant="muted" render={<span />}>
                        {refreshed}
                    </Text>
                    {ask ? (
                        <Button
                            variant="outline"
                            size="xs"
                            className="relative z-10"
                            loading={ask.state === 'sending'}
                            tooltip={
                                ask.state === 'failed'
                                    ? "Couldn't send this to the chat"
                                    : ask.state === 'sent'
                                      ? 'Check the chat'
                                      : undefined
                            }
                            disabledReason={
                                ask.busy && ask.state !== 'sending' ? 'Wait for the last message to send' : undefined
                            }
                            onClick={onAsk}
                        >
                            {ask.state === 'sent' ? <Check /> : <MessageSquare />}
                            {ask.state === 'sent' ? 'Sent' : ask.state === 'failed' ? 'Try again' : 'Ask about this'}
                        </Button>
                    ) : null}
                </CardFooter>
            ) : null}
        </Card>
    )
}
