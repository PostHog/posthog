import { mockInternalFetch } from '~/tests/helpers/mocks/request.mock'

import { parseJSON } from '~/common/utils/json-parse'

import { InternalCaptureService } from './internal-capture'

describe('InternalCaptureService', () => {
    beforeEach(() => {
        mockInternalFetch.mockClear()
    })

    it.each([
        ['an analytics event', 'event-name', 'http://capture-analytics:3000/i/v1/analytics/events'],
        ['an $ai_ event', '$ai_generation', 'http://capture-ai:3000/i/v1/ai/events'],
    ])('sends %s to capture v1 with the team token', async (_name, event, url) => {
        const service = new InternalCaptureService({
            CAPTURE_INTERNAL_URL: 'http://capture-analytics:3000/capture',
            CAPTURE_AI_INTERNAL_URL: 'http://capture-ai:3000',
        })

        await service.capture({ team_id: 1, team_token: 'phc_token', event, distinct_id: 'distinct-id' })

        expect(mockInternalFetch).toHaveBeenCalledTimes(1)
        const [calledUrl, options] = mockInternalFetch.mock.calls[0]
        expect(calledUrl).toBe(url)
        expect(options!.headers).toMatchObject({ Authorization: 'Bearer phc_token' })
        expect(parseJSON(options!.body as string)).toMatchObject({
            capture_internal: true,
            batch: [{ event, distinct_id: 'distinct-id' }],
        })
    })
})
