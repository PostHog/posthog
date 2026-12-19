import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'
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
type QueryFixture = [status: number, body: { results?: unknown[][]; detail?: string }]

describe('emailPreviewPersonLogic', () => {
    let logic: ReturnType<typeof emailPreviewPersonLogic.build>
    let queries: ActorsQuery[]

    function useActorsQueryMock(
        respond: (query: ActorsQuery, queryId?: string) => QueryFixture | Promise<QueryFixture>
    ): void {
        useMocks({
            post: {
                [QUERY_ROUTE]: async ({ request }) => {
                    const { query, client_query_id } = (await request.json()) as {
                        query: ActorsQuery
                        client_query_id?: string
                    }
                    queries.push(query)
                    return respond(query, client_query_id)
                },
            },
        })
    }

    function renderPicker(scope: string): void {
        render(
            createElement(
                EmailPreviewScopeContext.Provider,
                { value: scope },
                createElement(EmailPreviewPersonBar, { templates: [], unresolvedCount: 0 })
            )
        )
    }

    beforeEach(async () => {
        initKeaTests()
        queries = []
        useActorsQueryMock(() => [200, { results: [ADA] }])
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
        useActorsQueryMock((query) => [
            200,
            {
                results:
                    Array.isArray(query.properties) &&
                    query.properties.some(
                        (filter) => filter.key === 'id IN (SELECT id FROM raw_persons ORDER BY id DESC LIMIT 10000)'
                    )
                        ? [ADA]
                        : [],
            },
        ])

        await expectLogic(logic, () => logic.actions.loadPersons()).toDispatchActions(['loadPersonsSuccess'])
        expect(logic.values.previewPerson?.displayName).toBe('Ada')
    })

    it.each([
        { outcome: 'times out', timesOut: true },
        { outcome: 'finds no suggestions', timesOut: false },
    ])('lets the editor search the full project when the sample $outcome', async ({ timesOut }) => {
        silenceKeaLoadersErrors()
        const toast = jest.spyOn(lemonToast, 'error').mockReturnValue('preview-error')
        const capture = jest.spyOn(posthog, 'capture')
        useActorsQueryMock(({ search }) => {
            if (search === 'Sam') {
                return [200, { results: [['person-sam', { display_name: 'Sam' }, '{"plan":"Pro"}']] }]
            }
            return search || timesOut ? [504, { detail: 'The query timed out.' }] : [200, { results: [] }]
        })
        renderPicker('picker-test')

        const picker = screen.getByTestId('email-preview-person-picker')
        await waitFor(() => expect(picker).toHaveAttribute('aria-disabled', 'false'))
        expect(picker).toHaveTextContent('Choose a person')
        const failure = "Couldn't load a person to preview."
        expect(screen.queryByText(failure) !== null).toBe(timesOut)
        fireEvent.click(picker)
        const hint = `${timesOut ? '' : 'No suggested person. '}Search for a person or fill in a custom person.`
        expect(screen.getByText(hint)).toBeVisible()

        const searchbox = screen.getByRole('searchbox')
        fireEvent.change(searchbox, { target: { value: 'Grace' } })
        expect(emailPreviewPersonLogic({ scope: 'picker-test' }).values.searchResultsLoading).toBe(false)
        fireEvent.click(screen.getByTestId('email-preview-person-search'))
        expect(await screen.findByText("Couldn't search people. Try searching again.")).toBeVisible()
        fireEvent.change(searchbox, { target: { value: 'Sam' } })
        fireEvent.keyDown(searchbox, { key: 'Enter' })
        fireEvent.click(await screen.findByText('Sam'))
        expect(queries.at(-1)).toMatchObject({ kind: NodeKind.ActorsQuery, search: 'Sam' })
        expect(queries.at(-1)).not.toHaveProperty('properties')
        expect(picker).toHaveTextContent('Sam')
        expect(toast).not.toHaveBeenCalled()
        expect(screen.queryByText(failure)).not.toBeInTheDocument()
        expect(capture.mock.calls.filter(([event]) => event.startsWith('email preview person '))).toEqual([
            ['email preview person suggestions unavailable', { reason: timesOut ? 'failed' : 'empty' }],
            ['email preview person picker opened', { suggestion: timesOut ? 'failed' : 'empty' }],
            ['email preview person search submitted'],
            ['email preview person search submitted'],
            ['email preview person selected', { source: 'search' }],
        ])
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

    it('cancels a pending search when the editor submits a corrected term', async () => {
        let firstQueryId: string | undefined
        let finishFirstSearch: (response: QueryFixture) => void = () => {}
        const canceled: string[] = []
        useActorsQueryMock(({ search }, queryId) => {
            if (search === 'graec') {
                firstQueryId = queryId
                return new Promise<QueryFixture>((resolve) => (finishFirstSearch = resolve))
            }
            return [
                200,
                { results: [[GRACE.id, { display_name: GRACE.displayName }, JSON.stringify(GRACE.properties)]] },
            ]
        })
        useMocks({
            delete: {
                '/api/environments/:team_id/query/:queryId': ({ params }) => {
                    canceled.push(String(params.queryId))
                    return [200, {}]
                },
            },
        })
        renderPicker('test')
        const picker = screen.getByTestId('email-preview-person-picker')
        fireEvent.click(picker)
        const searchbox = screen.getByRole('searchbox')
        try {
            fireEvent.change(searchbox, { target: { value: 'graec' } })
            fireEvent.click(screen.getByTestId('email-preview-person-search'))
            await waitFor(() => expect(firstQueryId).toBeTruthy())
            fireEvent.change(searchbox, { target: { value: 'grace' } })
            fireEvent.click(screen.getByTestId('email-preview-person-search'))
            await waitFor(() => expect(canceled).toEqual([firstQueryId]))
            expect(await screen.findByText('Grace')).toBeVisible()
        } finally {
            finishFirstSearch([504, { detail: 'The query was canceled.' }])
        }
        expect(logic.values.searchFailed).toBe(false)
    })
})
