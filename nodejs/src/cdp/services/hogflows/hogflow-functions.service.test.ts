import { FixtureHogFlowBuilder } from '~/cdp/_tests/builders/hogflow.builder'
import { createHogFunction } from '~/cdp/_tests/fixtures'

import { CyclotronJobInvocationHogFlow } from '../../types'
import { HogFlowFunctionsService } from './hogflow-functions.service'

describe('HogFlowFunctionsService.buildHogFunctionInvocation', () => {
    const renderError = new Error('Could not execute bytecode for input field: title: Global variable not found 123456')

    const build = (state: Partial<CyclotronJobInvocationHogFlow['state']>): Promise<unknown> => {
        const executor = { hogExecutor: { buildInputsWithGlobals: jest.fn().mockRejectedValue(renderError) } }
        const service = new HogFlowFunctionsService('http://localhost:8010', {} as any, executor as any)
        const hogFlow = new FixtureHogFlowBuilder().withTeamId(1).build()
        const invocation = {
            id: 'run-1',
            teamId: 1,
            functionId: hogFlow.id,
            hogFlow,
            state: { event: {} as any, actionStepCount: 0, ...state },
        } as unknown as CyclotronJobInvocationHogFlow
        return service.buildHogFunctionInvocation(invocation, createHogFunction({ team_id: 1 }), {
            event: {} as any,
        } as any)
    }

    it('reports only that a transactional push could not be rendered, so its variables stay out of the logs', async () => {
        await expect(build({ transactionalPush: true })).rejects.toThrow(
            new Error('The push notification could not be rendered')
        )
    })

    it('keeps the render error of any other run', async () => {
        await expect(build({})).rejects.toThrow(renderError)
    })
})
