import { IconInfo } from '@posthog/icons'
import { Spinner, Tooltip } from '@posthog/lemon-ui'
import { Sparkline } from '@posthog/quill-charts'

import { useChartTheme } from 'lib/charts/hooks'
import { cn } from 'lib/utils/css-classes'

import { formatQueryUsageChange } from './queryUsageSummary'

export interface DefinitionHeaderStatProps {
    title: string
    tooltip: string
    dataAttr: string
    loading: boolean
    failedMessage: string
    value: number | null
    /** Percent change against the 30 days before, or null when there is nothing to compare with. */
    change: number | null
    daily: { labels: string[]; data: number[] } | null
    subtitle: string | null
}

/** A 30-day stat in a definition page's header row: the total, its change, a daily sparkline and a subtitle. */
export function DefinitionHeaderStat({
    title,
    tooltip,
    dataAttr,
    loading,
    failedMessage,
    value,
    change,
    daily,
    subtitle,
}: DefinitionHeaderStatProps): JSX.Element {
    const theme = useChartTheme()

    return (
        <div className="flex flex-col flex-1 basis-48 min-w-48" data-attr={dataAttr}>
            <h5>
                {title}{' '}
                <Tooltip title={tooltip}>
                    <IconInfo className="text-sm" />
                </Tooltip>
            </h5>
            {loading ? (
                <Spinner textColored />
            ) : value === null ? (
                <Tooltip title={failedMessage}>
                    <b>-</b>
                </Tooltip>
            ) : (
                <>
                    <div className="flex items-center gap-2">
                        <b>{value.toLocaleString()}</b>
                        {change !== null && (
                            <span className={cn('text-xs font-semibold', change < 0 ? 'text-danger' : 'text-success')}>
                                {formatQueryUsageChange(change)}
                            </span>
                        )}
                        {daily && (
                            <div className="h-5 w-30">
                                <Sparkline
                                    data={daily.data}
                                    labels={daily.labels}
                                    theme={theme}
                                    height={20}
                                    fillOpacity={0}
                                    // The last day is today and still in progress.
                                    dashedFromIndex={Math.max(0, daily.data.length - 2)}
                                />
                            </div>
                        )}
                    </div>
                    {subtitle && <p className="text-secondary text-xs mt-1 mb-0">{subtitle}</p>}
                </>
            )}
        </div>
    )
}
