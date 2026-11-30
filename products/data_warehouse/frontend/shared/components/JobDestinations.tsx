import { Tooltip } from 'lib/lemon-ui/Tooltip'
import { cn } from 'lib/utils/css-classes'

import {
    ExternalDataDestinationApi,
    ExternalDataJobSinkApi,
} from 'products/warehouse_sources/frontend/generated/api.schemas'

import { DESTINATION_ICON_MAP, destinationTypeLabel } from './DestinationIcon'
import { destinationTarget } from './destinationTarget'

export interface JobDestinationsProps {
    /** Snapshotted on the run when it started. Empty on a run that wrote to the warehouse alone. */
    destinationIds: readonly string[]
    /** Every destination the project has, so ids can be named. Absent until the lookup mounts. */
    destinationsById?: Record<string, ExternalDataDestinationApi>
    /** True while `destinationsById` is still being fetched, so an id is not yet unknown. */
    loading?: boolean
    failedDestinationId?: string
    /** What happened to each destination, on a run that recorded its sinks. */
    sinks?: readonly ExternalDataJobSinkApi[]
}

interface Logo {
    key: string
    type: ExternalDataDestinationApi['type']
    title: string
}

const SINK_STATUS_SUFFIX: Record<ExternalDataJobSinkApi['status'], string> = {
    running: 'Still loading this run.',
    completed: 'Loaded this run.',
    failed: 'Could not load this run.',
    cancelled: 'Stopped before it finished, because the run ended early.',
}

const SINK_ERROR_MAX_LENGTH = 300

function sinkErrorText(error: string | null | undefined): string {
    if (!error) {
        return ''
    }
    return ` ${error.length > SINK_ERROR_MAX_LENGTH ? `${error.slice(0, SINK_ERROR_MAX_LENGTH)}…` : error}`
}

function tooltipFor(destination: ExternalDataDestinationApi): string {
    const target = destinationTarget(destination)
    return target ? `${destination.name} — ${target}` : destination.name
}

/** Where one run delivered, as a logo each. */
export function JobDestinations({
    destinationIds,
    destinationsById = {},
    loading,
    failedDestinationId,
    sinks = [],
}: JobDestinationsProps): JSX.Element {
    // With one destination the run's own status already says what happened to it. Every sink is
    // `primary` for now, so a destination has one sink.
    const sinkByDestination = sinks.length > 1 ? new Map(sinks.map((sink) => [sink.destination_id, sink])) : null
    const known = destinationIds.map((id) => destinationsById[id]).filter(Boolean)

    if (destinationIds.length > 0 && known.length === 0) {
        // A table renders rows before the lookup logic has mounted, so an id that is not in the
        // map yet is not the same as one that will never be there.
        return loading || Object.keys(destinationsById).length === 0 ? (
            <span className="text-muted">—</span>
        ) : (
            // Deleting a destination leaves the runs that used it pointing at nothing.
            <Tooltip title="This run delivered to a destination that no longer exists">
                <span className="text-muted">{destinationIds.length} removed</span>
            </Tooltip>
        )
    }

    // A run records no ids when it wrote to the PostHog warehouse alone: that is what every run
    // did before destinations existed, and what the backend still snapshots for a table nobody
    // has pointed elsewhere. Read from the type rather than a looked-up row, because a project
    // that has never configured a destination has no warehouse row to look up.
    const logos: Logo[] =
        destinationIds.length === 0
            ? [{ key: 'posthog-warehouse', type: 'PostHogWarehouse', title: 'PostHog warehouse' }]
            : known.map((destination) => ({
                  key: destination.id,
                  type: destination.type,
                  title: tooltipFor(destination),
              }))

    return (
        <div className="flex items-center gap-1">
            {logos.map(({ key, type, title }) => {
                const sink = sinkByDestination?.get(key)
                const failed = sink ? sink.status === 'failed' : key === failedDestinationId
                const tooltip = sink
                    ? `${title}. ${SINK_STATUS_SUFFIX[sink.status]}${sinkErrorText(sink.latest_error)}`
                    : failed
                      ? `${title}. Could not deliver this run.`
                      : title
                return (
                    <Tooltip key={key} title={tooltip}>
                        <span
                            className={cn('flex items-center justify-center size-5', {
                                'rounded ring-2 ring-danger': failed,
                                'opacity-50': sink?.status === 'running' || sink?.status === 'cancelled',
                            })}
                        >
                            <img
                                src={DESTINATION_ICON_MAP[type]}
                                alt={destinationTypeLabel(type)}
                                className="max-w-full max-h-full"
                            />
                        </span>
                    </Tooltip>
                )
            })}
        </div>
    )
}
