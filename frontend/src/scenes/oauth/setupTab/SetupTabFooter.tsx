import { useActions } from 'kea'

import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { Link } from 'lib/lemon-ui/Link'

import { oauthSetupTabLogic } from './oauthSetupTabLogic'

export interface SetupTabFooterProps {
    appName: string
    reopenAppUrl?: string
    showBack: boolean
    showDone: boolean
}

export function SetupTabFooter({ appName, reopenAppUrl, showBack, showDone }: SetupTabFooterProps): JSX.Element {
    const { closePullRequestFlow, finish } = useActions(oauthSetupTabLogic)

    return (
        <div className="shrink-0 flex flex-wrap items-center justify-center gap-2 px-4 pb-4 sm:px-6">
            {reopenAppUrl && (
                <span className="text-xs text-secondary">
                    <span>{`${appName} didn't open?`}</span>{' '}
                    <Link to={reopenAppUrl} data-attr="oauth-setup-tab-reopen-app">
                        Open it again
                    </Link>
                    <span>.</span>
                </span>
            )}
            {showBack && (
                <LemonButton
                    type="tertiary"
                    status="alt"
                    size="small"
                    onClick={() => closePullRequestFlow()}
                    data-attr="oauth-setup-tab-back"
                >
                    Back
                </LemonButton>
            )}
            {showDone && (
                <LemonButton
                    type="tertiary"
                    status="alt"
                    size="small"
                    onClick={finish}
                    data-attr="oauth-setup-tab-done"
                >
                    Done
                </LemonButton>
            )}
        </div>
    )
}
