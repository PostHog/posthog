import { Fragment, ReactNode } from 'react'

import { Text } from '@posthog/quill'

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
    emptyHints,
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
    /** Keeps a section shown while it is empty, with this hint in place of its rows. */
    emptyHints?: Partial<Record<TodayPinnedRecentSection, string>>
}): JSX.Element {
    const hint = (section: TodayPinnedRecentSection): JSX.Element => (
        <Text size="xs" variant="muted" render={<p />} className="m-0 px-2 py-1">
            {emptyHints?.[section]}
        </Text>
    )
    const showPins = pins.length > 0 || (!!emptyHints?.pinned && !searching)
    const showRecents = recents.length > 0 || (!!emptyHints?.recents && !searching)
    return (
        <>
            {showPins && (
                <SidebarSection
                    label="Pinned"
                    open={isSectionOpen('pinned')}
                    count={pins.length || undefined}
                    onToggle={() => onToggleSection('pinned')}
                    divider
                    dataAttr={`${dataAttrPrefix}-section-pinned`}
                >
                    {pins.length > 0 ? (
                        <SidebarPinnedList
                            pane={dataAttrPrefix}
                            pins={pins}
                            searching={searching}
                            renderPin={renderPin}
                        />
                    ) : (
                        hint('pinned')
                    )}
                </SidebarSection>
            )}
            {showRecents && (
                <SidebarSection
                    label="Recents"
                    open={isSectionOpen('recents')}
                    onToggle={() => onToggleSection('recents')}
                    divider
                    dataAttr={`${dataAttrPrefix}-section-recents`}
                >
                    {recents.length > 0
                        ? recents.map((recent) => <Fragment key={recent.href}>{renderRecent(recent)}</Fragment>)
                        : hint('recents')}
                    {recentsFooter}
                </SidebarSection>
            )}
        </>
    )
}
