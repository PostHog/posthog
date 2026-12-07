import { MOCK_DEFAULT_USER, MOCK_TEAM_ID } from 'lib/api.mock'

import { expectLogic } from 'kea-test-utils'

import { initKeaTests } from '~/test/init'

import { SAVED_VIEWS_MAX, readSavedViews, savedViewsLogic, savedViewsStorageKey } from './savedViewsLogic'

const MESSAGES_KEY = savedViewsStorageKey(MOCK_DEFAULT_USER.uuid, MOCK_TEAM_ID, 'messages')

function store(key: string, payload: unknown): void {
    window.localStorage.setItem(key, JSON.stringify(payload))
}

describe('savedViewsLogic', () => {
    beforeEach(() => {
        window.localStorage.clear()
    })

    it.each<[string, unknown]>([
        ['a different version', { version: 2, views: [{ id: 'a', name: 'A', query: 'tag:x' }] }],
        ['views that are not a list', { version: 1, views: 'nope' }],
        ['broken JSON', '{'],
    ])('reads nothing from %s', (_, payload) => {
        window.localStorage.setItem(MESSAGES_KEY, typeof payload === 'string' ? payload : JSON.stringify(payload))

        expect(readSavedViews(MESSAGES_KEY, 'messages')).toEqual([])
    })

    it('drops malformed and duplicate views and normalizes stored queries', () => {
        store(MESSAGES_KEY, {
            version: 1,
            views: [
                { id: 'good', name: '  Paused  ', query: 'is:paused colour:red' },
                { id: 'good', name: 'Duplicate', query: '' },
                { id: 'bad id!', name: 'Bad id', query: '' },
                { id: 'blank', name: '   ', query: '' },
                { id: 'no-query', name: 'No query' },
                'not a view',
            ],
        })

        expect(readSavedViews(MESSAGES_KEY, 'messages')).toEqual([
            { id: 'good', name: 'Paused', query: 'status:paused colour:red' },
        ])
    })

    it('reads only the filters of a stored activity view, and drops one that is only search words', () => {
        const key = savedViewsStorageKey(MOCK_DEFAULT_USER.uuid, MOCK_TEAM_ID, 'activity')
        store(key, {
            version: 1,
            views: [
                { id: 'person', name: 'Person', query: 'status:failed someone@example.com' },
                { id: 'address', name: 'Address', query: 'someone@example.com' },
                { id: 'lookalike', name: 'Lookalike', query: 'message:someone@example.com' },
            ],
        })

        expect(readSavedViews(key, 'activity')).toEqual([{ id: 'person', name: 'Person', query: 'status:failed' }])
    })

    it('keeps at most the saved view limit', () => {
        store(MESSAGES_KEY, {
            version: 1,
            views: Array.from({ length: SAVED_VIEWS_MAX + 3 }, (_, index) => ({
                id: `v${index}`,
                name: `View ${index}`,
                query: '',
            })),
        })

        expect(readSavedViews(MESSAGES_KEY, 'messages')).toHaveLength(SAVED_VIEWS_MAX)
    })

    it('saves a view for this person and project, and a fresh mount reads it back', async () => {
        initKeaTests()
        const logic = savedViewsLogic({ table: 'messages' })
        logic.mount()

        await expectLogic(logic, () => logic.actions.saveView('  Push only ', 'channel:Push')).toFinishAllListeners()
        logic.unmount()
        const remounted = savedViewsLogic({ table: 'messages' })
        remounted.mount()

        expect(remounted.values.views).toEqual([expect.objectContaining({ name: 'Push only', query: 'channel:push' })])
        remounted.unmount()
    })

    it.each<[string, string, string | null]>([
        ['saves the filters without the search words', 'status:bounced someone@example.com', 'status:bounced'],
        ['saves nothing when only search words remain', 'someone@example.com', null],
    ])('for an activity view, %s', async (_, query, saved) => {
        initKeaTests()
        const logic = savedViewsLogic({ table: 'activity' })
        logic.mount()

        await expectLogic(logic, () => logic.actions.saveView('Someone', query)).toFinishAllListeners()
        const stored =
            window.localStorage.getItem(savedViewsStorageKey(MOCK_DEFAULT_USER.uuid, MOCK_TEAM_ID, 'activity')) ?? ''

        expect([logic.values.views.map((view) => view.query), stored.includes('example.com')]).toEqual([
            saved === null ? [] : [saved],
            false,
        ])
        logic.unmount()
    })

    it('hides views stored under another project', async () => {
        store(savedViewsStorageKey(MOCK_DEFAULT_USER.uuid, MOCK_TEAM_ID + 1, 'messages'), {
            version: 1,
            views: [{ id: 'other', name: 'Other project', query: '' }],
        })
        initKeaTests()
        const logic = savedViewsLogic({ table: 'messages' })
        logic.mount()

        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.views).toEqual([])
        logic.unmount()
    })
})
