import { mockInternalFetch } from '~/tests/helpers/mocks/request.mock'

import { PostgresRouter } from '~/common/utils/db/postgres'
import { FetchResponse } from '~/common/utils/request'

import { ABTestAssignmentService } from './ab-test-assignment.service'

describe('ABTestAssignmentService', () => {
    const postgres = {
        query: jest.fn(() =>
            Promise.resolve({ rows: [{ id: 7, team_id: 1, key: 'workflow-ab', api_token: 'phc_test' }] })
        ),
    } as unknown as PostgresRouter

    const answer = (body: unknown) =>
        mockInternalFetch.mockResolvedValueOnce({
            status: 200,
            headers: {},
            json: () => Promise.resolve(body),
            text: () => Promise.resolve(JSON.stringify(body)),
            dump: () => Promise.resolve(),
        } as FetchResponse)

    it.each([
        ['a failed evaluation', { flags: { 'workflow-ab': { variant: null, failed: true } } }],
        ['an error computing flags', { errorsWhileComputingFlags: true, flags: {} }],
    ])('throws on %s so the step retries', async (_name, body) => {
        answer(body)

        await expect(new ABTestAssignmentService(postgres, 'http://flags').assign(1, 7, 'person')).rejects.toThrow(
            'could not evaluate workflow-ab'
        )
    })

    it.each([
        ['the variant the flags service evaluated', { flags: { 'workflow-ab': { variant: 'test' } } }, 'test'],
        [
            'no variant for a paused experiment, whose inactive flag the answer leaves out',
            { errorsWhileComputingFlags: false, flags: {} },
            null,
        ],
        [
            'the variant when another flag in the project failed',
            { errorsWhileComputingFlags: true, flags: { 'workflow-ab': { variant: 'test' } } },
            'test',
        ],
    ])('returns %s', async (_name, body, variant) => {
        answer(body)

        await expect(new ABTestAssignmentService(postgres, 'http://flags').assign(1, 7, 'person')).resolves.toEqual({
            flagKey: 'workflow-ab',
            variant,
        })
    })
})
