import { Activity, Bug, Flag, Globe, type LucideIcon, MessageSquare, TrendingUp } from 'lucide-react'

import { Button, Card, CardContent, cn, Text } from '@posthog/quill'

import type { HomeHighlight } from '../../../apps/home-data'
import { OpenLinkButton } from '../OpenLinkButton'

const KIND_ICONS: Record<HomeHighlight['kind'], LucideIcon> = {
    milestone: Flag,
    rising: TrendingUp,
    source: Globe,
    error: Bug,
    other: Activity,
}

export function HighlightCard({
    highlight,
    onAsk,
    onOpen,
}: {
    highlight: HomeHighlight
    onAsk: () => void
    onOpen: (url: string) => void
}): JSX.Element {
    const Icon = KIND_ICONS[highlight.kind]

    return (
        <Card size="sm" className="min-w-0">
            <CardContent className="flex min-w-0 flex-1 flex-col gap-1">
                <span className="flex min-w-0 items-center gap-1.5">
                    <Icon
                        aria-hidden
                        className={cn(
                            'size-3.5 shrink-0',
                            highlight.kind === 'error' ? 'text-destructive-foreground' : 'text-muted-foreground'
                        )}
                    />
                    <Text size="sm" weight="medium" render={<span />} className="truncate">
                        {highlight.title}
                    </Text>
                </span>
                <span
                    translate="no"
                    className="truncate text-xl font-semibold tracking-tight text-foreground tabular-nums"
                >
                    {highlight.value}
                </span>
                {highlight.detail ? (
                    <Text size="xs" variant="muted" className="line-clamp-2">
                        {highlight.detail}
                    </Text>
                ) : null}
            </CardContent>
            <div className="flex flex-wrap gap-2 px-3">
                <Button variant="outline" size="sm" onClick={onAsk}>
                    <MessageSquare data-icon="inline-start" aria-hidden />
                    Ask why
                </Button>
                {highlight.url ? (
                    <OpenLinkButton url={highlight.url} onOpen={onOpen}>
                        Open
                    </OpenLinkButton>
                ) : null}
            </div>
        </Card>
    )
}
