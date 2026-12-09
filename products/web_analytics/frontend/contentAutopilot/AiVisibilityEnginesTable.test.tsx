import { cleanup, render, within } from '@testing-library/react'

import type { AEOEngineSettingApi } from 'products/web_analytics/frontend/generated/api.schemas'

import { AiVisibilityEnginesTable } from './AiVisibilityEnginesTable'

const setting = (engine: string, notice: string | null): AEOEngineSettingApi => ({
    engine,
    notice,
    mode: 'web_search',
    enabled: true,
    available: true,
    frequency: 'daily',
})

describe('AiVisibilityEnginesTable', () => {
    afterEach(() => {
        cleanup()
    })

    it.each([
        ['claude-web-search', null, 'Direct'],
        ['chatgpt-app', 'Sent to a data provider.', 'Proxy'],
    ])('the %s row reads %s access as "%s"', (engine, notice, access) => {
        const { container } = render(
            <AiVisibilityEnginesTable
                engines={[setting(engine, notice)]}
                loading={false}
                frequencyOptions={[{ value: 'daily', label: 'Daily' }]}
                frequencyTooltip=""
                noSearchNote=""
                disabledReason={() => undefined}
                onChange={() => {}}
            />
        )

        const cells = within(container.querySelector('tbody tr') as HTMLElement).getAllByRole('cell')
        expect(cells[1].textContent).toBe(access)
        expect(container.textContent).not.toContain('Sent to a data provider.')
        expect(container.textContent).toContain('Proxy engines also send it to a third-party data provider')
    })
})
