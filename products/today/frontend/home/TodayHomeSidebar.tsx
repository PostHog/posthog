import { useActions, useValues } from 'kea'

import { SidebarSearchList } from '~/layout/today/sidebar/SidebarSearchList'
import { SidebarShowMoreRow } from '~/layout/today/sidebar/SidebarShowMoreRow'
import { TodayPaneProduct } from '~/layout/today/todayPaneProducts'
import { TodayPinnedRecentSections } from '~/layout/today/TodayPinnedRecentSections'
import { TodayRecentRow } from '~/layout/today/TodayRecentRow'

import { TodayPaneProductRow } from '../TodayPaneProductRow'
import { todayHomeLogic } from './todayHomeLogic'
import { HomeObjectRow } from './todayHomeObjects'

export function TodayHomeSidebar(): JSX.Element {
    const {
        matching,
        activeRow,
        activePath,
        noMatches,
        searchQuery,
        isSearching,
        matchingPinnedRows,
        shownRecentRows,
        hasMoreRecents,
        recentsPageLoading,
        isSectionOpen,
    } = useValues(todayHomeLogic)
    const { setSearchQuery, toggleSection, showMoreRecents } = useActions(todayHomeLogic)

    const renderProduct = (product: TodayPaneProduct, dataAttr: string): JSX.Element => (
        <TodayPaneProductRow
            key={product.key}
            product={product}
            active={activeRow === `product:${product.key}`}
            dataAttr={dataAttr}
        />
    )
    const renderObject = (row: HomeObjectRow, dataAttr: string): JSX.Element => (
        <TodayRecentRow
            recent={row}
            icon={row.icon}
            typeCopy={row.typeCopy}
            active={activePath === row.href}
            dataAttr={dataAttr}
        />
    )

    return (
        <div className="TodayPane group/colorful-product-icons colorful-product-icons-true" data-quill>
            <SidebarSearchList
                query={searchQuery}
                onQueryChange={setSearchQuery}
                searchLabel="Search Home"
                dataAttr="home-sidebar-search"
            >
                {matching.length > 0 && (
                    <div className="flex flex-col gap-px pb-2">
                        {matching.map((product) => renderProduct(product, 'home-sidebar-top'))}
                    </div>
                )}
                {noMatches && (
                    <div className="px-2 py-1 text-sm text-muted-foreground">Nothing in Home matches your search.</div>
                )}
                <TodayPinnedRecentSections
                    pins={matchingPinnedRows}
                    recents={shownRecentRows}
                    renderPin={(row) => renderObject(row, 'home-sidebar-pinned')}
                    renderRecent={(row) => renderObject(row, 'home-sidebar-recent')}
                    isSectionOpen={isSectionOpen}
                    onToggleSection={toggleSection}
                    searching={isSearching}
                    dataAttrPrefix="home"
                    recentsFooter={
                        hasMoreRecents && (
                            <SidebarShowMoreRow
                                onClick={showMoreRecents}
                                loading={recentsPageLoading}
                                dataAttr="home-sidebar-recent-more"
                            />
                        )
                    }
                />
            </SidebarSearchList>
        </div>
    )
}
