import { MOCK_DEFAULT_USER, MOCK_TEAM_ID } from 'lib/api.mock'

import '@testing-library/jest-dom'

import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { Provider } from 'kea'

import { initKeaTests } from '~/test/init'

import type { SavedViewTable } from './facets'
import { SAVED_VIEWS_MAX } from './savedViewsLogic'
import { SavedViewTabs } from './SavedViewTabs'

jest.mock('posthog-js')

const { ToastContainer, toast } = jest.requireActual('react-toastify')

const storageKey = (table: SavedViewTable = 'messages', teamId: number = MOCK_TEAM_ID): string =>
    `posthog:messaging:saved-views:v1:${MOCK_DEFAULT_USER.uuid}:${teamId}:${table}`

function store(payload: unknown, key: string = storageKey()): void {
    window.localStorage.setItem(key, typeof payload === 'string' ? payload : JSON.stringify(payload))
}

function storedViews(key: string = storageKey()): { id: string; name: string; query: string }[] {
    return JSON.parse(window.localStorage.getItem(key) ?? '{"views":[]}').views
}

/** Every view in storage, whatever key holds it. */
function everyStoredView(): { id: string; name: string; query: string }[] {
    return Object.keys(window.localStorage).flatMap((key) => {
        try {
            return JSON.parse(window.localStorage.getItem(key) ?? '').views ?? []
        } catch {
            return []
        }
    })
}

function everythingStored(): string {
    return Object.keys(window.localStorage)
        .map((key) => window.localStorage.getItem(key))
        .join('\n')
}

/** Web Locks with one queue per lock name. Each queue grants its first request only when the test releases that name. */
function heldLocks(): { names: string[]; release: (name: string) => void } {
    const names: string[] = []
    const tails = new Map<string, Promise<unknown>>()
    const gates = new Map<string, () => void>()
    Object.defineProperty(navigator, 'locks', {
        configurable: true,
        value: {
            request: (name: string, callback: () => unknown): Promise<unknown> => {
                if (!tails.has(name)) {
                    tails.set(name, new Promise<void>((resolve) => gates.set(name, resolve)))
                }
                names.push(name)
                const run = (tails.get(name) as Promise<unknown>).then(callback)
                tails.set(
                    name,
                    run.catch(() => null)
                )
                return run
            },
        },
    })
    return { names, release: (name) => gates.get(name)?.() }
}

function views(count: number): { id: string; name: string; query: string }[] {
    return Array.from({ length: count }, (_, index) => ({ id: `v${index}`, name: `View ${index}`, query: '' }))
}

function renderTabs(table: SavedViewTable = 'messages', query: string = ''): jest.Mock {
    const onSelect = jest.fn()
    render(
        <Provider>
            <SavedViewTabs
                table={table}
                builtIns={[{ id: 'all', name: 'All' }]}
                activeViewId="all"
                query={query}
                onSelect={onSelect}
            />
            <ToastContainer />
        </Provider>
    )
    return onSelect
}

function savedTabNames(table: SavedViewTable = 'messages'): (string | null)[] {
    return [...document.querySelectorAll(`[data-attr="messaging-hub-${table}-view-saved"]`)].map(
        (tab) => tab.textContent
    )
}

async function saveViewNamed(name: string, table: SavedViewTable = 'messages'): Promise<void> {
    fireEvent.click(document.querySelector(`[data-attr="messaging-hub-${table}-view-save"]`) as HTMLElement)
    fireEvent.change(await screen.findByPlaceholderText('Name this view'), { target: { value: name } })
    fireEvent.click(screen.getByText('Submit'))
}

describe('savedViewsLogic', () => {
    beforeEach(() => {
        window.localStorage.clear()
        initKeaTests()
    })

    afterEach(() => {
        cleanup()
        toast.dismiss()
        delete (navigator as { locks?: unknown }).locks
    })

    it.each<[string, unknown]>([
        ['a different version', { version: 2, views: [{ id: 'a', name: 'A', query: 'tag:x' }] }],
        ['views that are not a list', { version: 1, views: 'nope' }],
        ['broken JSON', '{'],
    ])('shows no saved view from %s', (_, payload) => {
        store(payload)
        renderTabs()

        expect(savedTabNames()).toEqual([])
    })

    it('drops malformed and duplicate views, and selects a view with its normalized query', () => {
        store({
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
        const onSelect = renderTabs()

        fireEvent.click(screen.getByText('Paused'))

        expect([savedTabNames(), onSelect.mock.calls[0]]).toEqual([
            ['Paused'],
            ['good', { id: 'good', name: 'Paused', query: 'status:paused colour:red' }],
        ])
    })

    it('shows only the filters of a stored activity view, and drops one that is only search words', () => {
        store(
            {
                version: 1,
                views: [
                    { id: 'person', name: 'Person', query: 'status:failed someone@example.com' },
                    { id: 'address', name: 'Address', query: 'someone@example.com' },
                    { id: 'lookalike', name: 'Lookalike', query: 'message:someone@example.com' },
                ],
            },
            storageKey('activity')
        )
        const onSelect = renderTabs('activity')

        fireEvent.click(screen.getByText('Person'))

        expect([savedTabNames('activity'), onSelect.mock.calls[0][1]]).toEqual([
            ['Person'],
            { id: 'person', name: 'Person', query: 'status:failed' },
        ])
    })

    it('keeps at most the saved view limit and turns off saving at it', () => {
        store({ version: 1, views: views(SAVED_VIEWS_MAX + 3) })
        renderTabs('messages', 'status:paused')

        expect([
            screen.getByText(/^More \(/).textContent,
            screen.getByText('Save view').closest('button')?.getAttribute('aria-disabled'),
        ]).toEqual([`More (${SAVED_VIEWS_MAX - 4})`, 'true'])
    })

    it.each<[SavedViewTable, string, string, string]>([
        [
            'messages',
            'channel:Push owner:someone@example.com tag:launch welcome someone@example.com',
            'channel:push tag:launch welcome',
            "Saved the view. Email addresses and owners that don't match a teammate aren't saved.",
        ],
        [
            'activity',
            'status:bounced someone@example.com',
            'status:bounced',
            "Saved the filters. Search words aren't saved, so this view doesn't keep them.",
        ],
    ])('saves a %s view without addresses and says what it left out', async (table, query, saved, notice) => {
        renderTabs(table, query)

        await saveViewNamed('  Launch  ', table)

        expect(await screen.findByText(notice)).toBeInTheDocument()
        expect([
            savedTabNames(table),
            everyStoredView().map(({ name, query }) => ({ name, query })),
            everythingStored().includes('@'),
        ]).toEqual([['Launch'], [{ name: 'Launch', query: saved }], false])
    })

    it('keeps both views when two saves of one table wait on its lock at once', async () => {
        const locks = heldLocks()
        renderTabs('messages', 'status:paused')

        await saveViewNamed('First')
        await waitFor(() => expect(screen.queryByPlaceholderText('Name this view')).not.toBeInTheDocument())
        await saveViewNamed('Second')
        await waitFor(() => expect(screen.queryByPlaceholderText('Name this view')).not.toBeInTheDocument())
        locks.release(locks.names[0])

        await waitFor(() => expect(savedTabNames()).toEqual(['First', 'Second']))
        expect([new Set(locks.names).size, everyStoredView().map((view) => view.name)]).toEqual([
            1,
            ['First', 'Second'],
        ])
    })

    it("saves a table's view while another table's lock is still held", async () => {
        const locks = heldLocks()
        renderTabs('messages', 'status:paused')
        renderTabs('activity', 'status:bounced')
        await saveViewNamed('Paused', 'messages')
        await waitFor(() => expect(screen.queryByPlaceholderText('Name this view')).not.toBeInTheDocument())
        await saveViewNamed('Bounced', 'activity')
        await waitFor(() => expect(locks.names).toHaveLength(2))

        locks.release(locks.names[1])

        await waitFor(() => expect(savedTabNames('activity')).toEqual(['Bounced']))
        expect(savedTabNames('messages')).toEqual([])
    })

    it('keeps a view another tab saved while this tab saves its own', async () => {
        renderTabs('messages', 'status:paused')
        store({ version: 1, views: [{ id: 'other-tab', name: 'Other tab', query: 'channel:email' }] })

        await saveViewNamed('Paused')

        await waitFor(() => expect(savedTabNames()).toEqual(['Other tab', 'Paused']))
        expect(storedViews().map((view) => view.name)).toEqual(['Other tab', 'Paused'])
    })

    it('saves nothing when another tab already filled the saved view limit', async () => {
        store({ version: 1, views: views(SAVED_VIEWS_MAX - 1) })
        renderTabs('messages', 'status:paused')
        store({ version: 1, views: views(SAVED_VIEWS_MAX) })

        await saveViewNamed('One too many')

        await waitFor(() => expect(screen.queryByPlaceholderText('Name this view')).not.toBeInTheDocument())
        expect(storedViews().map((view) => view.name)).toEqual(views(SAVED_VIEWS_MAX).map((view) => view.name))
    })

    it('shows the views another tab writes, and none after it clears storage', async () => {
        renderTabs()
        store({ version: 1, views: [{ id: 'other-tab', name: 'Other tab', query: '' }] })

        act(() => {
            window.dispatchEvent(new StorageEvent('storage', { key: storageKey() }))
        })
        const afterWrite = savedTabNames()
        window.localStorage.clear()
        act(() => {
            window.dispatchEvent(new StorageEvent('storage', { key: null }))
        })

        expect([afterWrite, savedTabNames()]).toEqual([['Other tab'], []])
    })

    it('hides views stored under another project', () => {
        store(
            { version: 1, views: [{ id: 'other', name: 'Other project', query: '' }] },
            storageKey('messages', MOCK_TEAM_ID + 1)
        )
        renderTabs()

        expect(savedTabNames()).toEqual([])
    })
})
