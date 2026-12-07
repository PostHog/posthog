import { useActions, useValues } from 'kea'
import { useEffect, useMemo, useRef } from 'react'

import { IconChevronRight, IconClock } from '@posthog/icons'
import { LemonBanner, LemonButton, LemonTable, LemonTableColumns, LemonTabs, Link, Tooltip } from '@posthog/lemon-ui'

import { NotFound } from 'lib/components/NotFound'
import { TZLabel } from 'lib/components/TZLabel'
import { FEATURE_FLAGS } from 'lib/constants'
import { PaginationControl, usePagination } from 'lib/lemon-ui/PaginationControl'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { SceneExport } from 'scenes/sceneTypes'
import { urls } from 'scenes/urls'

import { iconForType } from '~/layout/panel-layout/ProjectTree/defaultTree'
import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'

import { PlatformAlertDestinationIcons } from './PlatformAlertDestinationIcons'
import { PlatformAlertDrawer } from './PlatformAlertDrawer'
import {
    PlatformAlertListRow,
    SOURCE_KINDS,
    canExpand,
    describeGroup,
    describeInterval,
    describeSchedule,
    listRowMute,
    listRowFiringSince,
} from './platformAlertFormat'
import { PlatformAlertGroupRowMenu } from './PlatformAlertGroupRowMenu'
import { PlatformAlertMuteMarker } from './PlatformAlertMuteMarker'
import { PlatformAlertRowMenu } from './PlatformAlertRowMenu'
import { PlatformAlertsFacetRail } from './PlatformAlertsFacetRail'
import { PlatformAlertsFacetRailToggle } from './PlatformAlertsFacetRailToggle'
import { PLATFORM_ALERTS_PAGE_SIZE, PlatformAlertsTab, platformAlertsLogic } from './platformAlertsLogic'
import { PlatformAlertStateLabel } from './PlatformAlertStateLabel'
import { PlatformAlertStateSummary } from './PlatformAlertStateSummary'
import { PlatformAlertRouting } from './routing/PlatformAlertRouting'

const SCROLL_BREATHING_ROOM_PX = 320

export const scene: SceneExport = {
    component: PlatformAlertsScene,
    logic: platformAlertsLogic,
}

function listColumns(
    expandedIds: readonly string[],
    toggleExpanded: (id: string) => void,
    openAlert: (id: string) => void
): LemonTableColumns<PlatformAlertListRow> {
    return [
        {
            title: 'Type',
            width: 0,
            render: (_, row) => {
                if (row.kind === 'group') {
                    return null
                }
                const { label, iconType } = SOURCE_KINDS[row.configuration.source_kind]
                return (
                    <Tooltip title={label} placement="top-start">
                        <span
                            className="group/colorful-product-icons colorful-product-icons-true flex text-xl"
                            role="img"
                            aria-label={label}
                            data-attr="platform-alerts-row-type"
                        >
                            {iconForType(iconType)}
                        </span>
                    </Tooltip>
                )
            },
        },
        {
            title: 'Name',
            render: (_, row) => {
                const { configuration } = row
                if (row.kind === 'group') {
                    return (
                        <span className="block w-0 min-w-full break-words pl-7 font-mono text-xs" translate="no">
                            {describeGroup(row.group, configuration.grouping.keys ?? [])}
                        </span>
                    )
                }
                const expanded = expandedIds.includes(configuration.id)
                return (
                    <div className="flex items-center gap-1">
                        {canExpand(configuration) ? (
                            <LemonButton
                                size="xsmall"
                                icon={<IconChevronRight className={expanded ? 'rotate-90' : undefined} />}
                                tooltip={expanded ? 'Hide groups' : 'Show groups'}
                                aria-expanded={expanded}
                                onClick={() => toggleExpanded(configuration.id)}
                                data-attr="platform-alerts-row-toggle-groups"
                            />
                        ) : (
                            <span className="w-6 shrink-0" />
                        )}
                        <Link
                            to={urls.platformAlert(configuration.id)}
                            onClick={(event) => {
                                // Cmd and Ctrl never get here, so with shift and alt they all open the full page.
                                if (!event.shiftKey && !event.altKey) {
                                    event.preventDefault()
                                    openAlert(configuration.id)
                                }
                            }}
                            data-attr="platform-alerts-row-link"
                        >
                            {configuration.name}
                        </Link>
                    </div>
                )
            },
        },
        {
            title: 'State',
            render: (_, row) => {
                const since = listRowFiringSince(row)
                return (
                    <div className="flex flex-wrap items-center gap-x-2">
                        {row.kind === 'group' ? (
                            <PlatformAlertStateLabel status={row.group.state} />
                        ) : (
                            <PlatformAlertStateSummary configuration={row.configuration} />
                        )}
                        {since && (
                            <span className="inline-flex items-center gap-1 whitespace-nowrap text-muted">
                                <span>since</span>
                                <TZLabel time={since} />
                            </span>
                        )}
                    </div>
                )
            },
        },
        {
            title: 'Destinations',
            render: (_, row) => {
                const mute = listRowMute(row, new Date())
                return (
                    <div className="flex flex-wrap items-center gap-1.5">
                        {row.kind !== 'group' && (
                            <PlatformAlertDestinationIcons
                                types={row.configuration.destination_types}
                                enabled={row.configuration.enabled}
                            />
                        )}
                        {mute && <PlatformAlertMuteMarker mute={mute} />}
                    </div>
                )
            },
        },
        {
            title: 'Interval',
            render: (_, row) =>
                row.kind === 'group' ? null : (
                    <span className="inline-flex items-center gap-1">
                        <IconClock className="shrink-0" />
                        <Tooltip title={describeSchedule(row.configuration)}>
                            <span className="border-dotted border-b">{describeInterval(row.configuration)}</span>
                        </Tooltip>
                    </span>
                ),
        },
        {
            width: 0,
            render: (_, row) =>
                row.kind === 'group' ? (
                    <PlatformAlertGroupRowMenu configuration={row.configuration} group={row.group} />
                ) : (
                    <PlatformAlertRowMenu configuration={row.configuration} />
                ),
        },
    ]
}

export function PlatformAlertsScene(): JSX.Element {
    const { featureFlags } = useValues(featureFlagLogic)
    const {
        configurationsPage,
        configurationsPageLoading,
        configurationsError,
        page,
        activeTab,
        listRows,
        expandedIds,
        filters,
    } = useValues(platformAlertsLogic)
    const { loadConfigurations, setPage, setActiveTab, toggleExpanded, setOpenedAlertId } =
        useActions(platformAlertsLogic)
    const columns = useMemo(
        () => listColumns(expandedIds, toggleExpanded, setOpenedAlertId),
        [expandedIds, toggleExpanded, setOpenedAlertId]
    )
    // The table's own pagination counts its rows, and an open alert adds a row for each group.
    const alertPagination = usePagination(configurationsPage?.results ?? [], {
        controlled: true,
        pageSize: PLATFORM_ALERTS_PAGE_SIZE,
        currentPage: page,
        entryCount: configurationsPage?.count ?? 0,
        onForward: configurationsPage?.next ? () => setPage(page + 1) : undefined,
        onBackward: page > 1 ? () => setPage(page - 1) : undefined,
    })
    const listRef = useRef<HTMLDivElement>(null)
    const shownPageRef = useRef(page)
    useEffect(() => {
        if (shownPageRef.current === page) {
            return
        }
        shownPageRef.current = page
        if (!listRef.current) {
            return
        }
        const offsetTop = listRef.current.getBoundingClientRect().top - SCROLL_BREATHING_ROOM_PX
        if (offsetTop < 0) {
            const scrollContainer = document.querySelector('main') ?? window
            scrollContainer.scrollBy(0, offsetTop)
        }
    }, [page])

    if (!featureFlags[FEATURE_FLAGS.PLATFORM_ALERTS]) {
        return <NotFound object="page" />
    }

    const filtered = Object.values(filters).some((values) => values.length > 0)
    const list = configurationsError ? (
        <LemonBanner
            type="error"
            action={{
                children: 'Retry',
                onClick: () => loadConfigurations(),
                'data-attr': 'platform-alerts-retry',
            }}
        >
            Couldn't load alert configurations. Try again in a moment.
        </LemonBanner>
    ) : (
        <div ref={listRef}>
            <LemonTable
                dataSource={listRows}
                columns={columns}
                loading={configurationsPageLoading || configurationsPage === null}
                rowKey={(row) => (row.kind === 'group' ? row.group.id : row.configuration.id)}
                rowClassName={(row) => (row.kind === 'group' ? 'bg-surface-secondary' : null)}
                onRow={(row) =>
                    row.kind === 'group'
                        ? {}
                        : {
                              onClick: (event) => {
                                  const target = event.target as HTMLElement
                                  // Controls keep their own actions. React also passes up clicks from the
                                  // menus and modals a row opens, which render outside the row.
                                  if (event.currentTarget.contains(target) && !target.closest('a, button')) {
                                      setOpenedAlertId(row.configuration.id)
                                  }
                              },
                          }
                }
                emptyState={
                    filtered
                        ? 'No alerts match these filters.'
                        : 'No alert configurations on the platform for this project yet.'
                }
            />
            <PaginationControl {...alertPagination} nouns={['alert', 'alerts']} bordered />
            <PlatformAlertDrawer />
        </div>
    )
    const configurations = (
        <div className="@container/facet-rail-host">
            <div className="flex flex-row gap-2 @max-[48rem]/facet-rail-host:flex-col">
                <PlatformAlertsFacetRail />
                <div className="flex flex-col gap-2 flex-1 min-w-0">
                    <div className="flex">
                        <PlatformAlertsFacetRailToggle />
                    </div>
                    {list}
                </div>
            </div>
        </div>
    )

    return (
        <SceneContent>
            <SceneTitleSection
                name="Platform alerts"
                description="Alert configurations evaluated by the shared alerts platform."
                resourceType={{ type: 'inbox' }}
            />
            {featureFlags[FEATURE_FLAGS.PLATFORM_ALERTS_ROUTING] ? (
                <LemonTabs<PlatformAlertsTab>
                    activeKey={activeTab}
                    onChange={setActiveTab}
                    sceneInset
                    tabs={[
                        { key: 'alerts', label: 'Alerts', content: configurations },
                        { key: 'routing', label: 'Routing', content: <PlatformAlertRouting /> },
                    ]}
                />
            ) : (
                configurations
            )}
        </SceneContent>
    )
}
