import { Meta, StoryObj } from '@storybook/react'
import { fireEvent, waitFor } from '@testing-library/dom'

import { DAILY_LABELS, DAILY_SERIES } from '../../charts/time-series-fixtures'
import { TimeSeriesLineChart } from '../../charts/TimeSeriesLineChart/TimeSeriesLineChart'
import { Stage, useReactiveTheme } from '../../story-helpers'
import { TooltipSurface } from '../TooltipSurface'
import type { ChartAnnotation } from './annotation-layout'
import { AnnotationsOverlay } from './AnnotationsOverlay'
import type { AnnotationsOverlayVariant, AnnotationsPopoverContext } from './AnnotationsOverlay'

interface StoryAnnotation extends ChartAnnotation {
    content: string
}

const ANNOTATIONS: StoryAnnotation[] = [
    { id: 1, date: '2025-03-18T09:00:00Z', content: 'Pricing page redesign' },
    { id: 2, date: '2025-03-24T10:00:00Z', content: 'Checkout fix deployed' },
    { id: 3, date: '2025-03-24T16:30:00Z', content: 'Cache rollout finished' },
    { id: 4, date: '2025-03-31T08:00:00Z', emoji: '🚀', content: 'Spring launch' },
    // Adjacent days are too close for two badges at this width, so they share one.
    { id: 5, date: '2025-04-07T12:00:00Z', content: 'Incident opened' },
    { id: 6, date: '2025-04-08T12:00:00Z', content: 'Incident resolved' },
]

const CONFIG = { xAxis: { timezone: 'UTC', interval: 'day' } } as const

function StoryPopover({ context }: { context: AnnotationsPopoverContext<StoryAnnotation> }): JSX.Element {
    const anchor = context.anchor.getBoundingClientRect()
    return (
        <div
            ref={context.popoverRef}
            data-attr="story-annotations-popover"
            onMouseEnter={context.onMouseEnter}
            onMouseLeave={context.onMouseLeave}
            // eslint-disable-next-line react/forbid-dom-props
            style={{
                position: 'fixed',
                left: anchor.left + anchor.width / 2,
                top: anchor.top - 4,
                transform: 'translate(-50%, -100%)',
            }}
        >
            <TooltipSurface>
                {context.annotations.map((annotation) => (
                    <div key={annotation.id}>{annotation.content}</div>
                ))}
            </TooltipSurface>
        </div>
    )
}

function AnnotatedChart({ variant }: { variant?: AnnotationsOverlayVariant }): JSX.Element {
    const theme = useReactiveTheme()
    return (
        <Stage>
            <TimeSeriesLineChart series={DAILY_SERIES} labels={DAILY_LABELS} theme={theme} config={CONFIG}>
                <AnnotationsOverlay
                    annotations={ANNOTATIONS}
                    timezone="UTC"
                    interval="day"
                    variant={variant}
                    addTargets
                    popover={(context) => <StoryPopover context={context} />}
                />
            </TimeSeriesLineChart>
        </Stage>
    )
}

const meta: Meta = {
    title: 'Components/HogCharts/AnnotationsOverlay',
    parameters: { layout: 'centered' },
}
export default meta

type Story = StoryObj<{}>

/** A count, a count for two annotations on one day, an emoji, and two adjacent days merged into one badge. */
export const Markers: Story = {
    render: () => <AnnotatedChart />,
}

export const Lines: Story = {
    render: () => <AnnotatedChart variant="lines" />,
}

/** Hovering a badge opens the host's popover, and `hover` draws the line of that badge only. */
export const HoveredBadge: Story = {
    render: () => <AnnotatedChart variant="hover" />,
    play: async ({ canvasElement }) => {
        const badge = await waitFor(() => {
            const el = canvasElement.querySelectorAll<HTMLElement>('[data-attr="hog-chart-annotation-badge"]')[1]
            if (!el) {
                throw new Error('annotation badges not yet rendered')
            }
            return el
        })
        fireEvent.mouseOver(badge)
        await waitFor(() => {
            if (!canvasElement.querySelector('[data-attr="story-annotations-popover"]')) {
                throw new Error('popover not yet rendered')
            }
        })
    },
}
