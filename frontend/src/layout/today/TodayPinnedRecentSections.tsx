import { Fragment, ReactNode } from 'react'

import { SidebarPinnedList } from './sidebar/SidebarPinnedList'
import { SidebarSection } from './sidebar/SidebarSection'

export type TodayPinnedRecentSection = 'pinned' | 'recents'

export function TodayPinnedRecentSections<P extends { key: string }, R extends { href: string }>({
    pins,
    recents,
    renderPin,
    renderRecent,
    isSectionOpen,
    onToggleSection,
    searching,
    dataAttrPrefix,
    recentsFooter,
}: {
    pins: P[]
    recents: R[]
    renderPin: (pin: P) => JSX.Element
    renderRecent: (recent: R) => JSX.Element
    isSectionOpen: (section: TodayPinnedRecentSection) => boolean
    onToggleSection: (section: TodayPinnedRecentSection) => void
    searching: boolean
    dataAttrPrefix: string
    recentsFooter?: ReactNode
}): JSX.Element {
    return (
        <>
            {pins.length > 0 && (
                <SidebarSection
                    label="Pinned"
                    open={isSectionOpen('pinned')}
                    count={pins.length}
                    showCount={false}
                    onToggle={() => onToggleSection('pinned')}
                    divider
                    dataAttr={`${dataAttrPrefix}-section-pinned`}
                >
                    <SidebarPinnedList pane={dataAttrPrefix} pins={pins} searching={searching} renderPin={renderPin} />
                </SidebarSection>
            )}
            {recents.length > 0 && (
                <SidebarSection
                    label="Recents"
                    open={isSectionOpen('recents')}
                    count={recents.length}
                    showCount={false}
                    onToggle={() => onToggleSection('recents')}
                    divider
                    dataAttr={`${dataAttrPrefix}-section-recents`}
                >
                    {recents.map((recent) => (
                        <Fragment key={recent.href}>{renderRecent(recent)}</Fragment>
                    ))}
                    {recentsFooter}
                </SidebarSection>
            )}
        </>
    )
}
