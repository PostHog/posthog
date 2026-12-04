import { act, renderHook } from '@testing-library/react'

import type { ContentPanel } from '../../core/panelSchema'
import type { ChartConfig } from '../chartSpec'
import { showFrames } from '../shownFrames'
import { useShownFrames } from './useShownFrames'

describe('useShownFrames', () => {
    it('gives the frames a chart draws after the editor opened', () => {
        const panel: ContentPanel<ChartConfig> = {
            type: 'chart',
            config: { query: { language: 'hogql', query: 'select 1' }, viz: { type: 'line' } },
        }
        const frames = [{ fields: [{ name: 'value', type: 'number' as const, values: [1] }] }]
        const { result } = renderHook(() => useShownFrames(panel))
        expect(result.current).toBeUndefined()

        act(() => {
            showFrames(panel, {}, frames)
        })

        expect(result.current).toBe(frames)
    })
})
