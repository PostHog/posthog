import { useActions, useValues } from 'kea'

import { LemonSwitch } from '@posthog/lemon-ui'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { QuillSettingSwitch } from 'scenes/settings/components/QuillSettingSwitch'

import { posthogAiBrowserNotificationsLogic } from '~/layout/navigation-3000/sidepanel/panels/activity/posthogAiBrowserNotificationsLogic'

const LABEL = 'Show PostHog AI notifications in this browser'
// pinned: data-attr value. Renaming it breaks autocapture actions and QA selectors.
const DATA_ATTR = 'posthog-ai-browser-notifications-setting'

export function PosthogAiBrowserNotificationsSetting(): JSX.Element {
    const { browserNotificationsActive, permission } = useValues(posthogAiBrowserNotificationsLogic)
    const { enableBrowserNotifications, disableBrowserNotifications } = useActions(posthogAiBrowserNotificationsLogic)
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')

    const disabledReason =
        permission === 'unsupported'
            ? "This browser doesn't support notifications."
            : permission === 'denied'
              ? 'Notifications are blocked for PostHog. Allow them in your browser site settings, then try again.'
              : null
    const onChange = (checked: boolean): void =>
        checked ? enableBrowserNotifications() : disableBrowserNotifications()

    if (todayRailNav) {
        return (
            <QuillSettingSwitch
                label={LABEL}
                checked={browserNotificationsActive}
                onCheckedChange={onChange}
                disabled={!!disabledReason}
                disabledReason={disabledReason}
                dataAttr={DATA_ATTR}
            />
        )
    }

    return (
        <LemonSwitch
            onChange={onChange}
            checked={browserNotificationsActive}
            disabledReason={disabledReason}
            label={LABEL}
            data-attr={DATA_ATTR}
            bordered
        />
    )
}
