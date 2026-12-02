import { useActions, useValues } from 'kea'

import { SidebarSearchList } from '~/layout/today/sidebar/SidebarSearchList'
import { SidebarSection } from '~/layout/today/sidebar/SidebarSection'
import { SidebarShowMoreRow } from '~/layout/today/sidebar/SidebarShowMoreRow'
import { TodayPaneProduct } from '~/layout/today/todayPaneProducts'
import { TodayPinnedRecentSections } from '~/layout/today/TodayPinnedRecentSections'
import { TodayProductStarButton } from '~/layout/today/TodayProductStarButton'
import { TodayRecentRow } from '~/layout/today/TodayRecentRow'

import { TodayPaneProductRow } from '../TodayPaneProductRow'
import { todayHomeLogic } from './todayHomeLogic'
import { HomeObjectRow } from './todayHomeObjects'

export function TodayHomeSidebar(): JSX.Element {
    const {
        matching,
        matchingStarred,
        activeRow,
        activeStarredHref,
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
                {matchingStarred.length > 0 && (
                    <SidebarSection
                        label="Starred"
                        open={isSectionOpen('starred')}
                        count={matchingStarred.length}
                        onToggle={() => toggleSection('starred')}
                        divider
                        dataAttr="home-section-starred"
                    >
                        {matchingStarred.map((product) => (
                            <TodayPaneProductRow
                                key={product.href}
                                product={product}
                                active={activeStarredHref === product.href}
                                // pinned: autocapture data-attr prefix, such as `home-sidebar-starred-session-replay`.
                                dataAttr="home-sidebar-starred"
                                action={<TodayProductStarButton product={product.item} starred />}
                            />
                        ))}
                    </SidebarSection>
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
