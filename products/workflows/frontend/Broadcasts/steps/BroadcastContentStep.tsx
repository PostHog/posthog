import { useActions, useValues } from 'kea'
import { useState } from 'react'

import { LemonBanner, LemonButton, LemonSwitch } from '@posthog/lemon-ui'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { objectsEqual } from 'lib/utils/objects'
import { EmailTemplater, TemplatePickerModal } from 'scenes/hog-functions/email-templater/EmailTemplater'
import type { EmailFieldErrors, EmailTemplate } from 'scenes/hog-functions/email-templater/types'

import { IntegrationType } from '~/types'

import { EmailSetupModal } from '../../Channels/EmailSetup/EmailSetupModal'
import { AiEmailDraftStatus } from '../../MessageAudience/AiEmailDraftStatus'
import { buildSampleGlobals } from '../../Workflows/hogflows/steps/components/HogFlowFunctionConfiguration'
import { RunLinkTagHint } from '../../Workflows/hogflows/steps/components/RunLinkTagHint'
import { RunLinkTagSwitch } from '../../Workflows/hogflows/steps/components/RunLinkTagSwitch'
import { utmKeysFromDefaultAfterEdit } from '../../Workflows/hogflows/steps/components/utmDefaults'
import { UTM_TAG_KEYS, UtmTagFields } from '../../Workflows/hogflows/steps/components/UtmTagFields'
import { UtmTeamDefaultControls } from '../../Workflows/hogflows/steps/components/UtmTeamDefaultControls'
import {
    BroadcastEmailValue,
    DEFAULT_BROADCAST_EMAIL,
    broadcastWizardLogic,
    getMissingSenderIds,
    getSenderIds,
} from '../broadcastWizardLogic'
import { BroadcastABTestPanel } from './BroadcastABTestPanel'
import { BroadcastChannelSwitch } from './BroadcastChannelSwitch'
import { isMissingContentError } from './broadcastContentErrors'
import { BroadcastPushComposer } from './BroadcastPushComposer'
import { BroadcastSandboxTest } from './BroadcastSandboxTest'

export function BroadcastContentStep(): JSX.Element {
    const {
        broadcast,
        email,
        name,
        stepValidationErrors,
        templatingErrors,
        abTestTemplatingErrors,
        selectedSender,
        emailSettings,
        emailStepSensitive,
        aiEmailDraftStatus,
        channel,
        abTest,
        editingVariant,
    } = useValues(broadcastWizardLogic)
    const { setEmail, setEmailSettings, setABTest } = useActions(broadcastWizardLogic)
    const abTestsEnabled = useFeatureFlag('WORKFLOWS_AB_TESTS')
    const editingB = !!abTest && editingVariant === 'b'
    const { integrations, integrationsLoading } = useValues(integrationsLogic)
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    const { loadIntegrations } = useActions(integrationsLogic)
    const [templatePickerOpen, setTemplatePickerOpen] = useState(false)
    // null: closed. 'new': set up a sender. An integration: finish verifying that one.
    const [senderSetup, setSenderSetup] = useState<'new' | IntegrationType | null>(null)

    const hasSenders = !!integrations?.some((integration) => integration.kind === 'email')
    const senderUnverified = !!selectedSender && selectedSender.config?.verified !== true
    // A deleted sender would otherwise show as its bare id, so the picker leaves it out.
    const missingSenderIds = integrations ? getMissingSenderIds(email.from, integrations) : []
    const remainingSenderIds = getSenderIds(email.from).filter((id) => !missingSenderIds.includes(id))
    const editorValue = missingSenderIds.length
        ? {
              ...email,
              from: {
                  ...email.from,
                  integrationId: remainingSenderIds[0],
                  integrationIds: remainingSenderIds.length > 1 ? remainingSenderIds : undefined,
              },
          }
        : email

    // Closing the modal after Continue also keeps the sender it created or verified.
    const closeSenderSetup = (integrationId?: number): void => {
        setSenderSetup(null)
        if (integrationId) {
            loadIntegrations()
            setEmail({
                ...email,
                from: {
                    ...email.from,
                    integrationId,
                    integrationIds:
                        senderSetup !== 'new' && remainingSenderIds.length > 1 ? remainingSenderIds : undefined,
                },
            })
        }
    }

    // A parser message can quote the template, so it is kept out of the matching by wording below.
    const templatingMessages: (string | undefined)[] = [
        ...Object.values(templatingErrors),
        ...Object.values(abTestTemplatingErrors),
    ]
    const variantTemplatingErrors = editingB ? abTestTemplatingErrors : templatingErrors
    // In the redesign a field that is only still empty isn't an error yet. Continue says what's missing instead.
    const errors = stepValidationErrors.content.filter(
        (error) =>
            !templatingMessages.includes(error) &&
            !(todayRailNav && isMissingContentError(error)) &&
            error.endsWith('variant B') === editingB
    )
    const fieldErrors: EmailFieldErrors = {
        from: errors.find((error) => error.includes('sender')),
        to: variantTemplatingErrors.to,
        subject: errors.find((error) => error.includes('subject')) ?? variantTemplatingErrors.subject,
        preheader: variantTemplatingErrors.preheader,
        body: errors.find((error) => error.includes('content')) ?? variantTemplatingErrors.body,
    }

    // A push broadcast keeps its composer even with the flag off, so it can still be read and fixed.
    if (channel === 'push') {
        return (
            <div className="flex flex-col gap-4 min-h-[36rem] @container">
                <div className="flex items-start justify-between gap-2">
                    <div>
                        <h2 className="m-0 text-xl font-semibold">Write your push notification</h2>
                        <p className="m-0 text-secondary">
                            Pick the apps to send through, then add a title and message.
                        </p>
                    </div>
                    <BroadcastChannelSwitch />
                </div>
                <BroadcastPushComposer />
            </div>
        )
    }

    return (
        <div className="flex flex-col gap-2 min-h-[36rem]">
            <div className="flex items-start justify-between gap-2">
                <div>
                    <h2 className="m-0 text-xl font-semibold">Write your email</h2>
                    <p className="m-0 text-secondary">Pick a sender, add a subject, and design the email.</p>
                </div>
                <div className="flex flex-wrap items-center justify-end gap-2">
                    <BroadcastChannelSwitch />
                    <LemonButton
                        type="secondary"
                        size="small"
                        onClick={() => setTemplatePickerOpen(true)}
                        data-attr="broadcast-wizard-template-picker"
                    >
                        Start from template
                    </LemonButton>
                </div>
            </div>
            <TemplatePickerModal isOpen={templatePickerOpen} onClose={() => setTemplatePickerOpen(false)} />
            {!integrationsLoading && integrations && !hasSenders ? (
                <LemonBanner
                    type="info"
                    action={{
                        children: 'Set up email sender',
                        onClick: () => setSenderSetup('new'),
                        'data-attr': 'broadcast-setup-sender',
                    }}
                >
                    Broadcasts send from your own domain. Set up a sender, then verify the domain with a few DNS
                    records.
                </LemonBanner>
            ) : senderUnverified ? (
                <LemonBanner
                    type="warning"
                    action={{
                        children: 'Verify domain',
                        onClick: () => setSenderSetup(selectedSender),
                        'data-attr': 'broadcast-verify-sender',
                    }}
                >
                    {selectedSender?.display_name} is not verified yet. You can keep writing, but the broadcast can't
                    send until its domain is verified.
                </LemonBanner>
            ) : null}
            <BroadcastSandboxTest
                onSetUpDomain={() => setSenderSetup(senderUnverified && selectedSender ? selectedSender : 'new')}
            />
            {senderSetup ? (
                <EmailSetupModal
                    integration={senderSetup === 'new' ? undefined : senderSetup}
                    entry="broadcast"
                    onClose={closeSenderSetup}
                    onComplete={closeSenderSetup}
                />
            ) : null}
            {aiEmailDraftStatus ? <AiEmailDraftStatus {...aiEmailDraftStatus} /> : null}
            {abTestsEnabled || abTest ? <BroadcastABTestPanel /> : null}
            <EmailTemplater
                key={editingB ? 'variant-b' : 'variant-a'}
                type="native_email"
                templating="liquid"
                liveChanges
                quillHeader={todayRailNav}
                // Variant B always sends from variant A's sender to variant A's recipient.
                value={
                    (editingB
                        ? { ...abTest.email, from: editorValue.from, to: editorValue.to }
                        : editorValue) as unknown as EmailTemplate
                }
                defaultValue={DEFAULT_BROADCAST_EMAIL as unknown as EmailTemplate}
                onChange={(value) => {
                    const next = value as unknown as BroadcastEmailValue
                    if (!editingB) {
                        setEmail(next)
                        return
                    }
                    // Sender and recipient edits on variant B's tab apply to both variants.
                    if (!objectsEqual(next.from, editorValue.from) || !objectsEqual(next.to, editorValue.to)) {
                        setEmail({ ...email, from: next.from, to: next.to })
                    }
                    setABTest({ ...abTest, email: next })
                }}
                variables={buildSampleGlobals({ type: 'batch' }, null)}
                fieldErrors={fieldErrors}
            />
            {email.to?.email && !email.to.email.includes('{{') ? (
                <span className="text-xs text-warning" data-attr="broadcast-fixed-recipient-hint">
                    Every email in this broadcast goes to {email.to.email}, not to each person in the audience. Use{' '}
                    <code>{'{{ person.properties.email }}'}</code> to send each person their own email.
                </span>
            ) : null}
            <div className="flex flex-wrap gap-2">
                <LemonSwitch
                    label="Track opens and link clicks"
                    checked={emailSettings.trackingEnabled}
                    onChange={(trackingEnabled) => setEmailSettings({ trackingEnabled })}
                    bordered
                    data-attr="broadcast-tracking-toggle"
                />
                {emailSettings.trackingEnabled && !emailStepSensitive && (
                    <RunLinkTagSwitch
                        label="Connect clicks to sessions"
                        checked={emailSettings.runLinkTagEnabled}
                        onChange={(runLinkTagEnabled) => setEmailSettings({ runLinkTagEnabled })}
                        bordered
                        data-attr="broadcast-run-link-tag-toggle"
                    />
                )}
                <LemonSwitch
                    label="Add UTM tags to links"
                    checked={emailSettings.utmTagsEnabled}
                    onChange={(utmTagsEnabled) => setEmailSettings({ utmTagsEnabled })}
                    bordered
                    data-attr="broadcast-utm-tags-toggle"
                />
            </div>
            {emailSettings.trackingEnabled ? (
                !emailStepSensitive && <RunLinkTagHint />
            ) : (
                <span className="text-xs text-secondary">
                    Links stay as written and no tracking pixel is added, so this broadcast shows no opens or clicks.
                </span>
            )}
            {emailSettings.utmTagsEnabled && (
                <>
                    <UtmTagFields
                        value={emailSettings.utmParams}
                        onChange={(utmParams) =>
                            setEmailSettings({
                                utmParams,
                                utmParamsFromDefault: utmKeysFromDefaultAfterEdit(
                                    emailSettings.utmParamsFromDefault,
                                    emailSettings.utmParams,
                                    utmParams
                                ),
                            })
                        }
                        campaignDefault={name || 'Broadcast name'}
                        contentDefault={
                            broadcast?.actions?.find((action) => action.type === 'function_email')?.name ?? 'Send email'
                        }
                    />
                    <UtmTeamDefaultControls
                        value={emailSettings.utmParams}
                        onSavedAsTeamDefault={() => setEmailSettings({ utmParamsFromDefault: [...UTM_TAG_KEYS] })}
                    />
                </>
            )}
        </div>
    )
}
