import { ApiError, NetworkError } from 'lib/api-error'

import { testRunFailureMessage } from './testRunFailure'

describe('testRunFailureMessage', () => {
    it.each([
        [
            'a validation error shows its detail',
            new ApiError('ignored', 400, undefined, { type: 'validation_error', detail: 'Add a notification title.' }),
            'Error testing workflow: Add a notification title.',
        ],
        [
            'an executor error shows its message',
            new ApiError('ignored', 404, undefined, { status: 'error', message: 'Hog flow not found' }),
            'Error testing workflow: Hog flow not found',
        ],
        [
            'a crashed executor run shows its list of messages',
            new ApiError('ignored', 500, undefined, { status: 'error', message: ['Function timed out'] }),
            'Error testing workflow: Function timed out',
        ],
        [
            'a client-side throw wrapped by the api client does not show its developer text',
            new ApiError('ignored', undefined, undefined, new Error('fetcher exploded')),
            'Error testing workflow. Run the test again.',
        ],
        [
            'a response with no body falls back to the generic message',
            new ApiError('Non-OK response [POST /api/x] (status 502: Bad Gateway)', 502, undefined, null),
            'Error testing workflow. Run the test again.',
        ],
        [
            'a dropped connection reads as a connection problem',
            new NetworkError('network'),
            "Couldn't reach PostHog, so we can't tell whether the test ran. Check your connection before you run it again.",
        ],
        [
            'a raw browser fetch failure reads as a connection problem',
            new TypeError('Failed to fetch'),
            "Couldn't reach PostHog, so we can't tell whether the test ran. Check your connection before you run it again.",
        ],
        [
            'a bug of ours does not show its developer text',
            new TypeError("Cannot read properties of undefined (reading 'id')"),
            'Error testing workflow. Run the test again.',
        ],
    ])('%s', (_, error, expected) => {
        expect(testRunFailureMessage(error)).toBe(expected)
    })
})
