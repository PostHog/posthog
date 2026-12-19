import clsx from 'clsx'
import { useActions, useValues } from 'kea'
import posthog from 'posthog-js'
import { useState } from 'react'
// oxlint-disable-next-line react-doctor/no-flush-sync
import { flushSync } from 'react-dom'

import { IconChevronDown, IconSidebarClose, IconSidebarOpen } from '@posthog/icons'

import { CLICK_OUTSIDE_BLOCK_CLASS } from 'lib/hooks/useOutsideClickHandler'
import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { LemonMenu, LemonMenuItem, LemonMenuItems } from 'lib/lemon-ui/LemonMenu'
import { eventUsageLogic } from 'lib/utils/eventUsageLogic'

import { taxonomicFilterCategoryLayoutLogic } from './taxonomicFilterCategoryLayoutLogic'
import { taxonomicFilterLogic } from './taxonomicFilterLogic'
import { TaxonomicFilterGroupType } from './types'

export function CategoryDropdown({
    eventName,
    onAfterChange,
    joinedToInput = false,
    compact = false,
}: {
    eventName?: string
    onAfterChange?: () => void
    joinedToInput?: boolean
    compact?: boolean
}): JSX.Element | null {
    const [menuVisible, setMenuVisible] = useState(false)
    const { activeTab, taxonomicGroups, taxonomicGroupTypes, categoryGroupTypes } = useValues(taxonomicFilterLogic)
    const { markUserInteraction, setActiveTab } = useActions(taxonomicFilterLogic)
    const { categoryRailPinned } = useValues(taxonomicFilterCategoryLayoutLogic)
    const { setCategoryRailPinned } = useActions(taxonomicFilterCategoryLayoutLogic)
    const { reportTaxonomicFilterCategorySelected } = useActions(eventUsageLogic)

    const onVisibilityChange = (visible: boolean): void => {
        setMenuVisible(visible)
        if (visible) {
            markUserInteraction()
            posthog.capture('taxonomic filter category dropdown opened', {
                variant: 'pill',
            })
        }
    }

    if (taxonomicGroupTypes.length <= 1) {
        return null
    }

    const openTab: TaxonomicFilterGroupType = activeTab ?? taxonomicGroupTypes[0]
    const activeGroup = taxonomicGroups.find((g) => g.type === openTab)
    const activeLabel = activeGroup?.name ?? openTab

    const categoryItems: LemonMenuItem[] = categoryGroupTypes.map((groupType) => {
        const group = taxonomicGroups.find((g) => g.type === groupType)
        return {
            key: groupType,
            label: group?.name ?? groupType,
            active: groupType === openTab,
            'data-attr': `taxonomic-category-dropdown-item-${groupType}`,
            onClick: () => {
                // The menu's click-outside-block class stops LemonDropdown from closing it on item click
                setMenuVisible(false)
                setActiveTab(groupType)
                reportTaxonomicFilterCategorySelected(groupType, eventName)
                onAfterChange?.()
            },
        }
    })

    const items: LemonMenuItems = [
        { items: categoryItems },
        {
            items: [
                {
                    key: 'toggle-category-rail',
                    label: categoryRailPinned ? 'Undock categories' : 'Dock categories',
                    icon: categoryRailPinned ? <IconSidebarClose /> : <IconSidebarOpen />,
                    'data-attr': 'taxonomic-category-rail-toggle',
                    onClick: () => {
                        flushSync(() => setMenuVisible(false))
                        markUserInteraction()
                        setCategoryRailPinned(!categoryRailPinned)
                        onAfterChange?.()
                    },
                },
            ],
        },
    ]

    const activeItemIndex = categoryGroupTypes.findIndex((g) => g === openTab)

    return (
        <LemonMenu
            items={items}
            visible={menuVisible}
            onVisibilityChange={onVisibilityChange}
            activeItemIndex={activeItemIndex >= 0 ? activeItemIndex : undefined}
            placement="bottom-start"
            className={CLICK_OUTSIDE_BLOCK_CLASS}
        >
            {renderTrigger(activeLabel, joinedToInput, categoryRailPinned, compact)}
        </LemonMenu>
    )
}

function renderTrigger(
    activeLabel: string,
    joinedToInput: boolean,
    categoryRailPinned: boolean,
    compact: boolean
): JSX.Element {
    return (
        <LemonButton
            type={joinedToInput ? 'tertiary' : 'secondary'}
            size="xsmall"
            truncate={joinedToInput}
            icon={compact ? <IconChevronDown /> : undefined}
            sideIcon={compact ? undefined : <IconChevronDown />}
            // This shipped selector is used by external tests and autocapture.
            data-attr="taxonomic-category-dropdown-trigger-pill"
            aria-label={`Current category: ${activeLabel}. Click to change.`}
            className={clsx(
                CLICK_OUTSIDE_BLOCK_CLASS,
                joinedToInput && 'TaxonomicFilter__category-dropdown',
                compact && '!min-w-0',
                categoryRailPinned && 'hidden @max-[32rem]:inline-flex'
            )}
        >
            {!compact && activeLabel}
        </LemonButton>
    )
}
