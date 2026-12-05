import { useActions, useValues } from 'kea'
import { useEffect } from 'react'

import { IconCheckCircle } from '@posthog/icons'
import { LemonButton, Link, Spinner } from '@posthog/lemon-ui'

import { integrationAuthorizeUrl } from 'lib/integrations/integrationsLogic'
import { urls } from 'scenes/urls'

import { inboxActivationSlackPromptLogic } from '../../logics/inboxActivationSlackPromptLogic'

export function InboxActivationSlackPrompt(): JSX.Element | null {
    const { promptState, slackIntegrations } = useValues(inboxActivationSlackPromptLogic)
    const { clickConnectSlack, cancelWaiting, retryLoadIntegrations, reportPromptViewed } = useActions(
        inboxActivationSlackPromptLogic
    )

    useEffect(() => {
        if (promptState === 'prompt') {
            reportPromptViewed()
        }
    }, [promptState, reportPromptViewed])

    if (promptState === 'hidden') {
        return null
    }

    if (promptState === 'connected') {
        return (
            <section
                className="flex flex-wrap items-center gap-2 border-t border-primary pt-3 text-sm"
                role="status"
                data-attr="inbox-activation-slack-connected"
            >
                <IconCheckCircle className="shrink-0 text-base text-success" />
                <span className="min-w-0 flex-1">
                    Slack connected. We&rsquo;ll notify your team when new reports arrive in Self-driving.
                </span>
            </section>
        )
    }

    if (promptState === 'waiting') {
        return (
            <section
                className="flex flex-wrap items-center justify-between gap-2 border-t border-primary pt-3"
                role="status"
                data-attr="inbox-activation-slack-waiting"
            >
                <span className="flex min-w-0 flex-1 basis-56 items-center gap-2 text-sm text-secondary">
                    <Spinner className="shrink-0 text-sm" />
                    <span>Waiting for Slack to connect in the new tab…</span>
                </span>
                <LemonButton
                    type="tertiary"
                    size="small"
                    onClick={cancelWaiting}
                    data-attr="inbox-activation-slack-cancel"
                >
                    Cancel
                </LemonButton>
            </section>
        )
    }

    if (promptState === 'error') {
        return (
            <section
                className="flex flex-wrap items-center justify-between gap-2 border-t border-primary pt-3"
                role="alert"
                data-attr="inbox-activation-slack-error"
            >
                <p className="m-0 min-w-0 flex-1 basis-56 text-sm text-secondary">
                    Couldn&rsquo;t load your Slack workspaces.
                </p>
                <LemonButton
                    type="secondary"
                    size="small"
                    onClick={retryLoadIntegrations}
                    data-attr="inbox-activation-slack-retry"
                >
                    Try again
                </LemonButton>
            </section>
        )
    }

    return (
        <section
            className="flex flex-wrap items-center justify-between gap-2 border-t border-primary pt-3"
            data-attr="inbox-activation-slack-prompt"
        >
            <p className="m-0 min-w-0 flex-1 basis-56 text-sm text-secondary">
                Connect Slack to message teammates directly when P0 to P2 reports are assigned to them.
            </p>
            <div className="flex shrink-0 items-center">
                {slackIntegrations === undefined ? (
                    <Spinner className="text-base" />
                ) : (
                    <Link
                        to={integrationAuthorizeUrl({
                            kind: 'slack',
                            next: urls.settings('project-integrations'),
                        })}
                        target="_blank"
                        disableClientSideRouting
                        onClickCapture={clickConnectSlack}
                        data-attr="inbox-activation-slack-connect"
                    >
                        <img
                            alt="Add to Slack"
                            height="36"
                            width="125"
                            src="https://platform.slack-edge.com/img/add_to_slack.png"
                            srcSet="https://platform.slack-edge.com/img/add_to_slack.png 1x, https://platform.slack-edge.com/img/add_to_slack@2x.png 2x"
                        />
                    </Link>
                )}
            </div>
        </section>
    )
}
