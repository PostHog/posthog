import { useActions, useValues } from 'kea'

import { LemonButton } from '@posthog/lemon-ui'

import { ProductIntroduction } from 'lib/components/ProductIntroduction/ProductIntroduction'
import { integrationsLogic } from 'lib/integrations/integrationsLogic'

import { sandboxSenderLogic } from '../../../Channels/sandboxSenderLogic'
import { workflowsEmailSuspensionLogic } from '../../../workflowsEmailSuspensionLogic'
import { transactionalEmailWizardLogic } from '../transactionalEmailWizardLogic'

export function NoVerifiedSender({ onAddSender }: { onAddSender: () => void }): JSX.Element {
    const { testSenderOffered } = useValues(transactionalEmailWizardLogic)
    const { chooseTestSender } = useActions(transactionalEmailWizardLogic)
    const { integrationsLoading } = useValues(integrationsLogic)
    const { loadIntegrations } = useActions(integrationsLogic)
    const { sandboxStatusLoading } = useValues(sandboxSenderLogic)
    const { loadSandboxStatus } = useActions(sandboxSenderLogic)
    const { suspensionStatusLoading } = useValues(workflowsEmailSuspensionLogic)
    const { loadSuspensionStatus } = useActions(workflowsEmailSuspensionLogic)
    const checkAgain = (): void => {
        loadIntegrations()
        loadSandboxStatus()
        loadSuspensionStatus()
    }

    return (
        <ProductIntroduction
            titleOverride={testSenderOffered ? 'No verified sending domain yet' : 'Set up a sending domain first'}
            thingName="email sender"
            description={
                testSenderOffered
                    ? 'Transactional emails send from a verified domain. Set one up here, or start now with the PostHog test sender. It only sends to members of your organization with a verified email address until you verify a domain, then the email moves to it.'
                    : "Transactional emails send from a verified domain. Set one up here. Once it's verified, you can finish this email."
            }
            isEmpty
            actionElementOverride={
                <div className="flex gap-2 flex-wrap">
                    {testSenderOffered ? (
                        <LemonButton
                            type="primary"
                            onClick={chooseTestSender}
                            data-attr="transactional-email-wizard-use-test-sender"
                        >
                            Use the PostHog test sender
                        </LemonButton>
                    ) : null}
                    <LemonButton
                        type={testSenderOffered ? 'secondary' : 'primary'}
                        onClick={onAddSender}
                        data-attr="transactional-email-wizard-setup-sender"
                    >
                        Set up a sending domain
                    </LemonButton>
                    {/* Verification can finish after the setup closes, so this picks up the sender then. */}
                    <LemonButton
                        type="secondary"
                        onClick={checkAgain}
                        loading={integrationsLoading || sandboxStatusLoading || suspensionStatusLoading}
                        data-attr="transactional-email-wizard-check-senders"
                    >
                        Check again
                    </LemonButton>
                </div>
            }
        />
    )
}
