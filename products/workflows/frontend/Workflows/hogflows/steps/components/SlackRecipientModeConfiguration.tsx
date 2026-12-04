import { useActions, useValues } from 'kea'
import { useEffect } from 'react'

import { LemonSegmentedButton } from '@posthog/lemon-ui'

import { FEATURE_FLAGS } from 'lib/constants'
import { LemonField } from 'lib/lemon-ui/LemonField'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'

import { workflowLogic } from '../../../workflowLogic'
import { SlackRecipientMode, TEMPLATE_ID_BY_MODE, savesOutput, slackRecipientMode } from '../slackRecipientMode'

export function SlackRecipientModeConfiguration({
    actionId,
    mode,
}: {
    actionId: string
    mode: SlackRecipientMode
}): JSX.Element | null {
    const { featureFlags } = useValues(featureFlagLogic)
    const { hogFunctionTemplatesById, hogFunctionTemplateLoading, hogFunctionTemplateListLoading, workflow } =
        useValues(workflowLogic)
    const { loadHogFunctionTemplateOnce, switchSlackRecipientMode } = useActions(workflowLogic)

    const visible = !!featureFlags[FEATURE_FLAGS.WORKFLOW_SLACK_DM_TEAM_MEMBER_ACTION] || mode === 'team_member'
    const otherMode: SlackRecipientMode = mode === 'channel' ? 'team_member' : 'channel'
    const otherTemplateId = TEMPLATE_ID_BY_MODE[otherMode]
    const currentTemplateId = TEMPLATE_ID_BY_MODE[mode]

    useEffect(() => {
        if (visible && !hogFunctionTemplateListLoading) {
            loadHogFunctionTemplateOnce(otherTemplateId)
            loadHogFunctionTemplateOnce(currentTemplateId)
        }
    }, [visible, otherTemplateId, currentTemplateId, hogFunctionTemplateListLoading, loadHogFunctionTemplateOnce])

    if (!visible) {
        return null
    }

    const missingTemplateId = [otherTemplateId, currentTemplateId].find((id) => !hogFunctionTemplatesById[id])
    const disabledReason = !missingTemplateId
        ? undefined
        : hogFunctionTemplateLoading(missingTemplateId)
          ? 'Loading…'
          : `${slackRecipientMode(missingTemplateId) === 'channel' ? 'Channel' : 'Team member'} messages aren't available right now. Close and reopen this step to try again.`

    const switchable =
        !disabledReason && !savesOutput(workflow.actions.find((action) => action.id === actionId)?.output_variable)

    return (
        <LemonField.Pure
            label="Send to"
            info="A team member gets a direct message from the PostHog bot. They must be a member of this project."
        >
            <LemonSegmentedButton<SlackRecipientMode>
                fullWidth
                value={mode}
                onChange={(next) => {
                    if (next !== mode) {
                        switchSlackRecipientMode(actionId, next)
                    }
                }}
                disabledReason={disabledReason}
                options={[
                    { value: 'channel', label: 'Channel' },
                    {
                        value: 'team_member',
                        label: 'Team member',
                        'data-attr':
                            switchable && mode === 'channel' ? 'workflow-slack-recipient-mode-team-member' : undefined,
                    },
                ]}
                data-attr="workflow-slack-recipient-mode"
            />
        </LemonField.Pure>
    )
}
