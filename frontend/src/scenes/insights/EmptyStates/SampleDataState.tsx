import './SampleDataState.scss'

import clsx from 'clsx'
import { useValues } from 'kea'
import { useEffect, useState, type ReactNode } from 'react'
import { TextMorph } from 'torph/react'

import { LemonButton, LemonTag, Spinner, Tooltip } from '@posthog/lemon-ui'
import { BarChart, LineChart, PieChart, ProportionBar } from '@posthog/quill-charts'
import type {
    BarChartConfig,
    LineChartConfig,
    PieChartConfig,
    ProportionBarConfig,
    Series,
} from '@posthog/quill-charts'

import { useChartTheme } from 'lib/charts/hooks'
import { CommandBlock } from 'lib/components/CommandBlock/CommandBlock'
import { useWizardCommand } from 'lib/onboarding/useWizardCommand'
import { inStorybook } from 'lib/utils/dom'
import { humanFriendlyNumber } from 'lib/utils/numbers'
import { setupWizardStatusLogic } from 'scenes/insights/EmptyStates/setupWizardStatusLogic'

import { SampleDataTag } from './SampleDataTag'

export type SampleDataVariant = 'line' | 'bar' | 'pie' | 'proportionBar' | 'funnel' | 'number' | 'table'

const WEEK_LABELS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']
const LINE_SERIES: Series[] = [
    { key: 'pageviews', label: 'Pageviews', data: [34, 27, 41, 38, 52, 46, 61], fill: { opacity: 0.1 } },
    { key: 'signups', label: 'Sign-ups', data: [12, 16, 14, 22, 19, 26, 31] },
]
const BAR_SERIES: Series[] = [{ key: 'events', label: 'Events', data: [16, 24, 13, 30, 21, 38, 29] }]
const FUNNEL_LABELS = ['Step 1', 'Step 2', 'Step 3', 'Step 4']
const FUNNEL_SERIES: Series[] = [{ key: 'steps', label: 'Users', data: [412, 265, 179, 112] }]
const PIE_SERIES: Series[] = [
    { key: 'organic', label: 'Organic search', data: [46] },
    { key: 'direct', label: 'Direct', data: [31] },
    { key: 'referral', label: 'Referral', data: [23] },
]
const TABLE_HEADER = ['Event', 'Users', 'Count']
const TABLE_ROWS = [
    ['Pageview', '512', '1,284'],
    ['Sign up', '76', '91'],
    ['Purchase', '24', '30'],
    ['Invite teammate', '12', '16'],
]
// Cycled through by the "number" variant, morphing from one to the next
const SAMPLE_NUMBERS = [1284, 1327, 1291, 1362, 1408, 1373]

// The numbers above are invented, so nothing may read them back out. The stylesheet also makes the
// chart ignore the pointer; turning the tooltip off here keeps that true if a layout change
// reinstates pointer events.
const NO_TOOLTIP = { enabled: false } as const
const LINE_CONFIG: LineChartConfig = { showGrid: true, showCrosshair: true, tooltip: NO_TOOLTIP }
const BAR_CONFIG: BarChartConfig = { barCornerRadius: 2, tooltip: NO_TOOLTIP }
const PIE_CONFIG: PieChartConfig = { tooltip: NO_TOOLTIP }
const PROPORTION_BAR_CONFIG: ProportionBarConfig = { tooltip: NO_TOOLTIP, legend: { show: false } }

function SampleNumber({ animate }: { animate: boolean }): JSX.Element {
    const [valueIndex, setValueIndex] = useState(0)

    useEffect(() => {
        if (!animate) {
            return
        }
        const interval = setInterval(() => setValueIndex((index) => (index + 1) % SAMPLE_NUMBERS.length), 4000)
        return () => clearInterval(interval)
    }, [animate])

    return (
        <div className="SampleDataState__number flex flex-col items-center gap-1">
            <TextMorph as="div" className="text-4xl font-semibold tabular-nums text-secondary">
                {humanFriendlyNumber(SAMPLE_NUMBERS[valueIndex])}
            </TextMorph>
            <div className="SampleDataState__row-cell w-16" />
        </div>
    )
}

/** Sample values for a table the card shows in place of its own made-up rows. */
export interface SampleTableContent {
    header: ReactNode[]
    /** One cell per header column. A `null` cell shows a skeleton bar. */
    rows: ReactNode[][]
    dataAttr?: string
}

function SampleTable({ table }: { table?: SampleTableContent }): JSX.Element {
    return (
        <div
            className="w-full max-w-120 self-center m-4 rounded border overflow-hidden text-secondary"
            data-attr={table?.dataAttr}
            // The cells can hold links and popovers for invented records, so `inert` keeps them away
            // from the pointer, the keyboard and assistive tech. React 18 types lack the attribute.
            {...(table ? { inert: '' } : {})}
        >
            <div className="flex items-center gap-3 px-3 py-2 bg-surface-secondary text-xs font-semibold">
                {(table?.header ?? TABLE_HEADER).map((label, cellIndex) => (
                    <div
                        key={cellIndex}
                        className={clsx('flex-1', table ? 'min-w-0 truncate' : cellIndex > 0 && 'text-right')}
                    >
                        {label}
                    </div>
                ))}
            </div>
            {(table?.rows ?? TABLE_ROWS).map((cells, index) => (
                <div
                    key={index}
                    className="SampleDataState__row flex items-center gap-3 px-3 py-2 border-t text-sm"
                    // eslint-disable-next-line react/forbid-dom-props
                    style={{ animationDelay: `${index * 110}ms` }}
                >
                    {table
                        ? cells.map((value, cellIndex) => (
                              <div key={cellIndex} className="flex-1 min-w-0 truncate">
                                  {value ?? <div className="SampleDataState__row-cell w-16 max-w-full" />}
                              </div>
                          ))
                        : cells.map((value, cellIndex) => (
                              <div
                                  key={cellIndex}
                                  className={clsx(
                                      'flex-1',
                                      cellIndex === 0 ? 'flex items-center gap-2' : 'text-right tabular-nums'
                                  )}
                              >
                                  {cellIndex === 0 ? (
                                      <>
                                          <div className="SampleDataState__row-cell h-3 w-3 shrink-0 rounded-full" />
                                          <span className="truncate">{value}</span>
                                      </>
                                  ) : (
                                      value
                                  )}
                              </div>
                          ))}
                </div>
            ))}
        </div>
    )
}

function SampleChart({ variant }: { variant: Exclude<SampleDataVariant, 'number' | 'table'> }): JSX.Element {
    const theme = useChartTheme()

    return (
        <div className="SampleDataState__chart">
            {variant === 'line' ? (
                <LineChart series={LINE_SERIES} labels={WEEK_LABELS} theme={theme} config={LINE_CONFIG} />
            ) : variant === 'bar' ? (
                <BarChart series={BAR_SERIES} labels={WEEK_LABELS} theme={theme} config={BAR_CONFIG} />
            ) : variant === 'funnel' ? (
                <BarChart series={FUNNEL_SERIES} labels={FUNNEL_LABELS} theme={theme} config={BAR_CONFIG} />
            ) : variant === 'proportionBar' ? (
                <ProportionBar series={PIE_SERIES} theme={theme} config={PROPORTION_BAR_CONFIG} />
            ) : (
                <PieChart series={PIE_SERIES} theme={theme} config={PIE_CONFIG} />
            )}
        </div>
    )
}

/** Obviously-fake placeholder chart shown instead of an empty state before a project has ingested any events. */
export function SampleDataState({
    variant = 'line',
    table,
    children,
}: {
    variant?: SampleDataVariant
    table?: SampleTableContent
    children?: ReactNode
}): JSX.Element {
    const { setupStatus, setupStatusLoading } = useValues(setupWizardStatusLogic)
    const { wizardCommand, isCloudOrDev } = useWizardCommand()
    const showTableNotice = variant === 'table' && !!table && children == null
    const showTestEventHint =
        !setupStatusLoading && (!setupStatus || (setupStatus.kind === 'pull_request' && setupStatus.pullRequest.merged))
    const isStatic =
        inStorybook() ||
        (typeof window !== 'undefined' && window.matchMedia?.('(prefers-reduced-motion: reduce)').matches)

    return (
        <div
            data-attr="insight-sample-data-state"
            className={clsx('SampleDataState', isStatic && 'SampleDataState--static')}
        >
            <div
                className={clsx(
                    'flex items-center gap-1',
                    showTableNotice ? 'flex-wrap justify-end px-4 pt-2' : 'SampleDataState__tag'
                )}
            >
                {showTableNotice && (
                    <span className="mr-auto text-sm font-medium">
                        No events received yet.
                        {showTestEventHint && ' Send a test event from your app.'}
                    </span>
                )}
                {setupStatus?.kind === 'pull_request' && !setupStatus.pullRequest.merged && (
                    <LemonButton size="xsmall" type="primary" to={setupStatus.pullRequest.url} targetBlank>
                        Merge setup PR
                    </LemonButton>
                )}
                {setupStatus?.kind === 'installing' && (
                    <Tooltip
                        title={
                            <div className="max-w-72 space-y-1.5 p-0.5">
                                <div className="font-semibold">Setup wizard is running</div>
                                <p className="m-0">
                                    The AI setup wizard is installing PostHog in the cloud, on a copy of your codebase.
                                    Once it's done, it will open a pull request for you to review and merge.
                                </p>
                            </div>
                        }
                        placement="bottom"
                        delayMs={0}
                    >
                        <LemonTag type="muted" className="gap-1 cursor-help">
                            <Spinner className="text-xs" frozen={isStatic} />
                            Installing PostHog...
                        </LemonTag>
                    </Tooltip>
                )}
                {!children && variant === 'line' && !setupStatus && !setupStatusLoading && isCloudOrDev && (
                    <Tooltip
                        title={
                            <div className="max-w-72 space-y-1.5 p-0.5">
                                <div className="font-semibold">AI setup wizard</div>
                                <p className="m-0">
                                    Run this command from the root of your project - the wizard detects your framework,
                                    installs the PostHog SDK, and starts sending events. Click to copy.
                                </p>
                            </div>
                        }
                        placement="bottom"
                        delayMs={0}
                    >
                        <span>
                            <CommandBlock
                                command={wizardCommand}
                                copyLabel="Setup wizard command"
                                ariaLabel="Copy setup wizard command"
                                size="sm"
                                decoration="rainbow"
                                condensed
                                // Sized down to sit flush with the LemonTag next to it
                                className="gap-1 px-1 py-0.5 rounded text-[0.6875rem] leading-4 bg-surface-primary border hover:border-accent"
                            />
                        </span>
                    </Tooltip>
                )}
                <SampleDataTag />
            </div>
            <div className={clsx('SampleDataState__viz', children && 'SampleDataState__viz--custom')}>
                {children ??
                    (variant === 'number' ? (
                        <SampleNumber animate={!isStatic} />
                    ) : variant === 'table' ? (
                        <SampleTable table={table} />
                    ) : (
                        <SampleChart variant={variant} />
                    ))}
            </div>
        </div>
    )
}
