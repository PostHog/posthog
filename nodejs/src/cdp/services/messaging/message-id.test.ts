import { createExampleInvocation } from '~/cdp/_tests/fixtures'
import { keyedRunId } from '~/cdp/intake/run-intake'
import { CyclotronJobInvocationHogFunction } from '~/cdp/types'
import { UUIDT } from '~/common/utils/utils'

import { TRANSACTIONAL_EMAIL_EVENT } from '../hogflows/hogflow-sensitivity'
import { messageIdOf } from './message-id'

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/

type Step = { runId?: string; actionId?: string; actionStepCount?: number; attempts?: number; rerunAttempts?: number }

const RUN_ID = new UUIDT().toString()

const workflowEmail = (step: Step = {}): CyclotronJobInvocationHogFunction => {
    const invocation = createExampleInvocation({ team_id: 2 })
    invocation.id = step.runId ?? RUN_ID
    invocation.state.globals.event.event = '$pageview'
    invocation.state.actionId = 'actionId' in step ? step.actionId : 'email-1'
    invocation.state.actionStepCount = 'actionStepCount' in step ? step.actionStepCount : 3
    invocation.state.attempts = step.attempts ?? 0
    invocation.state.rerunAttempts = step.rerunAttempts
    return invocation
}

const transactionalEmail = (runId: string): CyclotronJobInvocationHogFunction => {
    const invocation = workflowEmail({ runId, actionStepCount: 0 })
    invocation.state.globals.event.event = TRANSACTIONAL_EMAIL_EVENT
    return invocation
}

describe('messageIdOf', () => {
    it.each([
        ['a keyed transactional run', keyedRunId(2, 'transactional-email', 'reset-password-42')],
        ['a transactional run without a key', new UUIDT().toString()],
    ])('keeps the run id as the message id of %s', (_name, runId) => {
        expect(messageIdOf(transactionalEmail(runId))).toEqual(runId)
    })

    it('gives a workflow email step a uuid of its own, apart from its run id', () => {
        const messageId = messageIdOf(workflowEmail())

        expect(messageId).toMatch(UUID)
        expect(messageId).not.toEqual(RUN_ID)
    })

    it.each<[string, Step]>([
        ['a replay of the same dequeue', {}],
        ['a retry of the step', { attempts: 2 }],
        ['a rerun of the run', { rerunAttempts: 1 }],
        ['a second rerun of the run', { rerunAttempts: 2 }],
    ])('gives %s the message id of the first send', (_name, step) => {
        expect(messageIdOf(workflowEmail(step))).toEqual(messageIdOf(workflowEmail()))
    })

    it('reads a step count missing from a legacy state as 0', () => {
        expect(messageIdOf(workflowEmail({ actionStepCount: undefined }))).toEqual(
            messageIdOf(workflowEmail({ actionStepCount: 0 }))
        )
    })

    it.each<[string, Step]>([
        ['another email step of the run at the same step count', { actionId: 'email-2' }],
        ['a loop that visits the same step again', { actionStepCount: 7 }],
        ['another run, such as a batch child or a replayed event', { runId: new UUIDT().toString() }],
    ])('gives %s a message id of its own', (_name, step) => {
        expect(messageIdOf(workflowEmail(step))).not.toEqual(messageIdOf(workflowEmail()))
    })

    it('keeps the invocation id as the message id of a send outside a workflow step', () => {
        const destinationEmail = workflowEmail({ actionId: undefined, actionStepCount: undefined })

        expect(messageIdOf(destinationEmail)).toEqual(RUN_ID)
    })
})
