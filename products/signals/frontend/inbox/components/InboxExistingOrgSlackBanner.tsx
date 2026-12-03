import { useActions, useValues } from 'kea'
import { useEffect } from 'react'

import { IconCheckCircle } from '@posthog/icons'
import { LemonBanner, Link, Spinner } from '@posthog/lemon-ui'

import { integrationAuthorizeUrl } from 'lib/integrations/integrationsLogic'
import { urls } from 'scenes/urls'

import { inboxExistingOrgSlackBannerLogic } from '../logics/inboxExistingOrgSlackBannerLogic'

export function InboxExistingOrgSlackBanner(): JSX.Element | null {
    const { bannerState, slackIntegrations } = useValues(inboxExistingOrgSlackBannerLogic)
    const { clickConnectSlack, cancelWaiting, dismiss, retryLoadIntegrations, reportBannerViewed } = useActions(
        inboxExistingOrgSlackBannerLogic
    )

    useEffect(() => {
        if (bannerState === 'prompt') {
            reportBannerViewed()
        }
    }, [bannerState, reportBannerViewed])

    if (bannerState === 'hidden') {
        return null
    }

    if (bannerState === 'connected') {
        return (
            <LemonBanner
                type="success"
                icon={<IconCheckCircle className="text-success" />}
                onClose={dismiss}
                data-attr="inbox-existing-org-slack-connected"
            >
                Slack connected. We&rsquo;ll notify your team when new reports arrive in Self-driving.
            </LemonBanner>
        )
    }

    if (bannerState === 'waiting') {
        return (
            <LemonBanner
                type="info"
                className="!bg-fill-info-secondary"
                icon={<Spinner className="text-sm" />}
                onClose={dismiss}
                action={{
                    children: 'Cancel',
                    type: 'tertiary',
                    size: 'small',
                    onClick: cancelWaiting,
                    'data-attr': 'inbox-existing-org-slack-cancel',
                }}
                data-attr="inbox-existing-org-slack-waiting"
            >
                Waiting for Slack to connect in the new tab…
            </LemonBanner>
        )
    }

    if (bannerState === 'error') {
        return (
            <LemonBanner
                type="warning"
                onClose={dismiss}
                action={{
                    children: 'Try again',
                    type: 'secondary',
                    size: 'small',
                    onClick: retryLoadIntegrations,
                    'data-attr': 'inbox-existing-org-slack-retry',
                }}
                data-attr="inbox-existing-org-slack-error"
            >
                Couldn&rsquo;t load your Slack workspaces.
            </LemonBanner>
        )
    }

    return (
        <LemonBanner
            type="info"
            className="!bg-fill-info-secondary"
            onClose={dismiss}
            data-attr="inbox-existing-org-slack-banner"
        >
            <div className="flex flex-wrap items-center justify-between gap-2">
                <span>Connect Slack to notify your team when new reports arrive in Self-driving.</span>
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
                            data-attr="inbox-existing-org-slack-connect"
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
            </div>
        </LemonBanner>
    )
}
