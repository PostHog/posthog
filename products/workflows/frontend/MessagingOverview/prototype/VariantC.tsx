// PROTOTYPE (throwaway): Variant C, "3-job workspace". The tab bar holds only the three daily jobs: Overview,
// Messages and Activity. Health, Channels and Settings are contextual: they slide in as sheets from the Health card
// and the scene actions, and Templates and Calendar slide in from the Messages tab, so the job underneath stays put.
import { router } from 'kea-router'
import { useEffect, useState } from 'react'

import { IconCalendar, IconGear, IconNotebook, IconPlug, IconShield, IconX } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import { LemonTabs } from 'lib/lemon-ui/LemonTabs'

import type { MessagingOverviewApi } from 'products/workflows/frontend/generated/api.schemas'

import { ActivityLog } from './ActivityLog'
import { AddChannelButton } from './AddChannelButton'
import { HealthCard } from './HealthCard'
import { HeroChart } from './HeroChart'
import { MessagesTable } from './MessagesTable'
import { readPrototypeParams, setPrototypeParams, usePrototypeParams } from './prototypeParams'
import { DateRangeToggle, RealSection, SECTION_DESCRIPTIONS, SECTION_LABELS, SectionKey } from './RealSections'
import { UpcomingCard } from './UpcomingCard'

type JobKey = 'overview' | 'messages' | 'activity'
const JOBS: JobKey[] = ['overview', 'messages', 'activity']
const SHEETS: SectionKey[] = ['health', 'channels', 'settings', 'templates', 'calendar']

/** `?section=` holds the job, and `?section=<job>.<sheet>` a sheet open over it. */
function parseSection(section: string): { job: JobKey; sheet: SectionKey | null } {
    const [job, sheet] = section.split('.')
    return {
        job: (JOBS as string[]).includes(job) ? (job as JobKey) : 'overview',
        sheet: (SHEETS as string[]).includes(sheet) ? (sheet as SectionKey) : null,
    }
}

function openSheet(sheet: SectionKey | null): void {
    const { job } = parseSection(readPrototypeParams(router.values.searchParams).section)
    setPrototypeParams({ section: sheet ? `${job}.${sheet}` : job === 'overview' ? '' : job }, { push: !!sheet })
}

export function VariantCActions(): JSX.Element {
    const items: { key: SectionKey; icon: JSX.Element }[] = [
        { key: 'health', icon: <IconShield /> },
        { key: 'channels', icon: <IconPlug /> },
        { key: 'settings', icon: <IconGear /> },
    ]
    return (
        <div className="flex items-center gap-1" data-attr="prototype-c-actions">
            {items.map((item) => (
                <LemonButton
                    key={item.key}
                    size="small"
                    type="secondary"
                    icon={item.icon}
                    onClick={() => openSheet(item.key)}
                    tooltip={SECTION_DESCRIPTIONS[item.key]}
                    data-attr={`prototype-c-action-${item.key}`}
                >
                    <span className="hidden @min-[70rem]/main-content:inline">{SECTION_LABELS[item.key]}</span>
                </LemonButton>
            ))}
        </div>
    )
}

function Sheet({
    sheet,
    overview,
    onClose,
}: {
    sheet: SectionKey
    overview: MessagingOverviewApi
    onClose: () => void
}): JSX.Element {
    const [shown, setShown] = useState(false)
    useEffect(() => {
        const frame = requestAnimationFrame(() => setShown(true))
        const onKey = (event: KeyboardEvent): void => {
            if (
                event.key === 'Escape' &&
                !document.querySelector('[data-attr="prototype-open-message"], .LemonModal')
            ) {
                onClose()
            }
        }
        window.addEventListener('keydown', onKey)
        return () => {
            cancelAnimationFrame(frame)
            window.removeEventListener('keydown', onKey)
        }
    }, [onClose])
    return (
        <div className="fixed inset-0 z-[990]" data-attr={`prototype-c-sheet-${sheet}`}>
            <div
                className={`absolute inset-0 bg-black/25 transition-opacity duration-200 ${shown ? 'opacity-100' : 'opacity-0'}`}
                onClick={onClose}
                aria-hidden
            />
            <aside
                className={`absolute inset-y-0 right-0 flex w-[min(68rem,72vw)] min-w-[36rem] flex-col border-l bg-primary shadow-2xl transition-transform duration-300 ease-out motion-reduce:transition-none ${shown ? 'translate-x-0' : 'translate-x-full'}`}
                role="dialog"
                aria-label={SECTION_LABELS[sheet]}
            >
                <header className="flex shrink-0 items-center gap-2 border-b bg-surface-primary px-4 py-2.5">
                    <div className="flex min-w-0 flex-col leading-tight">
                        <h2 className="m-0 text-base font-semibold">{SECTION_LABELS[sheet]}</h2>
                        {SECTION_DESCRIPTIONS[sheet] && (
                            <span className="truncate text-xs text-secondary">{SECTION_DESCRIPTIONS[sheet]}</span>
                        )}
                    </div>
                    <div className="ml-auto flex items-center gap-1">
                        {sheet === 'channels' && <AddChannelButton size="small" type="primary" withModal={false} />}
                        <LemonButton
                            size="small"
                            icon={<IconX />}
                            onClick={onClose}
                            aria-label="Close"
                            data-attr="prototype-c-sheet-close"
                        />
                    </div>
                </header>
                <div className="@container/main-content min-h-0 flex-1 overflow-y-auto p-4">
                    <RealSection section={sheet} overview={overview} />
                </div>
            </aside>
        </div>
    )
}

function Overview({ overview, sheet }: { overview: MessagingOverviewApi; sheet: SectionKey | null }): JSX.Element {
    return (
        <div className="flex flex-col gap-4" data-attr="prototype-c-overview">
            <HeroChart overview={overview} height="h-72" />
            <div className="grid gap-4 @min-[64rem]/main-content:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]">
                <HealthCard
                    overview={overview}
                    onInspect={() => openSheet('health')}
                    withChannelModal={sheet !== 'channels'}
                />
                <UpcomingCard onOpenCalendar={() => openSheet('calendar')} />
            </div>
        </div>
    )
}

export function VariantC({ overview }: { overview: MessagingOverviewApi }): JSX.Element {
    const { section } = usePrototypeParams()
    const { job, sheet } = parseSection(section)

    return (
        <div className="flex flex-col gap-4" data-attr="prototype-variant-c">
            <LemonTabs<JobKey>
                activeKey={job}
                onChange={(next) => setPrototypeParams({ section: next === 'overview' ? '' : next }, { push: true })}
                sceneInset
                size="medium"
                data-attr="prototype-c-tabs"
                rightSlot={job === 'overview' ? <DateRangeToggle /> : undefined}
                tabs={JOBS.map((key) => ({
                    key,
                    label: <span className="px-1 text-[15px]">{SECTION_LABELS[key]}</span>,
                }))}
            />
            {job === 'overview' ? (
                <Overview overview={overview} sheet={sheet} />
            ) : job === 'messages' ? (
                <MessagesTable
                    overview={overview}
                    actions={
                        <>
                            <LemonButton
                                size="small"
                                type="secondary"
                                icon={<IconNotebook />}
                                onClick={() => openSheet('templates')}
                                data-attr="prototype-c-templates"
                            >
                                Templates
                            </LemonButton>
                            <LemonButton
                                size="small"
                                type="secondary"
                                icon={<IconCalendar />}
                                onClick={() => openSheet('calendar')}
                                data-attr="prototype-c-calendar"
                            >
                                Calendar
                            </LemonButton>
                        </>
                    }
                />
            ) : (
                <ActivityLog options={overview.filter_options} />
            )}
            {sheet && <Sheet key={sheet} sheet={sheet} overview={overview} onClose={() => openSheet(null)} />}
        </div>
    )
}
