import { mockInternalFetch } from '~/tests/helpers/mocks/request.mock'

import { PostgresRouter } from '~/common/utils/db/postgres'
import { FetchResponse } from '~/common/utils/request'

import { ABTestAssignmentService } from './ab-test-assignment.service'

describe('ABTestAssignmentService', () => {
    const flagRow = { id: 7, team_id: 1, key: 'workflow-ab', api_token: 'phc_test', active: true }
    const postgres = { query: jest.fn(() => Promise.resolve({ rows: [flagRow] })) } as unknown as PostgresRouter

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
            { flags: { 'workflow-ab': { variant: null, failed: true } } },
            'could not evaluate workflow-ab',
        ],
        ['an error computing flags', { errorsWhileComputingFlags: true, flags: {} }, 'could not evaluate workflow-ab'],
        [
            'an active flag the answer leaves out',
            { errorsWhileComputingFlags: false, flags: {} },
            'left out workflow-ab',
        ],
    ])('throws on %s so the step retries', async (_name, body, error) => {
        answer(body)

        await expect(new ABTestAssignmentService(postgres, 'http://flags').assign(1, 7, 'person')).rejects.toThrow(
            error
        )
    })

    it('returns no variant for a paused experiment without asking the flags service', async () => {
        ;(postgres.query as jest.Mock).mockResolvedValueOnce({ rows: [{ ...flagRow, active: false }] })

        await expect(new ABTestAssignmentService(postgres, 'http://flags').assign(1, 7, 'person')).resolves.toEqual({
            flagKey: 'workflow-ab',
            variant: null,
        })
        expect(mockInternalFetch).not.toHaveBeenCalled()
    })

    it.each([
        ['the variant the flags service evaluated', { flags: { 'workflow-ab': { variant: 'test' } } }, 'test'],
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
