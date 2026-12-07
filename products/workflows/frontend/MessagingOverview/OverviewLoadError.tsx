import { useActions } from 'kea'

import { LemonBanner } from '@posthog/lemon-ui'

import { messagingOverviewLogic } from './messagingOverviewLogic'

export function OverviewLoadError(): JSX.Element {
    const { refreshOverview } = useActions(messagingOverviewLogic)
    return (
        <div data-attr="messaging-hub-load-error">
            <LemonBanner
                type="error"
                action={{
                    children: 'Try again',
                    onClick: refreshOverview,
                    'data-attr': 'messaging-hub-load-retry',
                }}
            >
                Couldn't load your messages.
            </LemonBanner>
        </div>
    )
}
