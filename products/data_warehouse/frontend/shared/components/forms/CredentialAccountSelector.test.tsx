/* oxlint-disable react-hooks/rules-of-hooks -- useMocks is a test helper, not a React hook */
import '@testing-library/jest-dom'

import { cleanup, render, waitFor } from '@testing-library/react'
import { Provider, kea, path } from 'kea'
import { Form, Group, forms } from 'kea-forms'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { CredentialAccountSelector } from './CredentialAccountSelector'

const connectFormLogic = kea([
    path(['products', 'data_warehouse', 'test', 'connectFormLogic']),
    forms({
        connect: {
            defaults: { payload: { auth_method: { selection: 'otto_api_key', api_key: 'dk_secret' } } } as Record<
                string,
                any
            >,
        },
    }),
])

describe('CredentialAccountSelector', () => {
    afterEach(() => cleanup())

    // A picker inside an auth method group reads and writes `payload.auth_method.<field>`. Filling
    // `payload.<field>` instead left the visible field empty, and connecting then failed.
    it('fills a lone listed database into the field inside its select group', async () => {
        useMocks({
            post: {
                '/api/projects/:team_id/external_data_sources/credential_accounts/': () => [
                    200,
                    {
                        accounts: [
                            {
                                value: 'Sales',
                                display_name: 'Sales',
                                is_primary: false,
                                badges: [],
                                group: null,
                                secondary_text: null,
                            },
                        ],
                    },
                ],
            },
        })
        initKeaTests()
        const logic = connectFormLogic()
        logic.mount()

        render(
            <Provider>
                <Form logic={connectFormLogic} formKey="connect">
                    <Group name="payload">
                        <Group name="auth_method">
                            <CredentialAccountSelector
                                fieldName="database"
                                fieldLabel="Database"
                                credentialFields={['api_key']}
                                sourceType="FileMaker"
                                itemLabel="databases"
                            />
                        </Group>
                    </Group>
                </Form>
            </Provider>
        )

        await waitFor(() => expect(logic.values.connect.payload.auth_method.database).toEqual('Sales'), {
            timeout: 3000,
        })
        expect(logic.values.connect.payload.database).toBeUndefined()
        logic.unmount()
    })
})
