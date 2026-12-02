import { CSSProperties, useMemo } from 'react'
import { List } from 'react-window'

import { IconShare } from '@posthog/icons'
import { LemonButton, LemonTag, Link, Spinner, Tooltip } from '@posthog/lemon-ui'

import { AutoSizer } from 'lib/components/AutoSizer'
import { SizeProps } from 'lib/components/AutoSizer/AutoSizer'
import { Sparkline } from 'lib/components/Sparkline'
import { cn } from 'lib/utils/css-classes'
import { humanFriendlyLargeNumber, humanFriendlyNumber } from 'lib/utils/numbers'

import {
    useCanViewServiceMetrics,
    ViewServiceMetricsButton,
} from 'products/metrics/frontend/components/ViewServiceMetricsButton'

import { NO_SERVICE_LABEL, ServiceRow } from './logsServicesLogic'
import { copyServiceDeepLink, serviceViewerUrl } from './serviceViewerUrl'

const ROW_HEIGHT = 36
const HIGH_ERROR_RATE_PERCENT = 5
// The scroller needs an explicit pixel height, so these have to match the `h-6` and
// `h-7` classes that actually size the subtitle and the header.
const SUBTITLE_HEIGHT = 24
const HEADER_HEIGHT = 28

/** Shared by the header and every row so the columns line up either side of the scroller. */
const COLUMN_TEMPLATE = 'grid grid-cols-[minmax(0,1fr)_7rem_5rem_5rem_10rem] items-center gap-4'
/** The scroller's scrollbar takes width from its rows, so the header reserves the same gutter. */
const SCROLLBAR_GUTTER = 'overflow-hidden [scrollbar-gutter:stable]'

/**
 * Width the row actions reserve, so the header and the no-service placeholder line up with a
 * normal row. The metrics link is flag-gated, so it changes the count — and two buttons also sit
 * either side of the row's `gap-2`, which the reservation has to include.
 */
const actionsWidthClass = (withMetricsLink: boolean): string => (withMetricsLink ? 'w-14' : 'w-6')

interface ServicesListProps {
    services: ServiceRow[]
    loading: boolean
    /** Both the empty state and the subtitle read differently for a search result than for the whole project. */
    searchTerm: string
    /** The window these counts cover, so the metrics link opens on it rather than the metrics default. */
    dateFrom: string
    sparklineByService: Record<string, ServiceSparklineData>
    /** Called with the services on screen, so their sparklines load as the user scrolls. */
    onVisibleServicesChange: (serviceNames: string[]) => void
}

interface ServiceSparklineData {
    values: number[]
    labels: string[]
}

/**
 * Every service in the project, in one scroller. The aggregates query costs the same whether
 * it returns 25 rows or all of them, because the LIMIT lands after the GROUP BY.
 */
export function ServicesList({
    services,
    loading,
    searchTerm,
    dateFrom,
    sparklineByService,
    onVisibleServicesChange,
}: ServicesListProps): JSX.Element {
    const withMetricsLink = useCanViewServiceMetrics()
    const rowProps = useMemo(
        () => ({ services, withMetricsLink, dateFrom, sparklineByService }),
        [services, withMetricsLink, dateFrom, sparklineByService]
    )
    const highErrorCount = useMemo(
        () => services.filter((service) => service.error_rate * 100 > HIGH_ERROR_RATE_PERCENT).length,
        [services]
    )

    if (loading && services.length === 0) {
        return (
            <div className="flex items-center justify-center p-4">
                <Spinner />
            </div>
        )
    }

    if (services.length === 0) {
        return (
            <div className="p-4 text-center text-muted">
                {searchTerm ? 'No services match your search' : 'No services found in this time range'}
            </div>
        )
    }

    return (
        <AutoSizer
            renderProp={({ width, height }: SizeProps) => {
                if (!width || !height) {
                    return null
                }
                const listHeight = Math.max(ROW_HEIGHT, height - HEADER_HEIGHT - SUBTITLE_HEIGHT)
                return (
                    <div
                        className={cn('flex flex-col', loading && 'opacity-60 transition-opacity')}
                        // eslint-disable-next-line react/forbid-dom-props
                        style={{ width }}
                    >
                        <div className="h-6 shrink-0 text-xs px-2">
                            <span className="font-semibold">{countLabel(services.length, !!searchTerm)}</span>
                            {highErrorCount > 0 && (
                                <span className="text-danger font-semibold">
                                    {' '}
                                    · {humanFriendlyNumber(highErrorCount)} above {HIGH_ERROR_RATE_PERCENT}% error rate
                                </span>
                            )}
                        </div>
                        <ServicesListHeader withMetricsLink={withMetricsLink} />
                        <List<ServicesListRowProps>
                            className="[scrollbar-gutter:stable]"
                            // eslint-disable-next-line react/forbid-dom-props
                            style={{ width, height: listHeight }}
                            rowCount={services.length}
                            rowHeight={ROW_HEIGHT}
                            overscanCount={5}
                            rowComponent={ServicesListRow}
                            rowProps={rowProps}
                            onRowsRendered={({ startIndex, stopIndex }) =>
                                onVisibleServicesChange(
                                    services.slice(startIndex, stopIndex + 1).map((service) => service.service_name)
                                )
                            }
                        />
                    </div>
                )
            }}
        />
    )
}

function countLabel(serviceCount: number, searching: boolean): string {
    const noun = serviceCount === 1 ? 'service' : 'services'
    return `${humanFriendlyNumber(serviceCount)} ${searching ? 'matching ' : ''}${noun}`
}

function ServicesListHeader({ withMetricsLink }: { withMetricsLink: boolean }): JSX.Element {
    return (
        <div
            className={cn(
                'h-7 shrink-0 flex items-center gap-2 pr-2 border-b text-xs font-semibold text-secondary uppercase tracking-wide',
                SCROLLBAR_GUTTER
            )}
        >
            <div className={cn(COLUMN_TEMPLATE, 'flex-1 min-w-0 pl-2')}>
                <span>Service</span>
                <span>Volume trend</span>
                <span className="text-right">Logs</span>
                <span className="text-right">Error rate</span>
                <span>Rules</span>
            </div>
            {/* Matches the row actions, which have no column title of their own. */}
            <span className={cn('shrink-0', actionsWidthClass(withMetricsLink))} />
        </div>
    )
}

interface ServicesListRowProps {
    services: ServiceRow[]
    withMetricsLink: boolean
    dateFrom: string
    sparklineByService: Record<string, ServiceSparklineData>
}

function ServicesListRow({
    ariaAttributes,
    index,
    style,
    services,
    withMetricsLink,
    dateFrom,
    sparklineByService,
}: {
    ariaAttributes: { 'aria-posinset': number; 'aria-setsize': number; role: 'listitem' }
    index: number
    style: CSSProperties
} & ServicesListRowProps): JSX.Element {
    const service = services[index]
    // The placeholder rows stand for logs that carry no service name at all. `parseTagsFilter`
    // drops the empty value they map back to, so a link would open the viewer unfiltered.
    const deepLinkable = service.service_name !== NO_SERVICE_LABEL
    const cells = (
        <>
            <span className="truncate font-medium">{service.service_name}</span>
            <ServiceSparkline sparkline={sparklineByService[service.service_name]} />
            <span className="text-right tabular-nums">{humanFriendlyLargeNumber(service.log_count)}</span>
            <span className="text-right">
                <ErrorRateTag errorRate={service.error_rate} />
            </span>
            <ServiceRulesSummary rules={service.active_rules ?? []} />
        </>
    )
    const cellsClassName = cn(COLUMN_TEMPLATE, 'flex-1 min-w-0 h-full pl-2')
    return (
        <div
            {...ariaAttributes}
            // eslint-disable-next-line react/forbid-dom-props
            style={style}
            className="flex items-center gap-2 pr-2 border-b hover:bg-accent-highlight-secondary"
            data-attr="logs-services-row"
        >
            {deepLinkable ? (
                /* The link carries the row's left padding so clicking anywhere but the share cell navigates. */
                <Link subtle to={serviceViewerUrl(service.service_name)} className={cellsClassName}>
                    {cells}
                </Link>
            ) : (
                <Tooltip title="These logs have no service name, so the viewer can't filter to them">
                    <div className={cellsClassName}>{cells}</div>
                </Tooltip>
            )}
            {deepLinkable ? (
                <>
                    <ViewServiceMetricsButton
                        serviceName={service.service_name}
                        dateFrom={dateFrom}
                        size="xsmall"
                        noPadding
                        iconOnly
                        data-attr="logs-services-row-metrics"
                    />
                    <Tooltip title="Copy a link to the viewer filtered to this service">
                        <LemonButton
                            size="xsmall"
                            noPadding
                            icon={<IconShare />}
                            onClick={() => copyServiceDeepLink(service.service_name)}
                            data-attr="logs-services-row-share"
                        />
                    </Tooltip>
                </>
            ) : (
                /* Holds the row actions' width so the columns line up across every row. */
                <span className={cn('shrink-0', actionsWidthClass(withMetricsLink))} />
            )}
        </div>
    )
}

function ServiceSparkline({ sparkline }: { sparkline?: ServiceSparklineData }): JSX.Element {
    if (!sparkline || sparkline.values.length === 0) {
        return <span className="text-muted">-</span>
    }
    return (
        <div className="h-6">
            <Sparkline data={sparkline.values} labels={sparkline.labels} type="line" className="w-full h-full" />
        </div>
    )
}

/** Only rates worth a look get a colour, so they stand out in a long list. */
function ErrorRateTag({ errorRate }: { errorRate: number }): JSX.Element {
    const label = `${(errorRate * 100).toFixed(1)}%`
    if (errorRate < 0.01) {
        return <span className="text-secondary tabular-nums">{label}</span>
    }
    return <LemonTag type={errorRate > 0.1 ? 'danger' : 'warning'}>{label}</LemonTag>
}

function ServiceRulesSummary({ rules }: { rules: NonNullable<ServiceRow['active_rules']> }): JSX.Element {
    if (rules.length === 0) {
        return <span className="text-muted">-</span>
    }
    const [first, ...rest] = rules
    return (
        <Tooltip title={rules.map((rule) => rule.rule_name).join(', ')}>
            <span className="flex items-center gap-1 min-w-0 cursor-default">
                <span className="truncate">{first.rule_name}</span>
                {rest.length > 0 && <span className="shrink-0 text-muted">+{rest.length}</span>}
            </span>
        </Tooltip>
    )
}
