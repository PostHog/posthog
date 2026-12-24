import { IconArrowRight, IconPerson } from '@posthog/icons'
import { LemonButton, LemonSkeleton, LemonTag } from '@posthog/lemon-ui'

import { TZLabel } from 'lib/components/TZLabel'
import { humanFriendlyNumber } from 'lib/utils/numbers'

import type {
    PersonListItemApi,
    SessionListItemApi,
    SessionPreviewApi,
    TraceListItemApi,
    TracePreviewApi,
} from '../../../generated/api.schemas'
import { RecentTracesList } from '../../diagnostics/components/RecentTracesList'
import { ListEmptyState } from '../../lists/components/ListEmptyState'
import { ListErrorState } from '../../lists/components/ListErrorState'
import type { CellLoads, TraceCellLoad } from '../../shared/cellLoads'
import { EntityDrawer, EntityDrawerProps, EntityDrawerTile } from '../../shared/components/EntityDrawer'
import { FirstSeenCell } from '../../shared/components/FirstSeenCell'
import type { DetailLoad } from '../../shared/drawerReads'
import type { FirstSeen } from '../../shared/firstSeen'
import { formatCostUsd } from '../../shared/formatCost'
import { RecentSessionsList } from './RecentSessionsList'

// pinned: data-attrs feed autocapture; dashboards and tests find the drawer and its controls by this value and its suffixes
const DATA_ATTR = 'ai-observability-person-drawer'
const TILE_LABELS = ['Sessions', 'Traces', 'Cost', 'Last seen', 'First seen']

export interface PersonDrawerBodyProps extends Pick<
    EntityDrawerProps,
    'rect' | 'width' | 'resizer' | 'containerRef' | 'onClose'
> {
    /** The person's row, from the list or a read of the person. Null until one of them is known. */
    person: PersonListItemApi | null
    personLoad: DetailLoad<PersonListItemApi>
    /** Whether the person is new to the range, which their first seen read says. False until that read lands. */
    isNew: boolean
    /** Undefined until the person's first seen is asked for. */
    firstSeen: TraceCellLoad<FirstSeen> | undefined
    recentTraces: TraceCellLoad<TraceListItemApi[]>
    previews: CellLoads<TracePreviewApi>
    recentSessions: TraceCellLoad<SessionListItemApi[]>
    sessionTitles: CellLoads<SessionPreviewApi>
    sessionHref: (session: SessionListItemApi) => string
    timezone: string
    viewAllHref: string
    /** Null until the person is known. */
    personHref: string | null
    onRetry: () => void
    onOpenTrace: (trace: TraceListItemApi) => void
}

function tilesOf(
    person: PersonListItemApi | null,
    personLoad: DetailLoad<PersonListItemApi>,
    firstSeen: TraceCellLoad<FirstSeen> | undefined,
    timezone: string
): EntityDrawerTile[] {
    if (!person) {
        return personLoad.status === 'loading'
            ? TILE_LABELS.map((label) => ({ label, value: null, loading: true }))
            : []
    }
    return [
        { label: 'Sessions', value: humanFriendlyNumber(person.sessionCount) },
        { label: 'Traces', value: humanFriendlyNumber(person.traceCount) },
        { label: 'Cost', value: person.cost !== null ? formatCostUsd(person.cost) : '-' },
        { label: 'Last seen', value: <TZLabel time={person.lastSeen} /> },
        {
            label: 'First seen',
            value: <FirstSeenCell load={firstSeen} timezone={timezone} />,
            loading: firstSeen === undefined || firstSeen.status === 'loading',
        },
    ]
}

// With no row, the place under the tiles says why the numbers are missing.
function personState(personLoad: DetailLoad<PersonListItemApi>, onRetry: () => void): JSX.Element | undefined {
    if (personLoad.status === 'not_found') {
        return (
            <ListEmptyState
                title="Person not found in this range"
                description="Pick a wider date range to see their activity."
            />
        )
    }
    if (personLoad.status === 'error') {
        return (
            <ListErrorState
                title="Couldn't load this person"
                description="Try again. If it keeps happening, contact support."
                retry={{ onClick: onRetry, 'data-attr': `${DATA_ATTR}-retry-person` }}
            />
        )
    }
    return undefined
}

export function PersonDrawerBody({
    person,
    personLoad,
    isNew,
    firstSeen,
    recentTraces,
    previews,
    recentSessions,
    sessionTitles,
    sessionHref,
    timezone,
    viewAllHref,
    personHref,
    onRetry,
    onOpenTrace,
    ...panelProps
}: PersonDrawerBodyProps): JSX.Element {
    const notFound = personLoad.status === 'not_found'
    const noSessions = recentSessions.status === 'ready' && recentSessions.value.length === 0
    return (
        <EntityDrawer
            {...panelProps}
            aria-label="Person detail"
            data-attr={DATA_ATTR}
            // The label is the person's name or email, so autocapture and session replay must not record it.
            title={
                person ? (
                    <span className="ph-no-capture">{person.person.label}</span>
                ) : personLoad.status === 'loading' ? (
                    <LemonSkeleton className="h-4 w-60" />
                ) : (
                    'Person'
                )
            }
            tag={
                isNew ? (
                    <LemonTag type="highlight" size="small">
                        New
                    </LemonTag>
                ) : undefined
            }
            tiles={tilesOf(person, personLoad, firstSeen, timezone)}
            chart={personState(personLoad, onRetry)}
            sections={
                notFound
                    ? []
                    : [
                          {
                              title: 'Recent sessions',
                              content: noSessions ? null : (
                                  <RecentSessionsList
                                      sessions={recentSessions}
                                      titles={sessionTitles}
                                      sessionHref={sessionHref}
                                      onRetry={onRetry}
                                      data-attr={DATA_ATTR}
                                  />
                              ),
                          },
                          {
                              title: 'Recent traces',
                              content: (
                                  <RecentTracesList
                                      traces={recentTraces}
                                      previews={previews}
                                      emptyMessage="No traces in this date range."
                                      inputFailedMessage="Couldn't load the input. Reopen the person to try again."
                                      onRetry={onRetry}
                                      onOpenTrace={onOpenTrace}
                                      data-attr={DATA_ATTR}
                                  />
                              ),
                          },
                      ]
            }
            footer={
                notFound ? undefined : (
                    <>
                        <LemonButton
                            type="secondary"
                            size="small"
                            to={viewAllHref}
                            sideIcon={<IconArrowRight />}
                            // The link carries the person's id as a scope. Replay compresses its snapshots before any
                            // redaction runs, so the link stays out of recordings.
                            className="ph-no-capture"
                            data-attr={`${DATA_ATTR}-view-all`}
                        >
                            View all in Activity
                        </LemonButton>
                        {personHref ? (
                            <LemonButton
                                type="tertiary"
                                size="small"
                                icon={<IconPerson />}
                                to={personHref}
                                // pinned: autocapture dashboards select the profile link by this value
                                data-attr={`${DATA_ATTR}-profile`}
                            >
                                View person
                            </LemonButton>
                        ) : null}
                    </>
                )
            }
        />
    )
}
