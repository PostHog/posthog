import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { expectLogic } from 'kea-test-utils'
import { HttpResponse } from 'msw'
import { createElement } from 'react'

import api from 'lib/api'
import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'

import { resumeKeaLoadersErrors, silenceKeaLoadersErrors } from '~/initKea'
import { useMocks } from '~/mocks/jest'
import { ActorsQuery, NodeKind } from '~/queries/schema/schema-general'
import { initKeaTests } from '~/test/init'
import { PropertyFilterType, PropertyOperator } from '~/types'

import { renderEmailPreview } from './emailPreview'
import { EmailPreviewPersonBar } from './EmailPreviewPersonBar'
import { emailPreviewPersonLogic } from './emailPreviewPersonLogic'
import { EmailPreviewScopeContext } from './EmailPreviewScopeContext'

const ADA = ['person-ada', { display_name: 'Ada' }, JSON.stringify({ email: 'ada@example.com' })]
const PRO_PLAN = { key: 'plan', type: 'event', value: ['Pro'], operator: 'exact' } as any
const GRACE = { id: 'person-grace', displayName: 'Grace', properties: { email: 'grace@example.com' } }
const QUERY_ROUTE = '/api/environments/:team_id/query/:kind'

describe('emailPreviewPersonLogic', () => {
    let logic: ReturnType<typeof emailPreviewPersonLogic.build>
    let queries: ActorsQuery[]

    function useActorsQueryMock(respond: (query: ActorsQuery) => HttpResponse): void {
        useMocks({
            post: {
                [QUERY_ROUTE]: async ({ request }) => {
                    const { query } = (await request.json()) as { query: ActorsQuery }
                    queries.push(query)
                    return respond(query)
                },
            },
        })
    }

    beforeEach(async () => {
        initKeaTests()
        queries = []
        useActorsQueryMock(() => HttpResponse.json({ results: [ADA] }))
        logic = emailPreviewPersonLogic({ scope: 'test' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadPersonsSuccess'])
    })

    afterEach(() => {
        cleanup()
        logic.unmount()
        jest.restoreAllMocks()
        resumeKeaLoadersErrors()
    })

    it('looks for a default preview person with email in a bounded ID sample', () => {
        expect(queries).toEqual([
            expect.objectContaining({
                kind: NodeKind.ActorsQuery,
                limit: 25,
                properties: [
                    expect.objectContaining({
                        type: PropertyFilterType.Person,
                        key: 'email',
                        operator: PropertyOperator.IsSet,
                    }),
                    {
                        type: PropertyFilterType.HogQL,
                        key: 'id IN (SELECT id FROM raw_persons ORDER BY id ASC LIMIT 10000)',
                    },
                ],
            }),
        ])
        expect(logic.values.previewPerson?.displayName).toBe('Ada')
    })

    it('can select a default person from the opposite end when the first sample is empty', async () => {
        useActorsQueryMock((query) =>
            HttpResponse.json({
                results:
                    Array.isArray(query.properties) &&
                    query.properties.some(
                        (filter) => filter.key === 'id IN (SELECT id FROM raw_persons ORDER BY id DESC LIMIT 10000)'
                    )
                        ? [ADA]
                        : [],
            })
        )

        await expectLogic(logic, () => logic.actions.loadPersons()).toDispatchActions(['loadPersonsSuccess'])
        expect(logic.values.previewPerson?.displayName).toBe('Ada')
    })

    it.each([
        { outcome: 'times out', message: "Couldn't load a person to preview.", timesOut: true },
        { outcome: 'finds no suggestions', message: 'No suggested person.', timesOut: false },
    ])('lets the editor search the full project when the sample $outcome', async ({ message, timesOut }) => {
        silenceKeaLoadersErrors()
        const toast = jest.spyOn(lemonToast, 'error').mockReturnValue('preview-error')
        const timeout = (): HttpResponse => HttpResponse.json({ detail: 'The query timed out.' }, { status: 504 })
        useActorsQueryMock(({ search }) => {
            if (search === 'Sam') {
                return HttpResponse.json({ results: [['person-sam', { display_name: 'Sam' }, '{"plan":"Pro"}']] })
            }
            return search || timesOut ? timeout() : HttpResponse.json({ results: [] })
        })
        render(
            createElement(
                EmailPreviewScopeContext.Provider,
                { value: 'picker-test' },
                createElement(EmailPreviewPersonBar, { templates: [], unresolvedCount: 0 })
            )
        )

        const picker = screen.getByTestId('email-preview-person-picker')
        await waitFor(() => expect(picker).toHaveAttribute('aria-disabled', 'false'))
        expect(picker).toHaveTextContent('Choose a person')
        fireEvent.click(picker)
        const hint = `${message} Search for a person or fill in a custom person.`
        expect(screen.getByText(hint)).toBeVisible()

        const searchbox = screen.getByRole('searchbox')
        fireEvent.change(searchbox, { target: { value: 'Grace' } })
        if (timesOut) {
            expect(emailPreviewPersonLogic({ scope: 'picker-test' }).values.searchResultsLoading).toBe(false)
            fireEvent.click(screen.getByText('Search'))
        }
        expect(await screen.findByText("Couldn't search people. Try searching again.")).toBeVisible()
        fireEvent.change(searchbox, { target: { value: 'Sam' } })
        if (timesOut) {
            fireEvent.keyDown(searchbox, { key: 'Enter' })
        }
        fireEvent.click(await screen.findByText('Sam'))
        expect(queries.at(-1)).toMatchObject({ kind: NodeKind.ActorsQuery, search: 'Sam' })
        expect(queries.at(-1)).not.toHaveProperty('properties')
        expect(picker).toHaveTextContent('Sam')
        expect(toast).not.toHaveBeenCalled()
        fireEvent.click(picker)
        expect(screen.queryByText(hint)).not.toBeInTheDocument()
    })

    it('previews a custom person until someone is picked from search', () => {
        logic.actions.setCustomProperties({ 'person.properties.first_name': 'Sam', 'event.properties.plan': 'Pro' })
        expect(logic.values.previewPerson).toMatchObject({
            properties: { first_name: 'Sam' },
            event: { properties: { plan: 'Pro' } },
        })

        logic.actions.pickPerson(GRACE)
        expect(logic.values.previewPerson).toEqual(GRACE)
        expect(logic.values.customProperties).toBeNull()
    })

    it('fills event values from the latest trigger event of the previewed person', async () => {
        const query = jest
            .spyOn(api, 'query')
            .mockResolvedValue({ results: [[JSON.stringify({ plan: 'Pro' })]] } as any)
        logic.actions.setTrigger({ event: 'upgraded', properties: [PRO_PLAN], filterTestAccounts: true })

        await waitFor(() =>
            expect(renderEmailPreview('{{ event.properties.plan }}', logic.values.previewPerson)).toBe('Pro')
        )
        expect(query.mock.lastCall?.[0]).toMatchObject({
            event: 'upgraded',
            properties: [PRO_PLAN],
            filterTestAccounts: true,
            modifiers: { personsOnEventsMode: 'person_id_no_override_properties_on_events' },
            personId: 'person-ada',
        })
    })

    it('never shows one person an event loaded for another', async () => {
        jest.spyOn(api, 'query').mockResolvedValue({ results: [[JSON.stringify({ plan: 'Pro' })]] } as any)
        logic.actions.setTrigger({ event: 'upgraded', properties: [], filterTestAccounts: false })
        await waitFor(() => expect(logic.values.previewPerson?.event).toBeTruthy())

        jest.spyOn(api, 'query').mockReturnValue(new Promise(() => {}))
        logic.actions.pickPerson(GRACE)

        expect(logic.values.previewPerson).toEqual(GRACE)
    })

    it('tells a failed search apart from one nobody matches, until the next search', async () => {
        jest.spyOn(api, 'query').mockRejectedValueOnce(new Error('offline'))
        logic.actions.setSearch('ada')
        await waitFor(() => expect(logic.values.searchFailed).toBe(true))

        logic.actions.setSearch('nobody')
        expect(logic.values.searchFailed).toBe(false)
    })

    it('keeps the results of a newer search when an older one fails late', async () => {
        let failOlder: (error: Error) => void = () => {}
        const query = jest.spyOn(api, 'query').mockReturnValueOnce(new Promise((_, reject) => (failOlder = reject)))
        logic.actions.setSearch('ad')
        await waitFor(() => expect(query).toHaveBeenLastCalledWith(expect.objectContaining({ search: 'ad' })))

        logic.actions.setSearch('ada')
        failOlder(new Error('offline'))
        await waitFor(() => expect(logic.values.searchResults).toHaveLength(1))
        expect(logic.values.searchFailed).toBe(false)
    })
})
