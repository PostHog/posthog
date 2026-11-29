import { useActions, useValues } from 'kea'

import { Skeleton, Text } from '@posthog/quill'

import { SidebarPinnedList } from '~/layout/today/sidebar/SidebarPinnedList'
import { SidebarSearchList } from '~/layout/today/sidebar/SidebarSearchList'
import { SidebarSection } from '~/layout/today/sidebar/SidebarSection'
import { TODAY_PANES } from '~/layout/today/todayRailItems'
import { TodayRecentRow } from '~/layout/today/TodayRecentRow'

import { HomeObjectRow } from '../home/todayHomeObjects'
import { todayPinnedLogic } from './todayPinnedLogic'

const SKELETON_ROW_WIDTHS = ['w-3/5', 'w-4/5', 'w-2/5'] as const

/** Every pin in one list, grouped by the pane that lists it, in the person's rail order. */
export function TodayPinnedSidebar(): JSX.Element {
    const { groups, listState, searchQuery, isSearching, isGroupOpen, activePath } = useValues(todayPinnedLogic)
    const { setSearchQuery, toggleGroup } = useActions(todayPinnedLogic)

    const renderPin = (row: HomeObjectRow): JSX.Element => (
        <TodayRecentRow
            recent={row}
            icon={row.icon}
            typeCopy={row.typeCopy}
            active={activePath === row.href}
            dataAttr="pinned-sidebar-pinned"
        />
    )

    return (
        <div className="TodayPane group/colorful-product-icons colorful-product-icons-true" data-quill>
            <SidebarSearchList
                query={searchQuery}
                onQueryChange={setSearchQuery}
                searchLabel="Search pinned"
                dataAttr="pinned-sidebar-search"
            >
                {listState === 'loading' ? (
                    <div role="status" aria-label="Loading pinned items" className="flex flex-col gap-px">
                        {SKELETON_ROW_WIDTHS.map((width) => (
                            <div key={width} aria-hidden className="flex h-7 items-center gap-2 px-2">
                                <Skeleton className="size-3.5 shrink-0 rounded-sm" />
                                <Skeleton className={`h-2.5 ${width}`} />
                            </div>
                        ))}
                    </div>
                ) : listState === 'empty' ? (
                    <Text size="xs" variant="muted" className="px-2 py-1">
                        Nothing is pinned yet. Use the pin button on a row or a page to add it here.
                    </Text>
                ) : listState === 'no-matches' ? (
                    <Text size="xs" variant="muted" className="px-2 py-1">
                        Nothing you pinned matches your search.
                    </Text>
                ) : (
                    groups.map((group, index) => (
                        <SidebarSection
                            key={group.key}
                            label={group.key === 'other' ? 'Other' : TODAY_PANES[group.key].label}
                            open={isGroupOpen(group.key)}
                            count={group.rows.length}
                            onToggle={() => toggleGroup(group.key)}
                            divider={index > 0}
                            dataAttr={`pinned-section-${group.key}`}
                        >
                            <SidebarPinnedList
                                // Each group pages on its own, so one long group does not push the others down.
                                pane={`pinned-${group.key}`}
                                pins={group.rows}
                                searching={isSearching}
                                renderPin={renderPin}
                            />
                        </SidebarSection>
                    ))
                )}
            </SidebarSearchList>
        </div>
    )
}
