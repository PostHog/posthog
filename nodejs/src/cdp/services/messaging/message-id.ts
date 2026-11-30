import { keyedRunId } from '../../intake/run-intake'
import { CyclotronJobInvocationHogFunction } from '../../types'
import { isTransactionalEmailSend } from './email-status.service'

const MESSAGE_ID_SCOPE = 'email'

const workflowStepOf = ({ id, state }: CyclotronJobInvocationHogFunction): string | null =>
    state.actionId ? `${id}:${state.actionId}:${state.actionStepCount ?? 0}` : null

export const messageIdOf = (invocation: CyclotronJobInvocationHogFunction): string => {
    const workflowStep = workflowStepOf(invocation)
    return isTransactionalEmailSend(invocation) || workflowStep === null
        ? invocation.id
        : keyedRunId(invocation.teamId, MESSAGE_ID_SCOPE, workflowStep)
}
