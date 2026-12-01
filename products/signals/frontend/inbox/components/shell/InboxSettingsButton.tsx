import { IconGear } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'
import { Button } from '@posthog/quill'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

// pinned: autocapture selector for clicks on the inbox Settings button.
const SETTINGS_DATA_ATTR = 'inbox-settings-button'

/** Opens the inbox settings from the scene header, as settings has no inbox tab. Narrow widths show only the gear. */
export function InboxSettingsButton(): JSX.Element {
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    const label = <span className="hidden @2xl/inbox:inline">Settings</span>

    if (todayRailNav) {
        return (
            <Button
                variant="outline"
                nativeButton={false}
                render={<LinkPrimitive to={urls.inbox('settings')} />}
                aria-label="Settings"
                data-attr={SETTINGS_DATA_ATTR}
            >
                <IconGear />
                {label}
            </Button>
        )
    }
    return (
        <LemonButton
            type="secondary"
            size="small"
            icon={<IconGear />}
            to={urls.inbox('settings')}
            aria-label="Settings"
            data-attr={SETTINGS_DATA_ATTR}
        >
            {label}
        </LemonButton>
    )
}
