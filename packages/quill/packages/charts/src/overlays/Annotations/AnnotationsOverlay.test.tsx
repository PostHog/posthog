import { cleanup, fireEvent, screen } from '@testing-library/react'

import type { BaseChartContext } from '../../core/chart-context'
import { makeOverlayContext, renderOverlayInChart } from '../../testing'
import type { ChartAnnotation } from './annotation-layout'
import { AnnotationsOverlay } from './AnnotationsOverlay'

const LABELS = ['2026-03-01', '2026-03-02', '2026-03-03', '2026-03-04', '2026-03-05']
const X_POSITIONS: Record<string, number> = {
    '2026-03-01': 100,
    '2026-03-02': 200,
    '2026-03-03': 300,
    '2026-03-04': 400,
    '2026-03-05': 500,
}

const ANNOTATIONS: ChartAnnotation[] = [
    { id: 1, date: '2026-03-02T09:00:00Z' },
    { id: 2, date: '2026-03-02T15:00:00Z' },
    { id: 3, date: '2026-03-04T09:00:00Z' },
]

function makeContext(): BaseChartContext {
    return makeOverlayContext(
        { x: (label: string) => X_POSITIONS[label], y: (value: number) => value, yTicks: () => [] },
        { labels: LABELS }
    )
}

function badges(container: HTMLElement): HTMLButtonElement[] {
    return Array.from(container.querySelectorAll<HTMLButtonElement>('[data-attr="hog-chart-annotation-badge"]'))
}

describe('AnnotationsOverlay', () => {
    afterEach(() => cleanup())

    it('opens the popover on hover, locks it on click and keeps it on that badge until it closes', () => {
        const { container } = renderOverlayInChart(
            <AnnotationsOverlay
                annotations={ANNOTATIONS}
                popover={({ annotations, locked, onClose }) => (
                    <div data-attr="popover">
                        {annotations.map((annotation) => annotation.id).join(',')}
                        {locked ? ' locked' : ' open'}
                        <button type="button" onClick={onClose}>
                            Close
                        </button>
                    </div>
                )}
            />,
            makeContext()
        )
        const [first, second] = badges(container)
        expect(first.textContent).toBe('2')
        expect(first.style.left).toBe('200px')
        const popover = (): string | null => container.querySelector('[data-attr="popover"]')?.textContent ?? null

        expect(popover()).toBeNull()

        fireEvent.mouseEnter(first)
        expect(popover()).toContain('1,2 open')

        fireEvent.click(first)
        expect(popover()).toContain('1,2 locked')

        fireEvent.mouseEnter(second)
        expect(popover()).toContain('1,2 locked')

        fireEvent.click(second)
        expect(popover()).toContain('3 locked')

        fireEvent.click(screen.getByText('Close'))
        expect(popover()).toBeNull()

        // A keyboard press activates a badge without hovering it first.
        fireEvent.click(second)
        expect(popover()).toContain('3 locked')
        fireEvent.click(screen.getByText('Close'))

        fireEvent.mouseEnter(first)
        expect(popover()).toContain('1,2 open')
    })

    it('shows a badge on a chart with one data point', () => {
        const { container } = renderOverlayInChart(
            <AnnotationsOverlay annotations={[{ id: 1, date: '2026-03-01T09:00:00Z' }]} />,
            makeOverlayContext(
                { x: () => 100, y: (value: number) => value, yTicks: () => [] },
                { labels: ['2026-03-01'] }
            )
        )
        expect(badges(container).map((badge) => badge.style.left)).toEqual(['100px'])
    })

    it('adds a target on each tick that no badge covers, and only when asked to', () => {
        const addTargets = (container: HTMLElement): string[] =>
            Array.from(
                container.querySelectorAll<HTMLButtonElement>('[data-attr="hog-chart-annotation-add-target"]')
            ).map((target) => target.style.left)

        const without = renderOverlayInChart(<AnnotationsOverlay annotations={ANNOTATIONS} />, makeContext())
        expect(addTargets(without.container)).toEqual([])
        cleanup()

        const withTargets = renderOverlayInChart(
            <AnnotationsOverlay annotations={ANNOTATIONS} addTargets />,
            makeContext()
        )
        expect(addTargets(withTargets.container)).toEqual(['100px', '300px', '500px'])
    })
})
