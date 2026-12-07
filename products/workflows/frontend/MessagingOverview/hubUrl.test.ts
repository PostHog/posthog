import {
    ACTIVITY_PAGE_SIZE,
    DEFAULT_HUB_STATE,
    MAX_OFFSET,
    MESSAGES_PAGE_SIZE,
    canPageForward,
    canonicalSearchParams,
    hubSearchParams,
    hubStateFromSearchParams,
    linkDropsFilters,
    mergeHubStateFromUrl,
} from './hubUrl'

const MESSAGE_ID = '0193a1b2-0000-7000-8000-000000000001'
const ownerId = (index: number): string => `0193a1b2-0000-7000-8000-${String(index).padStart(12, '0')}`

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

    it.each<[string, string, string]>([
        [
            'keeps the type, channel and status filters',
            '-type:broadcast channel:email',
            '-type:broadcast channel:email',
        ],
        ['keeps an owner resolved to an id', `owner:${MESSAGE_ID} status:paused`, `owner:${MESSAGE_ID} status:paused`],
        ['drops an owner typed as an address', 'owner:someone@example.com status:paused', 'status:paused'],
        ['drops tags, which can name customers', 'tag:"acme launch" channel:push', 'channel:push'],
        ['drops search words', 'welcome someone@example.com', ''],
    ])('reads and writes only the Messages filters a link can hold: %s', (_, query, persisted) => {
        expect([
            hubStateFromSearchParams({ mq: query }).messagesQuery,
            hubSearchParams({ ...DEFAULT_HUB_STATE, section: 'messages', messagesQuery: query }).mq ?? '',
        ]).toEqual([persisted, persisted])
    })

    it('cuts a long search at a whole filter and says the link dropped some', () => {
        const query = Array.from({ length: 20 }, (_, index) => `owner:${ownerId(index)}`).join(' ')

        const persisted = hubSearchParams({ ...DEFAULT_HUB_STATE, messagesQuery: query }).mq as string

        expect(persisted.length).toBeLessThanOrEqual(500)
        expect(persisted.split(' ')).toEqual(query.split(' ').slice(0, persisted.split(' ').length))
        expect(linkDropsFilters(query, 'messages')).toBe(true)
        expect(linkDropsFilters('status:paused tag:launch', 'messages')).toBe(false)
    })

    it('keeps the typed search in memory while the URL holds its linkable part', () => {
        const current = { ...DEFAULT_HUB_STATE, messagesQuery: 'status:paused tag:launch welcome' }

        expect(mergeHubStateFromUrl(hubStateFromSearchParams({ mq: 'status:paused' }), current).messagesQuery).toBe(
            'status:paused tag:launch welcome'
        )
        expect(mergeHubStateFromUrl(hubStateFromSearchParams({ mq: 'status:failed' }), current).messagesQuery).toBe(
            'status:failed'
        )
    })

    it.each<[string, Record<string, unknown>, Record<string, unknown> | null]>([
        ['a link with only linkable filters', { section: 'messages', mq: 'status:paused' }, null],
        [
            'a link with an address in the search',
            { section: 'messages', mq: 'tag:launch status:paused', aq: 'someone@example.com' },
            { section: 'messages', mq: 'status:paused', aq: undefined },
        ],
    ])('canonicalizes %s', (_, params, expected) => {
        expect(canonicalSearchParams(params)).toEqual(expected)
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
