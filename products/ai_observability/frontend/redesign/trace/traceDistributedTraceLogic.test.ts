import { expectLogic } from 'kea-test-utils'

import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { StepDistributedTraceLinkApi } from '../../generated/api.schemas'
import { decodeIdSegment, makeTraceResource } from './testFixtures'
import { traceDistributedTraceLogic } from './traceDistributedTraceLogic'
import { traceViewLogic } from './traceViewLogic'

const TRACE_URL = '/api/projects/:team_id/ai_observability/traces/:id/'
const EVALUATIONS_URL = '/api/projects/:team_id/ai_observability/traces/:id/evaluations/'
const DISTRIBUTED_TRACES_URL = '/api/projects/:team_id/ai_observability/traces/:id/distributed_traces/'
const OTEL_ID = '4bf92f3577b34da6a3ce929d0e0e4736'
const STEP_LINK: StepDistributedTraceLinkApi = {
    nodeId: 'gen-2',
    traceId: '5f2c8e1a9b3d4c7e8f0a1b2c3d4e5f60',
    spanId: '00f067aa0ba902b7',
}
const CREATED_AT = makeTraceResource().createdAt

describe('traceDistributedTraceLogic', () => {
    let requests: { traceId: string; timestampHint: string | null }[]
    let distributedTracesStatus: number

    async function mountedLogic(): Promise<ReturnType<typeof traceDistributedTraceLogic.build>> {
        const props = { traceId: 'trace-1', timestampHint: null }
        const logic = traceDistributedTraceLogic(props)
        logic.mount()
        await expectLogic(traceViewLogic(props)).toDispatchActions(['loadTraceSuccess'])
        await expectLogic(logic).toFinishAllListeners()
        return logic
    }

    beforeEach(() => {
        requests = []
        distributedTracesStatus = 200
        useMocks({
            get: {
                [TRACE_URL]: () => [200, makeTraceResource()],
                [EVALUATIONS_URL]: () => [200, { results: [] }],
                [DISTRIBUTED_TRACES_URL]: ({ request, params }) => {
                    requests.push({
                        traceId: decodeIdSegment(String(params.id)),
                        timestampHint: new URL(request.url).searchParams.get('timestamp_hint'),
                    })
                    return distributedTracesStatus === 200
                        ? [200, { trace: { traceId: OTEL_ID }, steps: [STEP_LINK] }]
                        : [distributedTracesStatus, { detail: 'nope' }]
                },
            },
        })
        initKeaTests()
    })

    afterEach(() => {
        jest.restoreAllMocks()
    })

    it('loads links with the trace time and indexes steps by node id', async () => {
        const logic = await mountedLogic()

        expect(requests).toEqual([{ traceId: 'trace-1', timestampHint: CREATED_AT }])
        expect(logic.values.traceLink).toEqual({ traceId: OTEL_ID })
        expect(logic.values.stepLinks.get('gen-2')).toEqual(STEP_LINK)
    })

    it('shows no links and no toast when the read fails', async () => {
        const toast = jest.spyOn(lemonToast, 'error')
        distributedTracesStatus = 500

        const logic = await mountedLogic()

        expect(requests).toHaveLength(1)
        expect(logic.values.traceLink).toBeNull()
        expect(logic.values.stepLinks.size).toBe(0)
        expect(toast).not.toHaveBeenCalled()
    })
})
