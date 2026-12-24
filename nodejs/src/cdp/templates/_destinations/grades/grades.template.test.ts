import { parseJSON } from '~/common/utils/json-parse'

import { TemplateTester } from '../../test/test-helpers'
import { template } from './grades.template'

const BUSINESS_ID = '0b5d7f3e-2a41-4c8e-9f6d-1e2b3c4d5e6f'
const REQUEST_URL = `https://app.grades.com/api/v1/companies/${BUSINESS_ID}/review-requests`

const EXPECTED_HEADERS = {
    Authorization: 'Bearer API_KEY',
    'Content-Type': 'application/json',
    Accept: 'application/json',
}

const defaultInputs = {
    api_key: 'API_KEY',
    business_id: BUSINESS_ID,
    email: 'max@example.com',
    name: 'Max Customer',
    external_ref: 'order-1001',
    delay_minutes: 60,
}

describe('grades template', () => {
    const tester = new TemplateTester(template)

    beforeEach(async () => {
        await tester.beforeEach()
    })

    it('sends one review request with the contact, reference and wait', async () => {
        const response = await tester.invoke(defaultInputs, {})

        expect(response.error).toBeUndefined()
        expect(response.finished).toBe(false)

        const queueParameters = response.invocation.queueParameters as any
        expect(queueParameters.url).toBe(REQUEST_URL)
        expect(queueParameters.method).toBe('POST')
        expect(queueParameters.headers).toEqual(EXPECTED_HEADERS)
        expect(parseJSON(queueParameters.body)).toEqual({
            contact: { email: 'max@example.com', name: 'Max Customer' },
            channels: ['email'],
            external_ref: 'order-1001',
            delay_minutes: 60,
        })

        const done = await tester.invokeFetchResponse(response.invocation, {
            status: 202,
            body: { data: { id: 'request-1', status: 'scheduled', held_message: null }, meta: { existing: false } },
        })

        expect(done.error).toBeUndefined()
        expect(done.finished).toBe(true)
        expect(
            done.logs.some((log) => log.message.includes('Grades.com accepted the review request (status 202)'))
        ).toBe(true)
    })

    it('fills the contact and reference from the person and event by default', async () => {
        const response = await tester.invoke(
            { api_key: 'API_KEY', business_id: BUSINESS_ID },
            {
                event: { uuid: 'event-uuid-1', event: 'order completed' },
                person: { properties: { email: 'max@example.com', first_name: 'Max' } },
            }
        )

        expect(response.error).toBeUndefined()
        expect(parseJSON((response.invocation.queueParameters as any).body)).toEqual({
            contact: { email: 'max@example.com', name: 'Max' },
            channels: ['email'],
            external_ref: 'event-uuid-1',
        })
    })

    it('leaves out the name, reference and wait when they are empty', async () => {
        const response = await tester.invoke({ ...defaultInputs, name: '', external_ref: '', delay_minutes: 0 }, {})

        expect(response.error).toBeUndefined()
        expect(parseJSON((response.invocation.queueParameters as any).body)).toEqual({
            contact: { email: 'max@example.com' },
            channels: ['email'],
        })
    })

    it('sends no request when the person has no email address', async () => {
        const response = await tester.invoke({ ...defaultInputs, email: '' }, {})

        expect(response.error).toBeUndefined()
        expect(response.finished).toBe(true)
        expect(response.invocation.queueParameters).toBeFalsy()
        expect(
            response.logs.some((log) =>
                log.message.includes('No email address for this person. Skipping the review request.')
            )
        ).toBe(true)
    })

    it('throws when Grades.com refuses the request', async () => {
        const response = await tester.invoke(defaultInputs, {})

        const done = await tester.invokeFetchResponse(response.invocation, {
            status: 401,
            body: { detail: 'Invalid API key' },
        })

        expect(done.finished).toBe(true)
        expect(done.error).toBe("Error from app.grades.com (status 401): {'detail': 'Invalid API key'}")
    })
})
