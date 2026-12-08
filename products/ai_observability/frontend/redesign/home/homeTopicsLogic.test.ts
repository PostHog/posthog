import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { urls } from 'scenes/urls'

import { resumeKeaLoadersErrors, silenceKeaLoadersErrors } from '~/initKea'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { shellScopeLogic } from '../shell/shellScopeLogic'
import { LATEST_CLUSTER_RUN } from './homeFixtures'
import { homeTopicsLogic } from './homeTopicsLogic'

const LATEST_URL = '/api/projects/:team_id/ai_observability/cluster_runs/latest/'

describe('homeTopicsLogic', () => {
    let reads: number
    let answer: [number, unknown]
    let logic: ReturnType<typeof homeTopicsLogic.build>

    beforeEach(() => {
        reads = 0
        answer = [200, LATEST_CLUSTER_RUN]
        useMocks({
            get: {
                [LATEST_URL]: () => {
                    reads += 1
                    return answer
                },
            },
        })
        initKeaTests()
        router.actions.push(urls.aiObservabilityDashboard())
        logic = homeTopicsLogic()
    })

    afterEach(() => {
        logic.unmount()
        resumeKeaLoadersErrors()
    })

    it('reads once on mount and not on a range change', async () => {
        shellScopeLogic.mount()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.latest).toEqual(LATEST_CLUSTER_RUN)

        shellScopeLogic.actions.setDateRange('-7d', null)
        shellScopeLogic.actions.setFilterTestAccounts(true)
        await expectLogic(logic).toFinishAllListeners()

        expect(reads).toBe(1)
    })

    it.each([
        { status: 403, failure: 'forbidden' },
        { status: 500, failure: 'error' },
    ])('a $status sets failure $failure', async ({ status, failure }) => {
        silenceKeaLoadersErrors()
        answer = [status, { detail: 'nope' }]
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values).toMatchObject({ failure, latest: null })
    })

    it('a retry clears the failure and installs the run', async () => {
        silenceKeaLoadersErrors()
        answer = [500, { detail: 'nope' }]
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        answer = [200, LATEST_CLUSTER_RUN]
        logic.actions.loadLatestClusterRun()
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values).toMatchObject({ failure: null, latest: LATEST_CLUSTER_RUN })
    })
})
