// PROTOTYPE (throwaway): "+ Add channel" opens the real channel setup modal straight away, without a detour
// through the Channels page. Slack leaves the app for OAuth, so it is not offered here.
import { useActions, useValues } from 'kea'

import { IconAndroid, IconApple, IconLetter, IconPlus } from '@posthog/icons'
import { LemonButton, LemonMenu } from '@posthog/lemon-ui'

import { SetupTaskId } from 'lib/components/ProductSetup'
import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { IconTwilio } from 'lib/lemon-ui/icons'

import { ChannelSetupModal } from '../../Channels/ChannelSetupModal'

export function AddChannelButton({
    size = 'xsmall',
    type = 'secondary',
    withModal = true,
}: {
    size?: 'xsmall' | 'small'
    type?: 'primary' | 'secondary' | 'tertiary'
    /** False where the real Channels view is mounted too, since it renders the same modal. */
    withModal?: boolean
}): JSX.Element {
    const { setupModalOpen, setupModalType, selectedIntegration } = useValues(integrationsLogic)
    const { openSetupModal, closeSetupModal, markTaskAsCompleted } = useActions(integrationsLogic)

    return (
        <>
            <LemonMenu
                placement="bottom-end"
                items={[
                    {
                        label: 'Email domain',
                        icon: <IconLetter />,
                        onClick: () => openSetupModal(undefined, 'email'),
                        'data-attr': 'prototype-add-channel-email',
                    },
                    {
                        label: 'Push · Firebase (Android)',
                        icon: <IconAndroid />,
                        onClick: () => openSetupModal(undefined, 'firebase'),
                    },
                    {
                        label: 'Push · Apple (iOS)',
                        icon: <IconApple />,
                        onClick: () => openSetupModal(undefined, 'apns'),
                    },
                    {
                        label: 'SMS · Twilio',
                        icon: <IconTwilio />,
                        onClick: () => openSetupModal(undefined, 'twilio'),
                    },
                ]}
            >
                <LemonButton size={size} type={type} icon={<IconPlus />} data-attr="prototype-add-channel">
                    Add channel
                </LemonButton>
            </LemonMenu>
            {withModal && (
                <ChannelSetupModal
                    isOpen={setupModalOpen}
                    channelType={setupModalType}
                    integration={selectedIntegration || undefined}
                    onClose={closeSetupModal}
                    onComplete={() => {
                        markTaskAsCompleted(SetupTaskId.SetUpFirstWorkflowChannel)
                        closeSetupModal()
                    }}
                />
            )}
        </>
    )
}
