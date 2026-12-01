import { useActions, useValues } from 'kea'
import { useEffect } from 'react'

import { LemonBanner, LemonButton } from '@posthog/lemon-ui'

import { RestrictionScope, useRestrictedArea } from 'lib/components/RestrictedArea'
import { TeamMembershipLevel } from 'lib/constants'
import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { GithubIntegration } from 'scenes/integrations/components/GithubIntegration'
import { IntegrationAccessRequest } from 'scenes/integrations/components/IntegrationAccessRequest'

import { inboxSetupLogic } from '../../logics/inboxSetupLogic'
import { useScoutCreateDisabledReason } from '../config/scouts/ScoutCreateModalHost'

export function InboxQuickSetupAction(): JSX.Element {
    const { connectGithub, activateQuickSetup, resumeQuickSetup, retry } = useActions(inboxSetupLogic)
    const {
        hasGithubIntegration,
        onboardingEntry,
        quickSetupSkipsGithub,
        quickActivationPending,
        saving,
        error,
        shouldResumeQuickSetup,
        quickSetupGithubReturnUrl,
    } = useValues(inboxSetupLogic)
    const { integrations, integrationsLoading } = useValues(integrationsLogic)
    const scoutDisabledReason = useScoutCreateDisabledReason()
    const restrictionReason = useRestrictedArea({
        scope: RestrictionScope.Project,
        minimumAccessLevel: TeamMembershipLevel.Member,
    })

    useEffect(() => {
        if (!restrictionReason && !scoutDisabledReason) {
            resumeQuickSetup()
        }
    }, [shouldResumeQuickSetup, resumeQuickSetup, restrictionReason, scoutDisabledReason])

    const busy = saving || quickActivationPending

    return (
        <div className="flex w-full flex-col items-start gap-3">
            {hasGithubIntegration || quickSetupSkipsGithub ? (
                <LemonButton
                    type="primary"
                    status="alt"
                    onClick={() => activateQuickSetup()}
                    loading={busy}
                    disabledReason={restrictionReason || scoutDisabledReason}
                    data-attr="inbox-quick-activate"
                >
                    Activate Self-driving
                </LemonButton>
            ) : restrictionReason ? (
                <IntegrationAccessRequest kind="github" name="GitHub" />
            ) : (
                <GithubIntegration
                    next={quickSetupGithubReturnUrl}
                    connectSurface="inbox_welcome"
                    onAuthorize={connectGithub}
                    authorizing={saving || (integrationsLoading && integrations === null)}
                    connectText="Connect GitHub"
                    emphasizeConnect
                    showPersonalConnectionHelp={false}
                    showManageButton={onboardingEntry?.state.github_repository_access === false}
                    integrationSuffix={<></>}
                    connectDescription=""
                />
            )}
            {error && (
                <LemonBanner type="error" className="w-full">
                    <span>{error}</span>
                    <LemonButton
                        size="small"
                        onClick={retry}
                        loading={busy}
                        disabledReason={restrictionReason || scoutDisabledReason}
                    >
                        Retry
                    </LemonButton>
                </LemonBanner>
            )}
        </div>
    )
}
