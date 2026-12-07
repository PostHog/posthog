import { useActions } from 'kea'

import { IconBolt, IconDecisionTree, IconMegaphone, IconPlus, IconServer } from '@posthog/icons'
import { LemonButton, LemonMenu } from '@posthog/lemon-ui'

import { getAccessControlDisabledReason } from 'lib/utils/accessControlUtils'
import { urls } from 'scenes/urls'

import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { messagingOverviewLogic } from './messagingOverviewLogic'

export function MessagingNewMenu(): JSX.Element {
    const disabledReason = getAccessControlDisabledReason(AccessControlResourceType.Workflow, AccessControlLevel.Editor)
    const { setSection } = useActions(messagingOverviewLogic)
    return (
        <LemonMenu
            items={[
                {
                    label: 'Workflow',
                    icon: <IconDecisionTree />,
                    to: urls.workflowNew(),
                    'data-attr': 'messaging-hub-new-workflow',
                },
                {
                    label: 'Broadcast',
                    icon: <IconMegaphone />,
                    to: urls.broadcastNew(),
                    'data-attr': 'messaging-hub-new-broadcast',
                },
                {
                    label: 'Transactional email',
                    icon: <IconBolt />,
                    to: urls.transactionalNew(),
                    'data-attr': 'messaging-hub-new-transactional',
                },
                {
                    label: 'Add channel',
                    icon: <IconServer />,
                    onClick: () => setSection('channels'),
                    'data-attr': 'messaging-hub-new-channel',
                },
            ]}
            placement="bottom-end"
        >
            <LemonButton
                type="primary"
                size="small"
                icon={<IconPlus />}
                disabledReason={disabledReason}
                data-attr="messaging-hub-new"
            >
                New
            </LemonButton>
        </LemonMenu>
    )
}
