import { MOCK_TEAM_ID } from 'lib/api.mock'

import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { Provider } from 'kea'

import { recordRequests, useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { HogFunctionTemplateType } from '~/types'

import { HogFunctionConfiguration } from './HogFunctionConfiguration'

// The test panel's logic reads the team id from the app context when its module loads, before
// initKeaTests sets one, and the panel takes no part in saving.
jest.mock('./HogFunctionTest', () => ({ HogFunctionTest: () => null, HogFunctionTestPlaceholder: () => null }))

// Monaco does not run under jsdom, and the hog source is not what this test edits.
jest.mock('lib/monaco/CodeEditor', () => ({ CodeEditor: () => null }))

const SECRET_HEADER_VALUE = 'Bearer example-token-0000'

const TEMPLATE: HogFunctionTemplateType = {
    id: 'template-webhook-secret-headers',
    type: 'destination',
    name: 'Webhook with secret headers',
    description: 'Sends a webhook with a credential header',
    code: "fetch(inputs.url, {'headers': inputs.secret_headers})",
    code_language: 'hog',
    status: 'stable',
    free: true,
    inputs_schema: [
        { key: 'url', type: 'string', label: 'Webhook URL', required: false, default: 'https://example.com/hooks' },
        {
            key: 'secret_headers',
            type: 'dictionary',
            label: 'Secret headers',
            secret: true,
            required: false,
            templating: false,
        },
    ],
} as HogFunctionTemplateType

describe('HogFunctionConfiguration', () => {
    afterEach(() => {
        cleanup()
    })

    it('sends a secret header entered in the destination editor when creating the destination', async () => {
        const create = recordRequests([201, { id: 'new-destination', name: TEMPLATE.name, type: 'destination' }])
        useMocks({
            get: {
                '/api/projects/:team_id/hog_function_templates/:id/': TEMPLATE,
                '/api/projects/:team_id/hog_functions/hidden_properties/': {
                    hidden_properties: [],
                    hidden_from_you: [],
                    can_use_destinations: true,
                },
            },
            post: { '/api/projects/:team_id/hog_functions/': create.handler },
        })
        initKeaTests()

        render(
            <Provider>
                <HogFunctionConfiguration templateId={TEMPLATE.id} />
            </Provider>
        )
        fireEvent.click(await screen.findByText('Add entry'))
        fireEvent.change(screen.getByPlaceholderText('Key'), { target: { value: 'Authorization' } })
        fireEvent.change(screen.getByPlaceholderText('Value'), { target: { value: SECRET_HEADER_VALUE } })
        fireEvent.click(screen.getAllByText(/^Create/)[0])

        await waitFor(() => expect(create.requests).toHaveLength(1))
        expect(create.requests[0]).toEqual({
            method: 'POST',
            path: `/api/projects/${MOCK_TEAM_ID}/hog_functions/`,
            body: expect.objectContaining({
                template_id: TEMPLATE.id,
                inputs: expect.objectContaining({
                    secret_headers: expect.objectContaining({ value: { Authorization: SECRET_HEADER_VALUE } }),
                }),
            }),
        })
    })
})
