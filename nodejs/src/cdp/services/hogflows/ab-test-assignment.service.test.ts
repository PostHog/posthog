import { mockInternalFetch } from '~/tests/helpers/mocks/request.mock'

import { PostgresRouter, PostgresUse } from '~/common/utils/db/postgres'
import { FetchResponse } from '~/common/utils/request'

import { ABTestAssignmentService } from './ab-test-assignment.service'

describe('ABTestAssignmentService', () => {
    const flagRow = { id: 7, team_id: 1, key: 'workflow-ab', api_token: 'phc_test' }
    const postgres = { query: jest.fn() } as unknown as PostgresRouter
    const flagIs = (cached: boolean, fresh: boolean) =>
        // A lagging replica still answers with the cached state; only the primary has the fresh one.
        (postgres.query as jest.Mock).mockImplementation((use, _sql, _params, name) =>
            Promise.resolve({
                rows:
                    name === 'fetchABTestExperimentFlags'
                        ? [{ ...flagRow, active: cached }]
                        : [{ active: use === PostgresUse.COMMON_WRITE ? fresh : cached }],
            })
        )

    const answer = (body: unknown) =>
        mockInternalFetch.mockResolvedValueOnce({
            status: 200,
            headers: {},
            json: () => Promise.resolve(body),
            text: () => Promise.resolve(JSON.stringify(body)),
            dump: () => Promise.resolve(),
        } as FetchResponse)

    it.each([
        [
            'a failed evaluation',
            true,
            true,
            { flags: { 'workflow-ab': { variant: null, failed: true } } },
            'could not evaluate workflow-ab',
        ],
        [
            'an error computing flags',
            true,
            true,
            { errorsWhileComputingFlags: true, flags: {} },
            'could not evaluate workflow-ab',
        ],
        [
            'an active flag the answer leaves out',
            true,
            true,
            { errorsWhileComputingFlags: false, flags: {} },
            'left out workflow-ab',
        ],
        [
            'a missing flag that is active again after a stale inactive cache',
            false,
            true,
            { flags: {} },
            'left out workflow-ab',
        ],
        [
            'a quota-limited answer',
            false,
            false,
            { quotaLimited: ['feature_flags'], flags: {} },
            'could not evaluate workflow-ab',
        ],
    ])('throws on %s so the step retries', async (_name, cached, fresh, body, error) => {
        flagIs(cached, fresh)
        answer(body)

        await expect(new ABTestAssignmentService(postgres, 'http://flags').assign(1, 7, 'person')).rejects.toThrow(
            error
        )
    })

    it.each([
        [
            'the variant the flags service evaluated',
            true,
            true,
            { flags: { 'workflow-ab': { variant: 'test' } } },
            'test',
        ],
        [
            'the variant when another flag in the project failed',
            true,
            true,
            { errorsWhileComputingFlags: true, flags: { 'workflow-ab': { variant: 'test' } } },
            'test',
        ],
        ['no variant for a paused experiment', false, false, { flags: {} }, null],
        ['no variant for an experiment paused after the cache read', true, false, { flags: {} }, null],
        [
            'the evaluated variant when the cached flag is stale and inactive',
            false,
            true,
            { flags: { 'workflow-ab': { variant: 'test' } } },
            'test',
        ],
    ])('returns %s', async (_name, cached, fresh, body, variant) => {
        flagIs(cached, fresh)
        answer(body)

        await expect(new ABTestAssignmentService(postgres, 'http://flags').assign(1, 7, 'person')).resolves.toEqual({
            flagKey: 'workflow-ab',
            variant,
        })
    })
})
