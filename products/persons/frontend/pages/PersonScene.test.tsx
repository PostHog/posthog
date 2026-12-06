import { MOCK_TEAM_ID } from 'lib/api.mock'

import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { BindLogic, Provider } from 'kea'
import { router } from 'kea-router'

import { recordRequests, useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { PersonType } from '~/types'

import { personsLogic } from '../logics/personsLogic'
import { PersonScene, scene } from './PersonScene'

const PERSON: PersonType = {
    id: 'person-1',
    uuid: 'uuid-1',
    name: 'Alice',
    distinct_ids: ['alice@example.com', 'alice-device'],
    properties: { email: 'alice@example.com', plan: 'pro' },
    is_identified: true,
    created_at: '2024-01-01T00:00:00Z',
}

describe('PersonScene', () => {
    // A distinct ID with a stray `%` (e.g. `50%off`) makes decodeURIComponent throw
    // `URIError: URI malformed`; paramsToProps must fall back to the raw id so the
    // scene still renders instead of hard-crashing.
    it.each<[string, string]>([
        ['50%25off', '50%off'], // valid encoding is decoded
        ['50%off', '50%off'], // malformed `%` falls back to the raw id
        ['foo bar', 'foo bar'], // whitespace passes through untouched
    ])('paramsToProps turns raw id %s into urlId %s without throwing', (rawUrlId, expected) => {
        expect(scene.paramsToProps?.({ params: { _: rawUrlId }, searchParams: {}, hashParams: {} })).toEqual({
            syncWithUrl: true,
            urlId: expected,
        })
    })

    describe('person forms', () => {
        afterEach(() => {
            cleanup()
        })

        beforeEach(() => {
            useMocks({ get: { '/api/environments/:team_id/persons/': { results: [PERSON] } } })
            initKeaTests()
        })

        async function renderPerson(): Promise<void> {
            router.actions.push(`/person/${encodeURIComponent(PERSON.distinct_ids[0])}#activeTab=properties`)
            const props = { syncWithUrl: true, urlId: PERSON.distinct_ids[0] }
            render(
                <Provider>
                    <BindLogic logic={personsLogic} props={props}>
                        <PersonScene />
                    </BindLogic>
                </Provider>
            )
            await waitFor(() => expect(document.querySelector('[data-attr="persons-tabs"]')).toBeInTheDocument())
        }

        it('adds a person property through the new property modal', async () => {
            const update = recordRequests()
            useMocks({ post: { '/api/projects/:team_id/persons/:id/update_property/': update.handler } })
            await renderPerson()

            fireEvent.click(await waitFor(() => document.querySelector('[data-attr="add-prop-button"]')!))
            fireEvent.change(document.querySelector('#propertyKey')!, { target: { value: 'company' } })
            fireEvent.change(document.querySelector('#propertyValue')!, { target: { value: 'Hedgebox' } })
            fireEvent.click(within(screen.getByText('Add new property').closest('.LemonModal')!).getByText('Save'))

            await waitFor(() =>
                expect(update.requests).toEqual([
                    {
                        method: 'POST',
                        path: `/api/projects/${MOCK_TEAM_ID}/persons/${PERSON.id}/update_property/`,
                        body: { key: 'company', value: 'Hedgebox' },
                    },
                ])
            )
        })

        it('deletes a person property after confirmation', async () => {
            const deletion = recordRequests()
            useMocks({ post: { '/api/projects/:team_id/persons/:id/delete_property/': deletion.handler } })
            await renderPerson()

            const planRow = (await screen.findByText('plan')).closest('tr')!
            fireEvent.click(planRow.querySelector('[data-attr="delete-prop-button"]')!)
            const dialog = (await screen.findByText(/Are you sure you want to delete property/)).closest('.LemonModal')!
            fireEvent.click(within(dialog as HTMLElement).getByText('Delete'))

            await waitFor(() =>
                expect(deletion.requests).toEqual([
                    {
                        method: 'POST',
                        path: `/api/projects/${MOCK_TEAM_ID}/persons/${PERSON.id}/delete_property/`,
                        body: { $unset: 'plan' },
                    },
                ])
            )
        })

        it('splits a person with several distinct IDs', async () => {
            const split = recordRequests([201, { success: true }])
            useMocks({ post: { '/api/projects/:team_id/persons/:id/split/': split.handler } })
            await renderPerson()

            fireEvent.click(document.querySelector('[data-attr="merge-person-button"]')!)
            const modal = (await screen.findByText('Split all distinct IDs')).closest<HTMLElement>('.LemonModal')!
            // The title and the submit button share the label, and the button comes last.
            fireEvent.click(within(modal).getAllByText('Split persons').at(-1)!)

            await waitFor(() =>
                expect(split.requests).toEqual([
                    {
                        method: 'POST',
                        path: `/api/projects/${MOCK_TEAM_ID}/persons/${PERSON.id}/split/`,
                        body: {},
                    },
                ])
            )
        })
    })
})
