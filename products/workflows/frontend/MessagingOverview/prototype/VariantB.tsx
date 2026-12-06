// PROTOTYPE (throwaway): Variant B, "Progressive canvas". No tab bar: the overview and the unified Messages
// table live on one home canvas. Health and "Sent to converted" expand into their deep dives in place, and the
// compact actions beside "+ New" open Activity, Calendar, Templates, Channels and Settings as focused sub-views,
// each with a way back.
import clsx from 'clsx'
import { useEffect, useState } from 'react'

import { IconArrowLeft, IconCalendar, IconGear, IconNotebook, IconPlug, IconPulse } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import type { MessagingOverviewApi } from 'products/workflows/frontend/generated/api.schemas'

import { AddChannelButton } from './AddChannelButton'
import { HealthCard } from './HealthCard'
import { HeroChart } from './HeroChart'
import { MessagesTable } from './MessagesTable'
import { setPrototypeParams, usePrototypeParams } from './prototypeParams'
import { RealSection, SECTION_DESCRIPTIONS, SECTION_LABELS, SectionKey } from './RealSections'

const SUB_VIEWS: SectionKey[] = ['health', 'performance', 'activity', 'calendar', 'templates', 'channels', 'settings']

const go = (section: SectionKey | '') => () => setPrototypeParams({ section }, { push: true })

export function VariantBActions(): JSX.Element {
    const { section } = usePrototypeParams()
    const items: { key: SectionKey; icon: JSX.Element }[] = [
        { key: 'activity', icon: <IconPulse /> },
        { key: 'calendar', icon: <IconCalendar /> },
        { key: 'templates', icon: <IconNotebook /> },
        { key: 'channels', icon: <IconPlug /> },
        { key: 'settings', icon: <IconGear /> },
    ]
    return (
        <div
            className="flex items-center gap-0.5 rounded-md border bg-surface-primary p-0.5"
            data-attr="prototype-b-actions"
        >
            {items.map((item) => (
                <LemonButton
                    key={item.key}
                    size="small"
                    type="tertiary"
                    icon={item.icon}
                    active={section === item.key}
                    onClick={go(section === item.key ? '' : item.key)}
                    tooltip={SECTION_DESCRIPTIONS[item.key]}
                    data-attr={`prototype-b-action-${item.key}`}
                >
                    <span className="hidden @min-[70rem]/main-content:inline">{SECTION_LABELS[item.key]}</span>
                </LemonButton>
            ))}
        </div>
    )
}

/** Fades and lifts a view in when it mounts, so moving between home and a deep dive reads as one canvas. */
function Reveal({ children, from = 'right' }: { children: React.ReactNode; from?: 'right' | 'grow' }): JSX.Element {
    const [shown, setShown] = useState(false)
    useEffect(() => {
        const frame = requestAnimationFrame(() => setShown(true))
        return () => cancelAnimationFrame(frame)
    }, [])
    return (
        <div
            className={clsx(
                'transition-[opacity,transform] duration-300 ease-out motion-reduce:transition-none',
                shown
                    ? 'translate-x-0 scale-100 opacity-100'
                    : from === 'grow'
                      ? 'origin-top-right scale-[0.97] opacity-0'
                      : 'translate-x-4 opacity-0'
            )}
        >
            {children}
        </div>
    )
}

function DeepDive({ section, overview }: { section: SectionKey; overview: MessagingOverviewApi }): JSX.Element {
    return (
        <Reveal from={section === 'health' || section === 'performance' ? 'grow' : 'right'}>
            <div className="flex flex-col gap-4" data-attr={`prototype-b-${section}`}>
                <div className="flex flex-wrap items-center gap-2 border-b pb-3">
                    <LemonButton
                        size="small"
                        type="secondary"
                        icon={<IconArrowLeft />}
                        onClick={go('')}
                        data-attr="prototype-back-to-messaging"
                    >
                        Messaging
                    </LemonButton>
                    <span className="text-tertiary">/</span>
                    <div className="flex min-w-0 flex-col leading-tight">
                        <h2 className="m-0 text-lg font-semibold">{SECTION_LABELS[section]}</h2>
                        {SECTION_DESCRIPTIONS[section] && (
                            <span className="text-xs text-secondary">{SECTION_DESCRIPTIONS[section]}</span>
                        )}
                    </div>
                    <div className="ml-auto">
                        {section === 'channels' && <AddChannelButton size="small" type="primary" withModal={false} />}
                    </div>
                </div>
                <RealSection section={section} overview={overview} />
            </div>
        </Reveal>
    )
}

export function VariantB({ overview }: { overview: MessagingOverviewApi }): JSX.Element {
    const { section } = usePrototypeParams()
    const active = (SUB_VIEWS as string[]).includes(section) ? (section as SectionKey) : null

    if (active) {
        return <DeepDive key={active} section={active} overview={overview} />
    }

    return (
        <Reveal>
            <div className="flex flex-col gap-5" data-attr="prototype-variant-b">
                <div className="grid gap-4 @min-[64rem]/main-content:grid-cols-[minmax(0,1fr)_25rem]">
                    <HeroChart overview={overview} onPerformance={go('performance')} />
                    <HealthCard overview={overview} onInspect={go('health')} />
                </div>
                <MessagesTable overview={overview} title="Messages" />
            </div>
        </Reveal>
    )
}
