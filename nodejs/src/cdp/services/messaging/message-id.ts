import { keyedRunId } from '../../intake/run-intake'
import { CyclotronInvocationQueueParametersEmailType } from '../../schema/cyclotron'
import { CyclotronJobInvocationHogFunction } from '../../types'
import { buildWorkflowStepDispatchKey } from '../../utils/workflow-step-dispatch-key'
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

// A rerun runs the Hog program again and can reach the same async step with another email, so the email is part of
// the key. Take it as the job carries it: retries re-attach those parameters unchanged, unlike the rendered send.
export const deliveryKeyOf = (
    invocation: CyclotronJobInvocationHogFunction,
    email: CyclotronInvocationQueueParametersEmailType
): string => {
    const { actionId, actionStepCount, vmState } = invocation.state
    const step =
        actionId && actionStepCount !== undefined
            ? buildWorkflowStepDispatchKey(invocation.id, actionId, actionStepCount)
            : invocation.id
    return keyedRunId(
        invocation.teamId,
        DELIVERY_KEY_SCOPE,
        JSON.stringify([
            step,
            vmState?.asyncSteps ?? 0,
            email.to.email,
            email.cc,
            email.bcc,
            email.subject,
            email.text,
            email.html,
        ])
    )
}
