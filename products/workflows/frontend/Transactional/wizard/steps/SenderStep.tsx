import { useActions, useValues } from 'kea'
import { useState } from 'react'

import { LemonBanner, LemonButton } from '@posthog/lemon-ui'

import { ProductIntroduction } from 'lib/components/ProductIntroduction/ProductIntroduction'
import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { LemonField } from 'lib/lemon-ui/LemonField'
import { Spinner } from 'lib/lemon-ui/Spinner'
import { senderFrom } from 'scenes/hog-functions/email-templater/emailSenderFields'
import { EmailSenderForm } from 'scenes/hog-functions/email-templater/EmailSenderForm'
import { EmailSenderPicker } from 'scenes/hog-functions/email-templater/EmailSenderPicker'

import { EmailSetupModal } from '../../../Channels/EmailSetup/EmailSetupModal'
import { sandboxSenderLogic } from '../../../Channels/sandboxSenderLogic'
import { workflowsEmailSuspensionLogic } from '../../../workflowsEmailSuspensionLogic'
import { transactionalEmailWizardLogic } from '../transactionalEmailWizardLogic'

export function SenderStep(): JSX.Element {
    const { draft } = useValues(transactionalEmailWizardLogic)
    const { updateEmail } = useActions(transactionalEmailWizardLogic)
    const { loadIntegrations } = useActions(integrationsLogic)
    const [senderSetupOpen, setSenderSetupOpen] = useState(false)
    const from = senderFrom(draft.email)

    const finishSenderSetup = (integrationId?: number): void => {
        setSenderSetupOpen(false)
        loadIntegrations()
        if (integrationId && !from.integrationId) {
            updateEmail({ from: { ...from, integrationId } })
        }
    }

    // A new sender swaps the empty state for the picker, so the setup sits outside both to stay open.
    return (
        <>
            <SenderStepContent onAddSender={() => setSenderSetupOpen(true)} />
            {senderSetupOpen ? (
                <EmailSetupModal entry="transactional" onComplete={finishSenderSetup} onClose={finishSenderSetup} />
            ) : null}
        </>
    )
}

function SenderStepContent({ onAddSender }: { onAddSender: () => void }): JSX.Element {
    const { draft, senders, testSenderOffered, sendsFromTestSender } = useValues(transactionalEmailWizardLogic)
    const { updateEmail, chooseTestSender } = useActions(transactionalEmailWizardLogic)
    const { integrations, integrationsLoading } = useValues(integrationsLogic)
    const { loadIntegrations } = useActions(integrationsLogic)
    const { sandboxStatusLoading } = useValues(sandboxSenderLogic)
    const { suspensionStatusLoading } = useValues(workflowsEmailSuspensionLogic)

    // A failed load clears the loading flag, and falls through to the retry below.
    if (
        (integrations === null && integrationsLoading) ||
        (senders.length === 0 && (sandboxStatusLoading || suspensionStatusLoading))
    ) {
        return <Spinner className="text-lg" />
    }

    if (sendsFromTestSender) {
        return (
            <LemonBanner
                type="info"
                className="max-w-200"
                action={{
                    children: 'Set up a sending domain',
                    onClick: onAddSender,
                    'data-attr': 'transactional-email-wizard-setup-sender',
                }}
            >
                This email uses the PostHog test sender until you verify a sending domain. Save it now, and make it
                transactional once your domain is verified.
            </LemonBanner>
        )
    }

    if (senders.length === 0) {
        return (
            <ProductIntroduction
                titleOverride={testSenderOffered ? 'No verified sending domain yet' : 'Set up a sending domain first'}
                thingName="email sender"
                description={
                    testSenderOffered
                        ? 'Transactional emails send from a verified domain. Set one up here, or write the email now with the PostHog test sender and save it. It goes live once your domain is verified.'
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
                            onClick={loadIntegrations}
                            loading={integrationsLoading}
                            data-attr="transactional-email-wizard-check-senders"
                        >
                            Check again
                        </LemonButton>
                    </div>
                }
            />
        )
    }

    const from = senderFrom(draft.email)

    return (
        <div className="max-w-160 flex flex-col gap-3 [&>div]:w-full [&>div]:p-0">
            <LemonField.Pure label="Sender">
                <EmailSenderPicker
                    from={from}
                    senders={senders}
                    dataAttrPrefix="transactional-email"
                    onChangeFrom={(next) => updateEmail({ from: next })}
                    onAddSender={onAddSender}
                />
            </LemonField.Pure>
            <EmailSenderForm
                from={from}
                replyTo={draft.email.replyTo}
                senders={senders}
                dataAttrPrefix="transactional-email"
                onChangeFrom={(next) => updateEmail({ from: next })}
                onChangeReplyTo={(replyTo) => updateEmail({ replyTo })}
                onClear={() => updateEmail({ from: { ...from, name: undefined, email: undefined }, replyTo: '' })}
            />
        </div>
    )
}
