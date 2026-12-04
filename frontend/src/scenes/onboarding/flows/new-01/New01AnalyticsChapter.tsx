import { useActions, useValues } from 'kea'
import { useState } from 'react'

import { Button, Dialog, DialogContent, DialogHeader, DialogTitle, DialogBody } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { preflightLogic } from 'lib/logic/preflightLogic'
import { useWizardCommand } from 'lib/onboarding/useWizardCommand'
import { eventUsageLogic } from 'lib/utils/eventUsageLogic'
import { writeToClipboard } from 'lib/utils/writeToClipboard'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { isWizardOnboardingCloudRunEnabled } from 'products/wizard/frontend/views/onboarding/wizardOnboardingCloudRunLogic'

import { New01AnalyticsSettings } from './New01AnalyticsSettings'
import { New01CloudSetup } from './New01CloudSetup'
import { New01ManualSetup } from './New01ManualSetup'
import { new01SetupLogic } from './new01SetupLogic'
import { New01WizardActivity } from './New01WizardActivity'

export function New01AnalyticsChapter({
    teamId,
    userId,
    returnUrl,
}: {
    teamId: number
    userId: number
    returnUrl: string
}): JSX.Element {
    const { currentTeam } = useValues(teamLogic)
    const { featureFlags } = useValues(featureFlagLogic)
    const { preflight } = useValues(preflightLogic)
    const { setupStarted } = useActions(new01SetupLogic({ teamId }))
    const { wizardCommand, isCloudOrDev } = useWizardCommand(undefined, { pinProjectId: true })
    const { reportInviteMembersButtonClicked } = useActions(eventUsageLogic)
    const [copyStatus, setCopyStatus] = useState<string>()
    const [manualOpen, setManualOpen] = useState(false)
    const [showInstaller, setShowInstaller] = useState(false)
    const cloudEnabled = isWizardOnboardingCloudRunEnabled(featureFlags, preflight)
    const localBlock = (
        <div className="space-y-3">
            <p>
                Run this command from your app’s directory. The setup agent installs the SDK and prepares changes for
                you to review.
            </p>
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-md bg-muted px-3 py-2">
                <code className="min-w-0 break-all">{wizardCommand}</code>
                <Button
                    size="sm"
                    variant="outline"
                    onClick={async () => {
                        const result = await writeToClipboard(wizardCommand)
                        if (result === 'copied') {
                            setupStarted('local')
                        }
                        setCopyStatus(result === 'copied' ? 'Copied' : 'Could not copy the command')
                    }}
                >
                    {copyStatus === 'Copied' ? 'Copied' : 'Copy command'}
                </Button>
            </div>
            <span role="status" className={copyStatus === 'Copied' ? 'sr-only' : 'text-destructive'}>
                {copyStatus}
            </span>
        </div>
    )

    return (
        <div className="space-y-6">
            {currentTeam?.ingested_event && (
                <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border pb-4">
                    <p role="status" className="m-0">
                        Events have arrived in this project.
                    </p>
                    <Button
                        variant="link"
                        render={<LinkPrimitive to={urls.currentProject(urls.activity())} target="_blank" />}
                    >
                        View events
                    </Button>
                </div>
            )}
            {!currentTeam?.ingested_event || showInstaller ? (
                <>
                    <div className="space-y-4 rounded-lg border border-border bg-card p-5 shadow-sm sm:p-6">
                        <div>
                            <h2 className="text-lg mb-2">Install with Wizard</h2>
                            <p className="text-secondary mb-0">
                                Send events to Product Analytics to see where people drop off in a funnel and which
                                features bring them back. Wizard detects your framework and sets up capture.
                            </p>
                        </div>
                        {cloudEnabled ? (
                            <New01CloudSetup
                                projectId={String(teamId)}
                                userId={userId}
                                returnUrl={returnUrl}
                                reuseActiveRun
                                onRunCreated={() => setupStarted('cloud')}
                            >
                                {localBlock}
                            </New01CloudSetup>
                        ) : isCloudOrDev ? (
                            localBlock
                        ) : (
                            <p>Choose your framework below to install PostHog in your app.</p>
                        )}
                    </div>
                </>
            ) : (
                <>
                    <Button
                        variant="outline"
                        onClick={() => setShowInstaller(true)}
                        data-attr="new-01-add-installation"
                    >
                        View installation
                    </Button>
                </>
            )}
            <New01WizardActivity projectId={String(teamId)} userId={userId} />
            <div className="flex flex-wrap items-center gap-2">
                <Button variant="outline" onClick={() => setManualOpen(true)} data-attr="new-01-manual-setup">
                    Set up manually
                </Button>
                <Button
                    render={
                        <LinkPrimitive
                            to={urls.currentProject(urls.settings('organization-members'))}
                            target="_blank"
                        />
                    }
                    onClick={reportInviteMembersButtonClicked}
                    data-attr="top-menu-invite-team-members"
                >
                    Invite a developer
                </Button>
            </div>
            <section className="space-y-4 border-t border-border pt-6">
                <h2 className="m-0 text-lg">Capture and privacy settings</h2>
                <New01AnalyticsSettings teamId={teamId} />
            </section>
            <Dialog open={manualOpen} onOpenChange={setManualOpen}>
                <DialogContent className="max-w-3xl">
                    <DialogHeader>
                        <DialogTitle>Manual installation</DialogTitle>
                    </DialogHeader>
                    <DialogBody>
                        <New01ManualSetup teamId={teamId} />
                    </DialogBody>
                </DialogContent>
            </Dialog>
        </div>
    )
}
