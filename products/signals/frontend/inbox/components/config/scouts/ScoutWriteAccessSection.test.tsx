import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen } from '@testing-library/react'

import { initKeaTests } from '~/test/init'

import type { SignalScoutConfigApi } from 'products/signals/frontend/generated/api.schemas'

import { makeMockScout } from '../../../__mocks__/scoutConfigs'
import { ScoutWriteAccessSection } from './ScoutWriteAccessSection'

const CONFIG: SignalScoutConfigApi = makeMockScout({
    id: 'config-1',
    skill_name: 'signals-scout-hygiene',
    description: 'Dashboard hygiene',
    scout_origin: 'custom',
    created_at: '2026-07-21T12:00:00Z',
    updated_at: '2026-07-21T12:00:00Z',
})

describe('ScoutWriteAccessSection', () => {
    beforeEach(() => {
        initKeaTests()
    })
    afterEach(cleanup)

    const openSection = (writeScopes: string[] = []): jest.Mock => {
        const onUpdate = jest.fn()
        render(<ScoutWriteAccessSection config={{ ...CONFIG, write_scopes: writeScopes }} onUpdate={onUpdate} />)
        fireEvent.click(screen.getByText('Write access'))
        return onUpdate
    }

    it.each([
        ['a live scout', true],
        // A dry run never holds the grant, so a header that reads the same as a live scout's would
        // promise writes the next run cannot make.
        ['a dry-run scout', false],
    ])('shows what the scout holds without opening the section, for %s', (_name, emit) => {
        render(
            <ScoutWriteAccessSection
                config={{ ...CONFIG, emit, write_scopes: ['dashboard:write'] }}
                onUpdate={jest.fn()}
            />
        )

        expect(screen.getByText('Dashboards')).toBeInTheDocument()
        expect(screen.queryByText('Read only')).not.toBeInTheDocument()
        expect(screen.queryByText('Inactive during dry run') !== null).toBe(!emit)
    })

    it.each([
        ['a read-only scout', []],
        // A stored scope the allowlist dropped has no switch, so the save must not resend it or the
        // API rejects the whole update and the person has no way to clear it.
        ['a scout holding a scope the picker no longer offers', ['cohort:write']],
    ])('stages a toggle and saves only on the save button, for %s', (_name, stored) => {
        // The whole reason this section has a save button: a stray click must not widen what an
        // unattended agent can change in the project.
        const onUpdate = openSection(stored)

        fireEvent.click(screen.getByLabelText('Let this scout write dashboards'))
        expect(onUpdate).not.toHaveBeenCalled()

        fireEvent.click(screen.getByText('Save write access'))
        expect(onUpdate).toHaveBeenCalledWith('config-1', { write_scopes: ['dashboard:write'] })
    })
    it('shows write access read-only when a tool list sets it', () => {
        // The API rejects a `write_scopes` change on a scout with a tool list, so no save may be offered.
        const onUpdate = jest.fn()
        render(
            <ScoutWriteAccessSection
                config={{ ...CONFIG, write_scopes: ['insight:write'], allowed_mcp_tools: ['insight-create'] }}
                onUpdate={onUpdate}
            />
        )
        fireEvent.click(screen.getByText('Write access'))

        fireEvent.click(screen.getByLabelText('Let this scout write dashboards'))
        expect(screen.queryByText('Save write access')).not.toBeInTheDocument()
        expect(onUpdate).not.toHaveBeenCalled()
    })
})
