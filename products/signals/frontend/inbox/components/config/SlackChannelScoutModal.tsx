import { useActions, useValues } from 'kea'
import { Form } from 'kea-forms'
import { useId } from 'react'

import { IconChat } from '@posthog/icons'
import { LemonButton, LemonInput, LemonInputSelect, LemonModal, LemonSelect, LemonTextArea } from '@posthog/lemon-ui'

import { LemonField } from 'lib/lemon-ui/LemonField'

import { SlackScoutGoalEnumApi } from 'products/signals/frontend/generated/api.schemas'

import { scoutFleetLogic } from '../../logics/scoutFleetLogic'
import {
    MAX_SLACK_SCOUT_CHANNELS,
    SLACK_SCOUT_GOAL_OPTIONS,
    SLACK_SCOUT_SCHEDULE_OPTIONS,
    slackChannelScoutLogic,
} from '../../logics/slackChannelScoutLogic'

export function SlackChannelScoutModal(): JSX.Element {
    const formId = useId()
    const {
        isSlackScoutModalOpen,
        isSlackScoutSubmitting,
        slackScoutChanged,
        channelSources,
        channelOptions,
        unsyncedChannelCount,
        slackScout,
        selectedGoalOption,
    } = useValues(slackChannelScoutLogic)
    const { closeSlackScoutModal, pickSlackScoutSource, buildSlackScoutWithAgent } = useActions(slackChannelScoutLogic)
    const { runningChatType, scoutChatDisabledReason } = useValues(scoutFleetLogic)

    // The form is modal, so an authoring chat that starts while it is open is the one it asked for.
    const isStartingChat = runningChatType === 'author_scout'
    const isBusy = isSlackScoutSubmitting || isStartingChat
    const agentDisabledReason =
        (isSlackScoutSubmitting ? 'Creating' : null) ??
        scoutChatDisabledReason ??
        (runningChatType !== null && !isStartingChat ? 'Starting another task…' : null) ??
        (!slackScout.source_id || slackScout.channel_ids.length === 0 ? 'Pick at least one channel first' : null)

    const handleClose = (): void => {
        if (!isBusy) {
            closeSlackScoutModal()
        }
    }

    return (
        <LemonModal
            isOpen={isSlackScoutModalOpen}
            onClose={handleClose}
            title="New Slack channel scout"
            description="The scout reads new messages in the channels you pick and files a report when it finds what its goal asks for. It skips a run when the channels have no new messages."
            width={560}
            hasUnsavedInput={slackScoutChanged}
            footer={
                <>
                    <div className="flex-1">
                        <LemonButton
                            type="tertiary"
                            icon={<IconChat />}
                            loading={isStartingChat}
                            disabledReason={agentDisabledReason ?? undefined}
                            onClick={buildSlackScoutWithAgent}
                            tooltip="An agent reads recent messages in these channels, suggests what to report, and drafts the scout with you in a chat."
                            data-attr="signal-slack-scout-build-with-agent"
                        >
                            Build with an agent
                        </LemonButton>
                    </div>
                    <LemonButton
                        type="secondary"
                        onClick={handleClose}
                        disabledReason={
                            isSlackScoutSubmitting ? 'Creating' : isStartingChat ? 'Starting the chat' : undefined
                        }
                    >
                        Cancel
                    </LemonButton>
                    <LemonButton
                        type="primary"
                        form={formId}
                        htmlType="submit"
                        loading={isSlackScoutSubmitting}
                        disabledReason={isStartingChat ? 'Starting the chat' : undefined}
                        data-attr="signal-slack-scout-create"
                    >
                        Create scout
                    </LemonButton>
                </>
            }
        >
            <Form logic={slackChannelScoutLogic} formKey="slackScout" id={formId} enableFormOnSubmit>
                <div className="flex flex-col gap-3">
                    <LemonField name="display_name" label="Name">
                        <LemonInput placeholder="Support channels" data-attr="signal-slack-scout-name" />
                    </LemonField>
                    {(channelSources?.length ?? 0) > 1 && (
                        <LemonField name="source_id" label="Slack source">
                            {({ value }) => (
                                <LemonSelect
                                    value={value}
                                    onChange={(sourceId) => sourceId && pickSlackScoutSource(sourceId)}
                                    options={(channelSources ?? []).map((source) => ({
                                        value: source.id,
                                        label: `${source.label} (${source.channels.length} ${source.channels.length === 1 ? 'channel' : 'channels'})`,
                                    }))}
                                    fullWidth
                                    data-attr="signal-slack-scout-source"
                                />
                            )}
                        </LemonField>
                    )}
                    <LemonField
                        name="channel_ids"
                        label="Channels"
                        help={
                            unsyncedChannelCount > 0
                                ? `${unsyncedChannelCount} more ${unsyncedChannelCount === 1 ? 'channel appears' : 'channels appear'} here after the first sync.`
                                : `Up to ${MAX_SLACK_SCOUT_CHANNELS} channels.`
                        }
                    >
                        {({ value, onChange }) => (
                            <LemonInputSelect
                                mode="multiple"
                                value={value}
                                onChange={onChange}
                                options={channelOptions}
                                placeholder="Pick channels"
                                data-attr="signal-slack-scout-channels"
                            />
                        )}
                    </LemonField>
                    <LemonField name="goal" label="Goal">
                        {({ value, onChange }) => (
                            <LemonSelect
                                value={value}
                                onChange={onChange}
                                options={SLACK_SCOUT_GOAL_OPTIONS.map(({ value, label }) => ({ value, label }))}
                                fullWidth
                                data-attr="signal-slack-scout-goal"
                            />
                        )}
                    </LemonField>
                    <LemonField
                        name="steer"
                        label="What to look for"
                        help={selectedGoalOption.steerHelp}
                        showOptional={selectedGoalOption.value !== SlackScoutGoalEnumApi.Custom}
                    >
                        <LemonTextArea
                            minRows={3}
                            maxRows={8}
                            placeholder={selectedGoalOption.steerPlaceholder}
                            data-attr="signal-slack-scout-steer"
                        />
                    </LemonField>
                    <LemonField name="run_cron_schedule" label="Schedule">
                        {({ value, onChange }) => (
                            <LemonSelect
                                value={value}
                                onChange={onChange}
                                options={SLACK_SCOUT_SCHEDULE_OPTIONS}
                                fullWidth
                                data-attr="signal-slack-scout-schedule"
                            />
                        )}
                    </LemonField>
                </div>
            </Form>
        </LemonModal>
    )
}
