import { useActions } from 'kea'

import { IconAndroid, IconApple, IconLetter, IconPlus } from '@posthog/icons'
import { LemonButton, LemonMenu } from '@posthog/lemon-ui'

import { RestrictionScope, useRestrictedArea } from 'lib/components/RestrictedArea'
import { TeamMembershipLevel } from 'lib/constants'
import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { IconTwilio } from 'lib/lemon-ui/icons'

/** Opens the channel setup modal the hub mounts once at its root. Only project admins can add a channel. */
export function AddChannelButton({
    size = 'xsmall',
    type = 'secondary',
}: {
    size?: 'xsmall' | 'small'
    type?: 'primary' | 'secondary'
}): JSX.Element {
    const { openSetupModal } = useActions(integrationsLogic)
    const restrictedReason = useRestrictedArea({
        scope: RestrictionScope.Project,
        minimumAccessLevel: TeamMembershipLevel.Admin,
    })

    return (
        <LemonMenu
            placement="bottom-end"
            items={[
                {
                    label: 'Email domain',
                    icon: <IconLetter />,
                    onClick: () => openSetupModal(undefined, 'email'),
                    'data-attr': 'messaging-hub-add-channel-email',
                },
                {
                    label: 'Push with Firebase (Android)',
                    icon: <IconAndroid />,
                    onClick: () => openSetupModal(undefined, 'firebase'),
                    'data-attr': 'messaging-hub-add-channel-firebase',
                },
                {
                    label: 'Push with Apple (iOS)',
                    icon: <IconApple />,
                    onClick: () => openSetupModal(undefined, 'apns'),
                    'data-attr': 'messaging-hub-add-channel-apns',
                },
                {
                    label: 'SMS with Twilio',
                    icon: <IconTwilio />,
                    onClick: () => openSetupModal(undefined, 'twilio'),
                    'data-attr': 'messaging-hub-add-channel-twilio',
                },
            ]}
        >
            <LemonButton
                size={size}
                type={type}
                icon={<IconPlus />}
                disabledReason={restrictedReason}
                data-attr="messaging-hub-add-channel"
            >
                Add channel
            </LemonButton>
        </LemonMenu>
    )
}
