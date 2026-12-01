import { HogFlowAction } from '~/cdp/schema/hogflow'
import { acceptedSendEmailFields } from '~/cdp/services/hogflows/transactional-email'
import { RedisV2 } from '~/common/redis/redis-v2'
import { logger } from '~/common/utils/logger'

import { CyclotronJobInvocationHogFunction, MessageOptOutRecord } from '../../types'
import { NATIVE_PUSH_TEMPLATE_ID, pushRecipientOtherThanRunPerson } from '../../utils/push-subscription-utils'
import { workflowStepDispatchKeyFromInvocation } from '../../utils/workflow-step-dispatch-key'
import { PersonsManagerService } from '../managers/persons-manager.service'
import { RecipientsManagerService } from '../managers/recipients-manager.service'
import { TeamWorkflowsConfigService } from '../managers/team-workflows-config.service'
import { EmailSuppressionService } from './email-suppression.service'
import { removeSuppressedRecipients } from './helpers/suppressed-recipients'
import { parseWorkflowEmailPause } from './helpers/workflow-email-pause'

type MessageFunctionActionType = 'function_email' | 'function_sms' | 'function_push'

type MessageAction = Extract<HogFlowAction, { type: MessageFunctionActionType }>

export type RecipientSkipReason = 'suppressed' | 'opted_out'

const FREQUENCY_CAP_SCRIPT = `
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', tonumber(ARGV[1]) - tonumber(ARGV[2]))
if not redis.call('ZSCORE', KEYS[1], ARGV[4]) then
    local count = redis.call('ZCARD', KEYS[1])
    if count >= tonumber(ARGV[3]) then
        local freeing = redis.call('ZRANGE', KEYS[1], count - tonumber(ARGV[3]), count - tonumber(ARGV[3]), 'WITHSCORES')
        return tonumber(freeing[2]) + tonumber(ARGV[2])
    end
end
redis.call('ZADD', KEYS[1], ARGV[1], ARGV[4])
redis.call('PEXPIRE', KEYS[1], ARGV[2])
return 0
`

export type FrequencyCapCheck = { capped: false } | { capped: true; nextSlotAt: number; holdHours: number | null }

const sameRecipient = (a: string, b: string, anyCase: boolean): boolean =>
    a === b || (anyCase && a.toLowerCase() === b.toLowerCase())

export class RecipientPreferencesService {
    constructor(
        private recipientsManager: RecipientsManagerService,
        private emailSuppressionService: EmailSuppressionService,
        private frequencyCap?: {
            teamWorkflowsConfig: TeamWorkflowsConfigService
            valkey: RedisV2
            persons: Pick<PersonsManagerService, 'getCyclotronPerson'>
        }
    ) {}

    public async checkFrequencyCap(
        invocation: CyclotronJobInvocationHogFunction,
        action: HogFlowAction
    ): Promise<FrequencyCapCheck> {
        const messageAction = this.asMessageAction(action)
        const frequencyCap = this.frequencyCap
        if (
            !frequencyCap ||
            !messageAction ||
            messageAction.config.message_category_type === 'transactional' ||
            (messageAction.type === 'function_email' && messageAction.config.skip_frequency_cap === true) ||
            (messageAction.type === 'function_email' &&
                (await this.emailWorkerWillSkip(invocation, frequencyCap.teamWorkflowsConfig)))
        ) {
            return { capped: false }
        }
        return this.checkMarketingFrequencyCap({
            teamId: invocation.teamId,
            resolvePersonId: () => this.cappedPersonId(invocation, messageAction, frequencyCap.persons),
            dispatchKey: workflowStepDispatchKeyFromInvocation(invocation) ?? `${invocation.id}:${action.id}`,
        })
    }

    public async checkMarketingFrequencyCap({
        teamId,
        resolvePersonId,
        dispatchKey,
    }: {
        teamId: number
        resolvePersonId: () => Promise<string | undefined>
        dispatchKey: string
    }): Promise<FrequencyCapCheck> {
        if (!this.frequencyCap) {
            return { capped: false }
        }
        const { teamWorkflowsConfig, valkey } = this.frequencyCap
        try {
            const { max_messages, window_days, hold_hours } = await teamWorkflowsConfig.getFrequencyCap(teamId)
            if (!max_messages || !window_days) {
                return { capped: false }
            }
            const personId = await resolvePersonId()
            if (!personId) {
                return { capped: false }
            }
            const nextSlotAt = await valkey.useClient(
                { name: 'workflows-frequency-cap', failOpen: true },
                (client) =>
                    client.eval(
                        FREQUENCY_CAP_SCRIPT,
                        1,
                        `@posthog/workflows-frequency-cap/${teamId}/${personId}`,
                        Date.now(),
                        window_days * 24 * 60 * 60 * 1000,
                        max_messages,
                        dispatchKey
                    ) as Promise<number>
            )
            return nextSlotAt ? { capped: true, nextSlotAt, holdHours: hold_hours } : { capped: false }
        } catch (error) {
            logger.error(`Failed to check the frequency cap for team ${teamId}:`, error)
            return { capped: false }
        }
    }

    private async emailWorkerWillSkip(
        invocation: CyclotronJobInvocationHogFunction,
        teamWorkflowsConfig: TeamWorkflowsConfigService
    ): Promise<boolean> {
        const recipient = invocation.state.globals.inputs?.email?.to?.email
        return (
            typeof recipient !== 'string' ||
            !recipient.trim() ||
            parseWorkflowEmailPause(invocation.hogFunction.metadata) !== null ||
            (await teamWorkflowsConfig.getEmailSendingSuspension(invocation.teamId)) !== null
        )
    }

    private async cappedPersonId(
        invocation: CyclotronJobInvocationHogFunction,
        action: MessageAction,
        persons: Pick<PersonsManagerService, 'getCyclotronPerson'>
    ): Promise<string | undefined> {
        const { globals } = invocation.state
        const named =
            action.type === 'function_push'
                ? pushRecipientOtherThanRunPerson(globals.inputs?.distinctId, globals)
                : null
        if (!named) {
            return globals.person?.id
        }
        return (await persons.getCyclotronPerson(invocation.teamId, named, 'distinct_id'))?.id
    }

    public async shouldSkipAction(
        invocation: CyclotronJobInvocationHogFunction,
        hogFlowAction: HogFlowAction,
        runOptOuts: MessageOptOutRecord[] = []
    ): Promise<RecipientSkipReason | null> {
        const action = this.asMessageAction(hogFlowAction)
        if (!action) {
            return null
        }

        if (await this.isRecipientSuppressed(invocation, action)) {
            return 'suppressed'
        }

        if (action.config.message_category_type === 'transactional') {
            return null
        }

        return (await this.isRecipientOptedOutOfAction(invocation, action, runOptOuts)) ? 'opted_out' : null
    }

    private async isRecipientSuppressed(
        invocation: CyclotronJobInvocationHogFunction,
        action: MessageAction
    ): Promise<boolean> {
        if (action.type !== 'function_email') {
            return false
        }

        const emailInputs = {
            ...invocation.state.globals.inputs?.email,
            ...acceptedSendEmailFields(invocation.state.send),
        }
        const result = await removeSuppressedRecipients(
            {
                to: { email: typeof emailInputs?.to?.email === 'string' ? emailInputs.to.email : undefined },
                cc: typeof emailInputs?.cc === 'string' ? emailInputs.cc : undefined,
                bcc: typeof emailInputs?.bcc === 'string' ? emailInputs.bcc : undefined,
            },
            (email) =>
                this.emailSuppressionService.isKnownSuppressed(invocation.teamId, email, {
                    transactional: action.config.message_category_type === 'transactional',
                })
        )
        return result.skip
    }

    private asMessageAction(action: HogFlowAction): MessageAction | null {
        if (['function_email', 'function_sms', 'function_push'].includes(action.type)) {
            return action as MessageAction
        }
        if (action.type === 'function' && action.config.template_id === NATIVE_PUSH_TEMPLATE_ID) {
            return { ...action, type: 'function_push' } as unknown as MessageAction
        }
        return null
    }

    private async isRecipientOptedOutOfAction(
        invocation: CyclotronJobInvocationHogFunction,
        action: MessageAction,
        runOptOuts: MessageOptOutRecord[]
    ): Promise<boolean> {
        let identifier

        if (action.type === 'function_sms') {
            identifier = invocation.state.globals.inputs?.to_number
        } else if (action.type === 'function_email') {
            identifier = invocation.state.globals.inputs?.email?.to?.email
        } else if (action.type === 'function_push') {
            const { globals } = invocation.state
            identifier =
                pushRecipientOtherThanRunPerson(globals.inputs?.distinctId, globals) ??
                globals.person?.distinct_id ??
                globals.event?.distinct_id
        }

        if (!identifier) {
            if (action.type === 'function_email') {
                return false
            }
            throw new Error(
                `No recipient identifier found for message action [Action:${action.id}]. Check that the message 'to' field is set correctly for this person.`
            )
        }

        const categoryId = action.config.message_category_id || '$all'
        const trimmedIdentifier = String(identifier).trim()
        if (
            runOptOuts.some(
                (optOut) =>
                    sameRecipient(optOut.identifier, trimmedIdentifier, action.type === 'function_email') &&
                    (optOut.categoryId === categoryId || optOut.categoryId === '$all')
            )
        ) {
            return true
        }

        try {
            const recipient = await this.recipientsManager.get({
                teamId: invocation.teamId,
                identifier: identifier,
                ...(action.type === 'function_email' ? { anyCase: true } : {}),
            })

            if (!recipient) {
                return false
            }

            const messageCategoryPreference = this.recipientsManager.getPreference(recipient, categoryId)
            const allMarketingPreferences = this.recipientsManager.getAllMarketingMessagingPreference(recipient)

            return messageCategoryPreference === 'OPTED_OUT' || allMarketingPreferences === 'OPTED_OUT'
        } catch (error) {
            logger.error(`Failed to fetch recipient preferences for ${identifier}:`, error)
            return false
        }
    }
}
