import '@testing-library/jest-dom'

import { cleanup, render, screen } from '@testing-library/react'
import { Provider } from 'kea'

import api from 'lib/api'

import { initKeaTests } from '~/test/init'

import { SourceConfigResponseApi } from 'products/warehouse_sources/frontend/generated/api.schemas'

import SourceFormContainer from './SourceForm'

const MYSQL_CONFIG = {
    name: 'MySQL',
    fields: [
        { type: 'text', name: 'host', label: 'Host', required: true, placeholder: '', secret: false },
        { type: 'ssh-tunnel', name: 'ssh_tunnel', label: 'Use SSH tunnel?' },
    ],
} as unknown as SourceConfigResponseApi

describe('SourceFormComponent', () => {
    beforeEach(() => {
        initKeaTests()
    })

    afterEach(() => {
        cleanup()
        jest.restoreAllMocks()
    })

    // A database in a private subnet is reachable only through an SSH tunnel, and the direct-query
    // adapters open one, so every access mode offers the tunnel.
    it.each([
        ['creating a direct source', 'direct', false],
        ['editing a direct source', 'direct', true],
        ['creating a synced source', 'warehouse', false],
    ] as const)('shows the SSH tunnel option when %s', async (_name, accessMethod, isUpdate) => {
        const availableSources = { MySQL: MYSQL_CONFIG }
        jest.spyOn(api.externalDataSources, 'wizard').mockResolvedValue(availableSources)

        render(
            <Provider>
                <SourceFormContainer
                    sourceConfig={MYSQL_CONFIG}
                    initialAccessMethod={accessMethod}
                    sourceWizardLogicProps={{ availableSources }}
                    setSourceConfigValue={isUpdate ? jest.fn() : undefined}
                />
            </Provider>
        )

        expect(await screen.findByText('Host')).toBeInTheDocument()
        expect(screen.getByText('Use SSH tunnel?')).toBeInTheDocument()
    })
})
