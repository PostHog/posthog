import { ExternalLink, RefreshCw, Sparkles } from 'lucide-react'

import { Button, Heading, Text, ToggleGroup, ToggleGroupItem } from '@posthog/quill'

import type { HomeBriefingDays } from '../../apps/home-data'
import { PostHogLogo } from '../PostHogLogo'
import type { HomeStatus } from './home-view'

export type HomeRefreshState = 'idle' | 'refreshing' | 'failed' | 'unsupported'

export interface HomePeriod {
    days: HomeBriefingDays
    onChange: (days: HomeBriefingDays) => void
}

export interface HomeBriefMe {
    loading: boolean
    onClick: () => void
}

const PERIODS: { days: HomeBriefingDays; label: string }[] = [
    { days: 7, label: '7 days' },
    { days: 30, label: '30 days' },
]

function LiveDot(): JSX.Element {
    return (
        <span className="flex items-center gap-1.5">
            <span className="relative flex size-2">
                <span className="absolute inline-flex size-full rounded-full bg-success opacity-60 motion-safe:animate-ping" />
                <span className="relative inline-flex size-2 rounded-full bg-success" />
            </span>
            <Text size="xs" variant="muted" render={<span />}>
                Live
            </Text>
        </span>
    )
}

export function HomeHeader({
    projectName,
    posthogUrl,
    live,
    period,
    briefMe,
    status,
    refresh,
    onRefresh,
    openLink,
}: {
    projectName: string
    posthogUrl: string
    live: boolean
    period: HomePeriod | null
    briefMe: HomeBriefMe | null
    status: HomeStatus | null
    refresh: HomeRefreshState
    onRefresh: () => void
    openLink: (url: string) => void
}): JSX.Element {
    const line = refresh === 'failed' ? { text: "Couldn't refresh. Try again.", failed: true } : status
    return (
        <header className="flex flex-col gap-1">
            <div className="flex flex-wrap items-center gap-3">
                <PostHogLogo size={24} />
                <div className="flex min-w-0 flex-1 items-center gap-3">
                    <Heading size="xl" render={<h1 />} className="truncate">
                        {projectName}
                    </Heading>
                    {live ? <LiveDot /> : null}
                </div>
                <div className="flex flex-wrap items-center gap-2">
                    {period ? (
                        <ToggleGroup
                            variant="outline"
                            size="sm"
                            aria-label="Period"
                            value={[String(period.days)]}
                            onValueChange={(value: string[]) => {
                                const next = PERIODS.find((option) => value.includes(String(option.days)))
                                if (next && next.days !== period.days) {
                                    period.onChange(next.days)
                                }
                            }}
                        >
                            {PERIODS.map((option) => (
                                <ToggleGroupItem key={option.days} value={String(option.days)}>
                                    {option.label}
                                </ToggleGroupItem>
                            ))}
                        </ToggleGroup>
                    ) : null}
                    {briefMe ? (
                        <Button variant="primary" size="sm" loading={briefMe.loading} onClick={briefMe.onClick}>
                            <Sparkles />
                            Brief me
                        </Button>
                    ) : null}
                    {refresh === 'unsupported' ? null : (
                        <Button
                            variant="default"
                            size="icon-sm"
                            aria-label="Refresh"
                            tooltip="Refresh"
                            loading={refresh === 'refreshing'}
                            onClick={onRefresh}
                        >
                            <RefreshCw />
                        </Button>
                    )}
                    <Button
                        variant="outline"
                        size="sm"
                        render={<a href={posthogUrl} target="_blank" rel="noreferrer" />}
                        onClick={(event) => {
                            event.preventDefault()
                            openLink(posthogUrl)
                        }}
                    >
                        Open in PostHog
                        <ExternalLink />
                    </Button>
                </div>
            </div>
            <Text
                size="xs"
                variant={line?.failed ? 'destructive' : 'muted'}
                role="status"
                className="min-h-4 text-right"
            >
                {line?.text}
            </Text>
        </header>
    )
}
