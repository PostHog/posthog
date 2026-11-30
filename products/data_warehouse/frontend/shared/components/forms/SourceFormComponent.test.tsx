import '@testing-library/jest-dom'

import { cleanup, render, screen } from '@testing-library/react'
import { Provider } from 'kea'

import api from 'lib/api'

import { initKeaTests } from '~/test/init'

import { SourceConfigResponseApi } from 'products/warehouse_sources/frontend/generated/api.schemas'

import SourceFormContainer from './SourceForm'

const databaseSourceConfig = (name: string): SourceConfigResponseApi =>
    ({
        name,
        fields: [
            { type: 'text', name: 'host', label: 'Host', required: true, placeholder: '', secret: false },
            { type: 'ssh-tunnel', name: 'ssh_tunnel', label: 'Use SSH tunnel?' },
        ],
    }) as unknown as SourceConfigResponseApi

describe('SourceFormComponent', () => {
    beforeEach(() => {
        initKeaTests()
    })

    afterEach(() => {
        cleanup()
        jest.restoreAllMocks()
    })

    // A database in a private subnet is only reachable through a tunnel, and the direct-query
    // adapters open one, so hiding the field in direct mode blocked those sources outright.
    it.each([
        ['MySQL', 'direct'],
        ['MySQL', 'warehouse'],
        ['Postgres', 'direct'],
        ['Postgres', 'warehouse'],
    ] as const)('shows the SSH tunnel option for a %s source in %s mode', async (sourceName, accessMethod) => {
        const sourceConfig = databaseSourceConfig(sourceName)
        const availableSources = { [sourceName]: sourceConfig }
        jest.spyOn(api.externalDataSources, 'wizard').mockResolvedValue(availableSources)

        render(
            <Provider>
                <SourceFormContainer
                    sourceConfig={sourceConfig}
                    initialAccessMethod={accessMethod}
                    sourceWizardLogicProps={{ availableSources }}
                />
            </Provider>
        )

        expect(await screen.findByText('Host')).toBeInTheDocument()
        expect(screen.getByText('Use SSH tunnel?')).toBeInTheDocument()
    })
})
