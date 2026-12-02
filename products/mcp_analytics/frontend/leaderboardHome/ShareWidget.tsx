import { type ReactNode, useMemo, useState } from 'react'

import { type ChartTheme, type TimeInterval, type TooltipContext } from '@posthog/quill-charts'
import { Button, ToggleGroup, ToggleGroupItem } from '@posthog/quill-primitives'

import { type AiLab } from 'lib/components/BrandMark/aiLabShades'
import { cn } from 'lib/utils/css-classes'
import { formatPercentage, sum } from 'lib/utils/numbers'

import { labShades, shadeColor } from '../colors'
import { Card, CardState } from '../dashboard/Card'
import { ChartSkeleton } from '../dashboard/ChartSkeleton'
import { ChartTooltip } from '../dashboard/ChartTooltip'
import { formatNumber } from '../dashboard/formatters'
import { ShareBarChart, type ShareBarRow } from '../dashboard/ShareBarChart'
import { type BucketedFacetRow, buildShareSeries, groupShareSeries, type ShareSeries } from './leaderboardShares'
import { LoadErrorMessage } from './LoadErrorMessage'
import { NoDataMessage } from './NoDataMessage'
import { ShareOverTimeChart, type ShareOverTimeSeries } from './ShareOverTimeChart'

// The bars hide the rest until someone expands the list. The percent-stacked over-time view folds them into "Other".
const TOP_ROWS = 6
// An expanded list scrolls past this many rows, so a long tail cannot stretch the card.
const EXPANDED_VISIBLE_ROWS = 10
const OTHER = 'Other'
const UNKNOWN = 'Unknown'

type ShareView = 'bars' | 'over-time'

interface BarMeta {
    calls: number
}

function renderTooltip(ctx: TooltipContext<BarMeta & { share: number }>): JSX.Element | null {
    const entry = ctx.seriesData[0]
    const meta = entry?.series.meta
    if (!entry || !meta) {
        return null
    }
    return (
        <ChartTooltip
            title={entry.series.label}
            rows={[
                ['Calls', formatNumber(meta.calls)],
                ['Share', formatPercentage(meta.share, { compact: true })],
            ]}
        />
    )
}

function seriesLabel(label: string, unknownLabel: string, labelOf: (label: string) => string): string {
    return label === UNKNOWN ? unknownLabel : label === OTHER ? label : labelOf(label)
}

// Palette by rank; Unknown a lighter gray than Other so they differ when stacked.
function shareColorOf(
    named: ShareSeries[],
    shown: ShareSeries[],
    theme: ChartTheme,
    brandColorOf: ((label: string) => string | undefined) | undefined,
    labOf: ((label: string) => AiLab | undefined) | undefined
): (label: string) => string | undefined {
    const spread = labOf
        ? labShades(
              shown.map((s) => s.label),
              labOf
          )
        : new Map<string, string>()
    const byLabel = new Map(
        named.map((s, index) => [
            s.label,
            spread.get(s.label) ?? brandColorOf?.(s.label) ?? theme.colors[index % theme.colors.length],
        ])
    )
    const unknownColor = shadeColor(theme.axisColor, 40)
    return (label) => byLabel.get(label) ?? (label === UNKNOWN ? unknownColor : theme.axisColor)
}

export function ShareWidget({
    title,
    description,
    rows,
    bucketKeys,
    loading,
    failed,
    theme,
    timezone,
    interval,
    dataAttr,
    labelOf = (label) => label,
    iconOf,
    brandColorOf,
    groupOf,
    labOf,
    overTimeSeriesOf,
    onSelect,
    onSelectOther,
    onSelectUnknown,
    unknownLabel = UNKNOWN,
    setupEmptyState,
    sensitive = false,
    defaultView = 'over-time',
}: {
    title: string
    description?: ReactNode
    rows: BucketedFacetRow[]
    bucketKeys: string[]
    loading: boolean
    failed: boolean
    theme: ChartTheme
    timezone: string
    interval: TimeInterval
    dataAttr: string
    labelOf?: (label: string) => string
    iconOf?: (label: string) => ReactNode
    /** Colors a named row, such as by its AI lab. Rows it leaves undefined take the palette color for their rank. */
    brandColorOf?: (label: string) => string | undefined
    /** Groups named rows that share a color family, such as an AI lab, so they stack next to each other over time. */
    groupOf?: (label: string) => string | undefined
    /** Replaces the over-time series, keeping their order. `brandColorOf` colors them. */
    /** Spreads each AI lab's shown rows over that lab's shades, ahead of `brandColorOf`. */
    labOf?: (label: string) => AiLab | undefined
    overTimeSeriesOf?: (rows: BucketedFacetRow[], bucketKeys: string[]) => ShareSeries[]
    /** Makes each named row clickable. Receives the clicked label and every named label, in order. */
    onSelect?: (label: string, labels: string[]) => void
    /** Makes the server's own "Other" row clickable, such as for unrecognized harnesses. */
    onSelectOther?: (labels: string[]) => void
    /** Makes the unknown row clickable. */
    onSelectUnknown?: () => void
    unknownLabel?: string
    setupEmptyState?: ReactNode
    /** Keeps the row labels, such as people's emails, out of session replay. */
    sensitive?: boolean
    /** The view the card opens on. */
    defaultView?: ShareView
}): JSX.Element {
    const [view, setView] = useState<ShareView>(defaultView)
    const [expanded, setExpanded] = useState(false)

    const { named, other, unknown } = useMemo(() => {
        const ranked = buildShareSeries(rows, bucketKeys, (label) => label, Infinity)
        return {
            named: ranked.filter((s) => s.label !== OTHER && s.label !== UNKNOWN),
            other: ranked.find((s) => s.label === OTHER),
            unknown: ranked.find((s) => s.label === UNKNOWN),
        }
    }, [rows, bucketKeys])

    // Folding a single value into "Other" would only hide its name, so a list one past the cut shows whole.
    const topRows = named.length === TOP_ROWS + 1 ? named.length : TOP_ROWS
    const folded = useMemo<ShareSeries[]>(
        () => [
            ...buildShareSeries(rows, bucketKeys, (label) => (label === UNKNOWN ? null : label), topRows),
            ...(unknown ? [unknown] : []),
        ],
        [rows, bucketKeys, topRows, unknown]
    )

    const colorOf = useMemo(
        () => shareColorOf(named, folded, theme, brandColorOf, labOf),
        [named, folded, theme, brandColorOf, labOf]
    )
    // Lab shades spread over the rows on screen, so the expanded list gets its own spread.
    const barColorOf = useMemo(
        () => (expanded ? shareColorOf(named, named, theme, brandColorOf, labOf) : colorOf),
        [expanded, named, theme, brandColorOf, labOf, colorOf]
    )

    // A long tail's "Other" bar can dwarf the top rows, so it stays out. Shares still count every call.
    const barSeries = expanded
        ? [...named, ...(other ? [other] : []), ...(unknown ? [unknown] : [])]
        : folded.filter((s) => s.label !== OTHER || named.length <= topRows)
    const totalCalls = useMemo(() => sum(folded.map((s) => sum(s.data))), [folded])
    const barRows = useMemo<ShareBarRow<BarMeta>[]>(
        () =>
            barSeries.map((s) => {
                const isCatchAll = s.label === OTHER || s.label === UNKNOWN
                const calls = sum(s.data)
                return {
                    key: s.label,
                    label: seriesLabel(s.label, unknownLabel, labelOf),
                    value: calls,
                    color: barColorOf(s.label),
                    icon: isCatchAll ? undefined : iconOf?.(s.label),
                    onClick:
                        s.label === OTHER
                            ? onSelectOther && (() => onSelectOther([OTHER]))
                            : s.label === UNKNOWN
                              ? onSelectUnknown
                              : onSelect &&
                                (() =>
                                    onSelect(
                                        s.label,
                                        named.map((series) => series.label)
                                    )),
                    meta: { calls },
                }
            }),
        [barSeries, barColorOf, labelOf, iconOf, onSelect, onSelectOther, onSelectUnknown, named, unknownLabel]
    )
    const overTimeSeries = useMemo<ShareOverTimeSeries[]>(() => {
        const series = overTimeSeriesOf
            ? [...overTimeSeriesOf(rows, bucketKeys), ...(unknown ? [unknown] : [])]
            : groupShareSeries(folded, (label) => (label === OTHER || label === UNKNOWN ? undefined : groupOf?.(label)))
        return series.map((s) => ({
            key: s.label,
            label: overTimeSeriesOf && s.label !== UNKNOWN ? s.label : seriesLabel(s.label, unknownLabel, labelOf),
            color:
                overTimeSeriesOf && s.label !== UNKNOWN
                    ? (brandColorOf?.(s.label) ?? theme.axisColor)
                    : colorOf(s.label),
            data: s.data,
        }))
    }, [
        folded,
        groupOf,
        colorOf,
        labelOf,
        unknownLabel,
        overTimeSeriesOf,
        rows,
        bucketKeys,
        brandColorOf,
        theme,
        unknown,
    ])

    return (
        <Card
            title={title}
            description={description}
            className="min-w-0"
            action={
                setupEmptyState ? undefined : (
                    <ToggleGroup
                        className="-my-1"
                        value={[view]}
                        onValueChange={(next) => next[0] && setView(next[0] as ShareView)}
                        aria-label={`${title} view`}
                    >
                        <ToggleGroupItem value="over-time" size="sm" data-attr={`${dataAttr}-view-over-time`}>
                            Over time
                        </ToggleGroupItem>
                        <ToggleGroupItem value="bars" size="sm" data-attr={`${dataAttr}-view-bars`}>
                            Bars
                        </ToggleGroupItem>
                    </ToggleGroup>
                )
            }
        >
            <CardState
                loading={loading}
                isEmpty={totalCalls === 0 || !!setupEmptyState}
                className={cn('min-h-48', sensitive && 'ph-no-capture')}
                skeleton={<ChartSkeleton kind={view === 'bars' ? 'shares' : 'line'} />}
                empty={failed ? <LoadErrorMessage /> : (setupEmptyState ?? <NoDataMessage />)}
            >
                {view === 'bars' ? (
                    <>
                        <ShareBarChart
                            rows={barRows}
                            totalCalls={totalCalls}
                            theme={theme}
                            tooltip={renderTooltip}
                            maxVisibleRows={expanded ? EXPANDED_VISIBLE_ROWS : undefined}
                            label={title}
                        />
                        {named.length > topRows ? (
                            <div>
                                <Button
                                    variant="link-muted"
                                    size="sm"
                                    className="px-0"
                                    onClick={() => setExpanded(!expanded)}
                                    data-attr={`${dataAttr}-${expanded ? 'show-top' : 'show-all'}`}
                                >
                                    {expanded ? `Show top ${TOP_ROWS}` : `Show all ${named.length}`}
                                </Button>
                            </div>
                        ) : null}
                    </>
                ) : (
                    <ShareOverTimeChart
                        labels={bucketKeys}
                        series={overTimeSeries}
                        theme={theme}
                        timezone={timezone}
                        interval={interval}
                    />
                )}
            </CardState>
        </Card>
    )
}
