import { IconClock } from '@posthog/icons'

import { TZLabel } from 'lib/components/TZLabel'
import { fullNameOrEmail } from 'lib/utils/strings'

import { SceneMenuBarItem } from '~/layout/scenes/components/SceneMenuBar'
import { UserBasicType } from '~/types'

/**
 * The Metadata menu's read-only row for who created or last changed the object, and when. It is a disabled
 * item so it reads as a fact rather than an action. Menu items stay focusable when disabled, so keyboard and screen
 * reader users still reach it.
 */
export function SceneMenuBarActivityItem({
    prefix,
    at,
    by,
}: {
    prefix: string
    at?: string | null
    by?: UserBasicType | null
}): JSX.Element | null {
    if (!at && !by) {
        return null
    }
    return (
        <SceneMenuBarItem
            disabled
            description={
                <>
                    {/* Its popover trigger is a button, and a button inside a menu item breaks screen reader focus. */}
                    {at && <TZLabel time={at} showPopover={false} />}
                    {by && <span>{at ? ` by ${fullNameOrEmail(by)}` : `By ${fullNameOrEmail(by)}`}</span>}
                </>
            }
        >
            <IconClock />
            {prefix}
        </SceneMenuBarItem>
    )
}
