import {
    ACTIVITY_PAGE_SIZE,
    DEFAULT_HUB_STATE,
    MAX_OFFSET,
    MESSAGES_PAGE_SIZE,
    canPageForward,
    hubSearchParams,
    hubStateFromSearchParams,
} from './hubUrl'

const MESSAGE_ID = '0193a1b2-0000-7000-8000-000000000001'

describe('hubUrl', () => {
    it.each<[string, string, string]>([
        ['keeps the structured filters', 'status:failed clicked:yes', 'status:failed clicked:yes'],
        ['drops search words such as an address', 'status:bounced someone@example.com', 'status:bounced'],
        ['drops a message filter that is not an id', 'message:someone@example.com', ''],
        ['keeps a message filter that is an id', `message:${MESSAGE_ID}`, `message:${MESSAGE_ID}`],
    ])('reads and writes only the Activity filters a link can hold: %s', (_, query, persisted) => {
        expect([
            hubStateFromSearchParams({ aq: query }).activityQuery,
            hubSearchParams({ ...DEFAULT_HUB_STATE, section: 'activity', activityQuery: query }).aq ?? '',
        ]).toEqual([persisted, persisted])
    })

    it.each<[string, unknown, number]>([
        ['the last page start', String(MAX_OFFSET), MAX_OFFSET],
        ['a start past the limit', String(MAX_OFFSET + MESSAGES_PAGE_SIZE), 0],
        ['a start between pages', '30', MESSAGES_PAGE_SIZE],
        ['a negative start', '-25', 0],
    ])('bounds the page start from the URL: %s', (_, start, expected) => {
        expect(hubStateFromSearchParams({ ms: start }).messagesStart).toBe(expected)
    })

    it('stops paging forward at the offset limit', () => {
        const lastStart = Math.floor(MAX_OFFSET / ACTIVITY_PAGE_SIZE) * ACTIVITY_PAGE_SIZE

        expect([
            canPageForward(lastStart - ACTIVITY_PAGE_SIZE, ACTIVITY_PAGE_SIZE),
            canPageForward(lastStart, ACTIVITY_PAGE_SIZE),
        ]).toEqual([true, false])
    })
})
