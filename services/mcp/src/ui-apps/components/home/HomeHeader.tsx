import { RefreshCw, Sparkles } from 'lucide-react'

import { Button, Dot, Heading, Text } from '@posthog/quill'

import { PostHogLogo } from '../PostHogLogo'
import type { HedgehogModeStatus } from './hedgehog-mode-switch'
import { HedgehogModeToggle } from './HedgehogModeToggle'
import type { HomeStatus } from './home-view'
import { OpenLinkButton } from './OpenLinkButton'
import { type HomePeriod, PeriodPicker } from './PeriodPicker'

export type HomeRefreshState = 'idle' | 'refreshing' | 'failed' | 'unsupported'

export interface HomeHedgehogMode {
    status: HedgehogModeStatus
    onChange: (enabled: boolean) => void
}

export interface HomeBriefMe {
    loading: boolean
    onClick: () => void
}

function LiveDot(): JSX.Element {
    return (
        <span className="flex items-center gap-1.5">
            <Dot variant="success" pulse aria-hidden />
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
    hedgehogMode,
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
    hedgehogMode: HomeHedgehogMode | null
    openLink: (url: string) => void
}): JSX.Element {
    const line =
        refresh === 'failed'
            ? { text: "Couldn't refresh. Try again.", failed: true }
            : hedgehogMode?.status === 'failed'
              ? { text: "Couldn't load hedgehog mode. Try again.", failed: true }
              : status
    return (
        <header className="flex flex-col gap-1">
            <div className="flex flex-wrap items-center gap-3">
                <PostHogLogo size={24} />
                <div className="flex min-w-0 grow basis-48 items-center gap-3">
                    <Heading size="xl" render={<h1 />} className="truncate">
                        {projectName}
                    </Heading>
                    {live ? <LiveDot /> : null}
                </div>
                <div className="flex flex-wrap items-center gap-2">
                    {period ? <PeriodPicker days={period.days} onChange={period.onChange} /> : null}
                    {briefMe ? (
                        <Button variant="primary" size="sm" loading={briefMe.loading} onClick={briefMe.onClick}>
                            <Sparkles />
                            Brief me
                        </Button>
                    ) : null}
                    {hedgehogMode ? (
                        <HedgehogModeToggle status={hedgehogMode.status} onChange={hedgehogMode.onChange} />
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
                    <OpenLinkButton url={posthogUrl} onOpen={openLink} />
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
