import { expectLogic } from 'kea-test-utils'

import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { makeTraceResource } from './testFixtures'
import { traceDistributedTraceLogic } from './traceDistributedTraceLogic'
import { traceViewLogic } from './traceViewLogic'

const OTEL_ID = '4bf92f3577b34da6a3ce929d0e0e4736'
const GATEWAY_ID = '4bf92f35-77b3-4da6-a3ce-929d0e0e4736'
const STEP_ID = '5f2c8e1a9b3d4c7e8f0a1b2c3d4e5f60'

describe('traceDistributedTraceLogic', () => {
    let requestedIds: string[]
    let storedIds: Record<string, string>
    let failRead: boolean

    async function mountedLogic(): Promise<ReturnType<typeof traceDistributedTraceLogic.build>> {
        const props = { traceId: GATEWAY_ID, timestampHint: null }
        const logic = traceDistributedTraceLogic(props)
        logic.mount()
        await expectLogic(traceViewLogic(props)).toFinishAllListeners()
        await expectLogic(logic).toFinishAllListeners()
        return logic
    }

    beforeEach(() => {
        requestedIds = []
        storedIds = {}
        failRead = false
        useMocks({
            get: {
                '/api/projects/:team_id/ai_observability/traces/:id/': () => [
                    200,
                    makeTraceResource({ id: GATEWAY_ID, distributedTraceIds: [STEP_ID] }),
                ],
                '/api/projects/:team_id/ai_observability/traces/:id/evaluations/': () => [200, { results: [] }],
                '/api/projects/:team_id/tracing/spans/stored_trace/': ({ request }) => {
                    const traceId = String(new URL(request.url).searchParams.get('trace_id'))
                    requestedIds.push(traceId)
                    return failRead ? [500, { detail: 'nope' }] : [200, { traceId: storedIds[traceId] ?? null }]
                },
            },
        })
        initKeaTests()
    })

    afterEach(() => {
        jest.restoreAllMocks()
    })

    it.each([
        ['the AI trace first when both hold spans', { [GATEWAY_ID]: OTEL_ID, [STEP_ID]: STEP_ID }, false, OTEL_ID],
        ["a step's trace when the AI trace holds none", { [STEP_ID]: STEP_ID }, false, STEP_ID],
        ['no trace when Tracing holds none', {}, false, null],
        ['no trace when the read fails', { [STEP_ID]: STEP_ID }, true, null],
    ])('links %s', async (_description, stored, fails, expected) => {
        const toast = jest.spyOn(lemonToast, 'error')
        storedIds = stored
        failRead = fails

        const logic = await mountedLogic()

        expect(requestedIds).toEqual([GATEWAY_ID, STEP_ID])
        expect(logic.values.distributedTraceId).toEqual(expected)
        expect(logic.values.storedTraceIdSet.has(STEP_ID)).toBe(!fails && STEP_ID in stored)
        expect(toast).not.toHaveBeenCalled()
    })
})
