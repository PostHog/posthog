import { Check, MessageSquare } from 'lucide-react'

import { Button, Card, CardContent, CardFooter, Text } from '@posthog/quill'
import { type ChartTheme, Sparkline } from '@posthog/quill-charts'

import type { HomeInsight } from '../../apps/home-data'
import { colorAt } from '../charts/theme'
import { type ChatDelivery, insightHeadline, insightTitle, refreshedAgo } from './home-view'

export interface InsightAsk {
    state: 'ready' | 'sending' | ChatDelivery
    busy: boolean
}

const ASK_TOOLTIPS: Partial<Record<InsightAsk['state'], string>> = {
    sent: 'Check the chat',
    copied: 'Paste it in a chat',
    refused: "Couldn't send this to the chat",
    unconfirmed: "Check the chat. If the message isn't there, ask again.",
}

const ASK_LABELS: Record<InsightAsk['state'], string> = {
    ready: 'Ask about this',
    sending: 'Ask about this',
    sent: 'Sent',
    copied: 'Copied',
    refused: 'Try again',
    unconfirmed: 'Ask again',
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
                            tooltip={ASK_TOOLTIPS[ask.state]}
                            disabledReason={
                                ask.busy && ask.state !== 'sending' ? 'Wait for the last message to send' : undefined
                            }
                            onClick={onAsk}
                        >
                            {ask.state === 'sent' || ask.state === 'copied' ? <Check /> : <MessageSquare />}
                            {ASK_LABELS[ask.state]}
                        </Button>
                    ) : null}
                </CardFooter>
            ) : null}
        </Card>
    )
}
