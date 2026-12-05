import { IconBolt, IconDecisionTree, IconMegaphone, IconPhone, IconPlus, IconServer } from '@posthog/icons'
import { LemonButton, LemonMenu } from '@posthog/lemon-ui'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { getAccessControlDisabledReason } from 'lib/utils/accessControlUtils'
import { urls } from 'scenes/urls'

import { AccessControlLevel, AccessControlResourceType } from '~/types'

export function MessagingNewMenu(): JSX.Element {
    const disabledReason = getAccessControlDisabledReason(AccessControlResourceType.Workflow, AccessControlLevel.Editor)
    const pushEnabled = useFeatureFlag('WORKFLOWS_PUSH_NOTIFICATIONS')
    return (
        <LemonMenu
            items={[
                {
                    label: 'Workflow',
                    icon: <IconDecisionTree />,
                    to: urls.workflowNew(),
                    'data-attr': 'messaging-overview-new-workflow',
                },
                {
                    label: 'Broadcast',
                    icon: <IconMegaphone />,
                    to: urls.broadcastNew(),
                    'data-attr': 'messaging-overview-new-broadcast',
                },
                {
                    label: 'Transactional email',
                    icon: <IconBolt />,
                    to: urls.transactionalNew(),
                    'data-attr': 'messaging-overview-new-transactional',
                },
                pushEnabled
                    ? {
                          label: 'Push notification',
                          icon: <IconPhone />,
                          to: urls.workflowNew(),
                          'data-attr': 'messaging-overview-new-push',
                      }
                    : null,
                {
                    label: 'Add channel',
                    icon: <IconServer />,
                    to: urls.workflows('channels'),
                    'data-attr': 'messaging-overview-new-channel',
                },
            ]}
            placement="bottom-end"
        >
            <LemonButton
                type="primary"
                size="small"
                icon={<IconPlus />}
                disabledReason={disabledReason}
                data-attr="messaging-overview-new"
            >
                New
            </LemonButton>
        </LemonMenu>
    )
}
