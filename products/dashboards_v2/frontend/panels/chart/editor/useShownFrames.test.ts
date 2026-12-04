import { act, renderHook } from '@testing-library/react'

import type { DataFrame } from '../../../query/queryTypes'
import type { ContentPanel } from '../../core/panelSchema'
import type { ChartConfig } from '../chartSpec'
import { showFrames } from '../shownFrames'
import { useShownFrames } from './useShownFrames'

const framesOf = (values: number[]): DataFrame[] => [{ fields: [{ name: 'value', type: 'number', values }] }]

describe('useShownFrames', () => {
    let panel: ContentPanel<ChartConfig>

    beforeEach(() => {
        panel = { type: 'chart', config: { query: { language: 'hogql', query: 'select 1' }, viz: { type: 'line' } } }
    })

    it('gives the frames a chart draws after the editor opened', () => {
        const frames = framesOf([1])
        const { result } = renderHook(() => useShownFrames(panel))
        expect(result.current).toBeUndefined()

        act(() => {
            showFrames(panel, {}, frames)
        })

        expect(result.current).toBe(frames)
    })

    it('keeps the frames while an edited panel has drawn nothing yet', () => {
        const frames = framesOf([1])
        showFrames(panel, {}, frames)
        const { result, rerender } = renderHook((shown: ContentPanel<ChartConfig>) => useShownFrames(shown), {
            initialProps: panel,
        })

        rerender({ ...panel, config: { ...panel.config, viz: { type: 'bar' } } })

        expect(result.current).toBe(frames)
    })

    it('gives nothing for a result without values, so the previews fall back to sample data', () => {
        showFrames(panel, {}, framesOf([]))

        expect(renderHook(() => useShownFrames(panel)).result.current).toBeUndefined()
    })
})
