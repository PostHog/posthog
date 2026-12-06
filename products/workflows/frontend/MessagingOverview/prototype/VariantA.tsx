// PROTOTYPE (throwaway): Option A, "Unified tabs", picked in Round 1. One Messaging scene folds the duplicated tabs
// of Workflows, Broadcasts and Transactional into one bar. `?variant=A1|A2` only changes the Overview:
// A1 puts the alerts right of the chart and a full-width health card below; A2 puts health right of the chart and
// the alerts and replays below.
import { LemonTabs } from 'lib/lemon-ui/LemonTabs'

import type { MessagingOverviewApi } from 'products/workflows/frontend/generated/api.schemas'

import { AlertsRail } from './AlertsRail'
import { HealthCard } from './HealthCard'
import { HeroChart } from './HeroChart'
import { VariantKey, setPrototypeParams, usePrototypeParams } from './prototypeParams'
import { DateRangeToggle, RealSection, SECTION_LABELS, SectionKey } from './RealSections'
import { PostClickReplaysCard } from './replay/PostClickReplaysCard'
import { UpcomingCard } from './UpcomingCard'

const TABS: SectionKey[] = [
    'overview',
    'messages',
    'activity',
    'audience',
    'calendar',
    'templates',
    'health',
    'channels',
    'settings',
]

const go = (section: SectionKey) => () => setPrototypeParams({ section, sub: '' }, { push: true })

function OverviewA1({ overview }: { overview: MessagingOverviewApi }): JSX.Element {
    return (
        <>
            <div className="grid gap-4 @min-[64rem]/main-content:grid-cols-[minmax(0,65fr)_minmax(0,35fr)]">
                <HeroChart overview={overview} />
                <AlertsRail overview={overview} />
            </div>
            <HealthCard overview={overview} onInspect={go('health')} wide />
            <div className="grid gap-4 @min-[64rem]/main-content:grid-cols-2">
                <UpcomingCard onOpenCalendar={go('calendar')} />
                <PostClickReplaysCard options={overview.filter_options} />
            </div>
        </>
    )
}

function OverviewA2({ overview }: { overview: MessagingOverviewApi }): JSX.Element {
    return (
        <>
            <div className="grid gap-4 @min-[64rem]/main-content:grid-cols-[minmax(0,65fr)_minmax(0,35fr)]">
                <HeroChart overview={overview} />
                <HealthCard overview={overview} onInspect={go('health')} />
            </div>
            <div className="grid gap-4 @min-[64rem]/main-content:grid-cols-2">
                <AlertsRail overview={overview} />
                <PostClickReplaysCard options={overview.filter_options} />
            </div>
            <UpcomingCard onOpenCalendar={go('calendar')} />
        </>
    )
}

function Overview({ overview, variant }: { overview: MessagingOverviewApi; variant: VariantKey }): JSX.Element {
    return (
        <div className="flex flex-col gap-4" data-attr="prototype-a-overview" data-layout={variant}>
            <div className="flex items-center gap-2">
                <DateRangeToggle />
            </div>
            {variant === 'A2' ? <OverviewA2 overview={overview} /> : <OverviewA1 overview={overview} />}
        </div>
    )
}

export function VariantA({ overview }: { overview: MessagingOverviewApi }): JSX.Element {
    const { section, variant } = usePrototypeParams()
    const active: SectionKey = (TABS as string[]).includes(section) ? (section as SectionKey) : 'overview'
    return (
        <div className="flex flex-col gap-4" data-attr="prototype-variant-a">
            <LemonTabs<SectionKey>
                activeKey={active}
                onChange={(next) =>
                    setPrototypeParams({ section: next === 'overview' ? '' : next, sub: '' }, { push: true })
                }
                sceneInset
                data-attr="prototype-a-tabs"
                tabs={TABS.map((key) => ({ key, label: SECTION_LABELS[key] }))}
            />
            {active === 'overview' ? (
                <Overview overview={overview} variant={variant} />
            ) : (
                <RealSection section={active} overview={overview} />
            )}
        </div>
    )
}
