// PROTOTYPE (throwaway): Variant A, "Unified tabs". One Messaging scene that folds the duplicated tabs of
// Workflows, Broadcasts and Transactional into one bar. Overview is a spacious dashboard; every other tab is the
// real view.
import { IconArrowRight, IconGear, IconList, IconNotebook, IconPlug, IconPulse, IconShield } from '@posthog/icons'

import { LemonTabs } from 'lib/lemon-ui/LemonTabs'
import { humanFriendlyNumber } from 'lib/utils/numbers'

import type { MessagingOverviewApi } from 'products/workflows/frontend/generated/api.schemas'

import { HealthCard } from './HealthCard'
import { HeroChart } from './HeroChart'
import { setPrototypeParams, usePrototypeParams } from './prototypeParams'
import { DateRangeToggle, RealSection, SECTION_LABELS, SectionKey } from './RealSections'
import { UpcomingCard } from './UpcomingCard'

const TABS: SectionKey[] = [
    'overview',
    'messages',
    'activity',
    'calendar',
    'templates',
    'health',
    'channels',
    'settings',
]

function JumpLinks({ overview }: { overview: MessagingOverviewApi }): JSX.Element {
    const links: { section: SectionKey; icon: JSX.Element; detail: string }[] = [
        {
            section: 'messages',
            icon: <IconList />,
            detail: `${humanFriendlyNumber(overview.filter_options.length)} messages · ${overview.tab_counts.needs_attention ?? 0} need attention`,
        },
        { section: 'activity', icon: <IconPulse />, detail: 'Every email sent, with delivery details' },
        { section: 'templates', icon: <IconNotebook />, detail: 'Reusable email and push content' },
        { section: 'health', icon: <IconShield />, detail: 'Reputation, limits and signals' },
        { section: 'channels', icon: <IconPlug />, detail: 'Domains, push and SMS providers' },
        { section: 'settings', icon: <IconGear />, detail: 'Opt-outs, suppression, settings' },
    ]
    return (
        <section
            className="flex min-w-0 flex-col gap-2 rounded-lg border bg-surface-primary p-4"
            data-attr="prototype-jump-links"
        >
            <h3 className="m-0 text-sm font-semibold">Jump to</h3>
            <div className="grid gap-1.5 @min-[40rem]/main-content:grid-cols-2 @min-[80rem]/main-content:grid-cols-3">
                {links.map((link) => (
                    <button
                        key={link.section}
                        type="button"
                        className="group/jump flex cursor-pointer items-center gap-2.5 rounded-md border border-transparent px-2.5 py-2 text-left hover:border-primary hover:bg-fill-button-tertiary-hover"
                        onClick={() => setPrototypeParams({ section: link.section }, { push: true })}
                    >
                        <span className="flex size-8 shrink-0 items-center justify-center rounded-md bg-surface-secondary text-base text-secondary">
                            {link.icon}
                        </span>
                        <span className="flex min-w-0 flex-1 flex-col leading-tight">
                            <span className="text-sm font-medium">{SECTION_LABELS[link.section]}</span>
                            <span className="truncate text-xs text-tertiary">{link.detail}</span>
                        </span>
                        <IconArrowRight className="shrink-0 text-tertiary opacity-0 transition-all group-hover/jump:translate-x-0.5 group-hover/jump:opacity-100" />
                    </button>
                ))}
            </div>
        </section>
    )
}

function Overview({ overview }: { overview: MessagingOverviewApi }): JSX.Element {
    const go = (section: SectionKey) => () => setPrototypeParams({ section }, { push: true })
    return (
        <div className="flex flex-col gap-4" data-attr="prototype-a-overview">
            <div className="flex items-center gap-2">
                <DateRangeToggle />
            </div>
            <div className="grid gap-4 @min-[64rem]/main-content:grid-cols-3">
                <HeroChart overview={overview} className="@min-[64rem]/main-content:col-span-2" />
                <HealthCard overview={overview} onInspect={go('health')} />
            </div>
            <div className="grid gap-4 @min-[64rem]/main-content:grid-cols-3">
                <UpcomingCard onOpenCalendar={go('calendar')} />
                <div className="@min-[64rem]/main-content:col-span-2">
                    <JumpLinks overview={overview} />
                </div>
            </div>
        </div>
    )
}

export function VariantA({ overview }: { overview: MessagingOverviewApi }): JSX.Element {
    const { section } = usePrototypeParams()
    const active: SectionKey = (TABS as string[]).includes(section) ? (section as SectionKey) : 'overview'
    return (
        <div className="flex flex-col gap-4" data-attr="prototype-variant-a">
            <LemonTabs<SectionKey>
                activeKey={active}
                onChange={(next) => setPrototypeParams({ section: next === 'overview' ? '' : next }, { push: true })}
                sceneInset
                data-attr="prototype-a-tabs"
                tabs={TABS.map((key) => ({ key, label: SECTION_LABELS[key] }))}
            />
            {active === 'overview' ? (
                <Overview overview={overview} />
            ) : (
                <RealSection section={active} overview={overview} />
            )}
        </div>
    )
}
