import { keyedRunId } from '../../intake/run-intake'
import { CyclotronJobInvocationHogFunction } from '../../types'
import { workflowStepDispatchKeyFromInvocation } from '../../utils/workflow-step-dispatch-key'
import { isTransactionalEmailSend } from './email-status.service'

const MESSAGE_ID_SCOPE = 'email'
const DELIVERY_KEY_SCOPE = 'email-delivery'

const workflowStepOf = ({ id, state }: CyclotronJobInvocationHogFunction): string | null =>
    state.actionId ? `${id}:${state.actionId}:${state.actionStepCount ?? 0}` : null

export const messageIdOf = (invocation: CyclotronJobInvocationHogFunction): string => {
    const workflowStep = workflowStepOf(invocation)
    return isTransactionalEmailSend(invocation) || workflowStep === null
        ? invocation.id
        : keyedRunId(invocation.teamId, MESSAGE_ID_SCOPE, workflowStep)
}

export const deliveryKeyOf = (invocation: CyclotronJobInvocationHogFunction): string =>
    keyedRunId(
        invocation.teamId,
        DELIVERY_KEY_SCOPE,
        workflowStepDispatchKeyFromInvocation(invocation) ?? `${invocation.id}.r${invocation.state.rerunAttempts ?? 0}`
    )
