import { IconGear } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'
import { Button } from '@posthog/quill'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

// pinned: autocapture selector, kept from when this button opened the inbox's own settings tab.
const SETTINGS_DATA_ATTR = 'inbox-settings-button'

export function InboxSettingsButton(): JSX.Element {
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    const to = urls.settings('environment-self-driving')

    if (todayRailNav) {
        return (
            <Button
                variant="outline"
                nativeButton={false}
                render={<LinkPrimitive to={to} />}
                data-attr={SETTINGS_DATA_ATTR}
            >
                <IconGear />
                Settings
            </Button>
        )
    }
    return (
        <LemonButton type="secondary" size="small" icon={<IconGear />} to={to} data-attr={SETTINGS_DATA_ATTR}>
            Settings
        </LemonButton>
    )
}
