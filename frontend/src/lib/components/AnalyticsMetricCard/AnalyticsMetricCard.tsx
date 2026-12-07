import clsx from 'clsx'
import type { ReactNode } from 'react'

import { IconChevronRight } from '@posthog/icons'
import { LemonSkeleton } from '@posthog/lemon-ui'
import {
    Metric,
    MetricDelta,
    MetricHeader,
    type MetricProps,
    MetricSparkline,
    MetricSubtitle,
    MetricTitle,
    MetricValue,
} from '@posthog/quill-components/metric'

export interface AnalyticsMetricCardProps extends Omit<
    Extract<MetricProps, { series?: undefined }>,
    'children' | 'series'
> {
    title: ReactNode
    compact?: boolean
    /** Render the change pill beside the headline value instead of in the title row. */
    changeBesideValue?: boolean
    loading?: boolean
    error?: ReactNode
    emptyMessage?: ReactNode
    onClick?: () => void
    selected?: boolean
    ariaLabel?: string
    /** Rendered above the clickable area, so it can hold its own buttons. */
    header?: ReactNode
    adornment?: ReactNode
}

/** Shared surface for analytics metrics; pass data/theme for a sparkline and showChange for comparisons. */
export function AnalyticsMetricCard({
    loading = false,
    error,
    emptyMessage = 'No data for this period',
    onClick,
    selected,
    ariaLabel,
    header,
    adornment,
    className,
    dataAttr,
    title,
    compact = false,
    changeBesideValue = false,
    ...metricProps
}: AnalyticsMetricCardProps): JSX.Element {
    const Content = onClick ? 'button' : 'div'
    const hasValue = metricProps.value != null || metricProps.data?.some(Number.isFinite)
    const label =
        title != null ? (
            <span
                className={clsx(
                    'inline-flex items-center gap-1',
                    compact && 'text-xs font-medium text-secondary',
                    selected && 'text-accent'
                )}
            >
                {title}
            </span>
        ) : null

    return (
        <div
            className={clsx(
                // overflow-hidden clips the edge-to-edge sparkline to the rounded corners, so the focus ring
                // sits on this element rather than on the button inside it.
                'relative flex min-w-0 flex-col overflow-hidden rounded border transition-colors has-[>button:focus-visible]:ring-2 has-[>button:focus-visible]:ring-accent',
                selected ? 'border-accent bg-accent-highlight-secondary' : 'border-primary bg-surface-primary',
                onClick && 'hover:border-accent',
                className
            )}
        >
            {header}
            <Content
                type={onClick ? 'button' : undefined}
                onClick={
                    onClick
                        ? (event) => {
                              event.stopPropagation()
                              onClick()
                          }
                        : undefined
                }
                aria-label={ariaLabel}
                aria-pressed={onClick ? selected : undefined}
                aria-busy={loading}
                data-attr={dataAttr}
                className={clsx(
                    'flex h-full w-full min-w-0 flex-col text-left',
                    compact ? 'py-2' : 'py-3',
                    onClick && 'cursor-pointer focus-visible:outline-none'
                )}
            >
                {loading ? (
                    <span className="flex w-full flex-col gap-2 px-3">
                        <LemonSkeleton className="h-3 w-16" />
                        <LemonSkeleton className={compact ? 'h-6 w-16' : 'h-9 w-24'} />
                        {!compact && <LemonSkeleton className="h-3 w-20" />}
                    </span>
                ) : error || !hasValue ? (
                    <span className="flex flex-col px-3">
                        {label && (
                            <span className={clsx('text-sm font-medium', compact ? 'mb-0.5' : 'mb-2')}>{label}</span>
                        )}
                        <span className={clsx('text-sm', error ? 'text-danger' : 'text-secondary')}>
                            {error || emptyMessage}
                        </span>
                    </span>
                ) : (
                    <Metric {...metricProps} className="w-full px-3">
                        {(label || !changeBesideValue) && (
                            // The spare height goes above the headline, so a wrapped title does not move it.
                            <MetricHeader className={clsx(!changeBesideValue && 'flex-1', !label && 'justify-end')}>
                                {label && <MetricTitle>{label}</MetricTitle>}
                                {!changeBesideValue && <MetricDelta />}
                            </MetricHeader>
                        )}
                        {changeBesideValue ? (
                            <>
                                {/* The headline shrinks with the card, so it shares one row with the pill at any width. */}
                                <div
                                    className={clsx(
                                        '@container flex items-center gap-2',
                                        label && (compact ? 'mt-0.5' : 'mt-2')
                                    )}
                                >
                                    <MetricValue
                                        className={
                                            compact
                                                ? 'text-xl font-semibold'
                                                : 'text-2xl @[11rem]:text-3xl @[15rem]:text-4xl'
                                        }
                                    />
                                    <MetricDelta className="ml-auto shrink-0" />
                                </div>
                                <MetricSubtitle className="mt-1 flex-1 truncate" />
                            </>
                        ) : (
                            <>
                                <MetricValue className={compact ? 'mt-0.5 text-xl font-semibold' : 'mt-2'} />
                                <MetricSubtitle className="mt-1" />
                            </>
                        )}
                        <MetricSparkline className={clsx('-mx-3', compact ? '-mb-2 mt-2' : '-mb-3 mt-3')} />
                    </Metric>
                )}
                {onClick && selected === undefined && (
                    <IconChevronRight className="absolute bottom-3 right-3 size-3 text-secondary" aria-hidden />
                )}
            </Content>
            {adornment}
        </div>
    )
}
