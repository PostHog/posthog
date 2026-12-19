import { renderHook } from '@testing-library/react'
import type { ReactNode } from 'react'

import { type DashboardState, DashboardStateContext } from '../dashboard/core/dashboardContext'
import { createChartPanel } from '../panels/chart/createChartPanel'
import type { SavedPanel } from '../panels/core/panelSchema'
import { useTileEditControl } from './useTileEditControl'

const query = { language: 'hogql', query: 'select 1' }
const state = {
    panels: [createChartPanel({ editor: true })],
    disabledReasonFor: () => null,
    showEditor: () => {},
} as unknown as DashboardState

function wrapper({ children }: { children: ReactNode }): JSX.Element {
    return <DashboardStateContext.Provider value={state}>{children}</DashboardStateContext.Provider>
}

describe('useTileEditControl', () => {
    it.each<[string, SavedPanel['config'], boolean]>([
        ['offers Edit for a chart', { query, viz: { type: 'bar' } }, true],
        ['offers no Edit for a chart whose settings are not valid', { query, viz: { type: 'unknown' } }, false],
    ])('%s', (_, config, offered) => {
        const { result } = renderHook(() => useTileEditControl('tile', { type: 'chart', config }), { wrapper })

        expect(!!result.current).toBe(offered)
    })
})
