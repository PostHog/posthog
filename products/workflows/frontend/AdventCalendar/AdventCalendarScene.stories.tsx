import type { Meta, StoryObj } from '@storybook/react'
import { waitFor, within } from '@testing-library/dom'

import { FEATURE_FLAGS } from 'lib/constants'
import { urls } from 'scenes/urls'
import { userLogic } from 'scenes/userLogic'

import { expect, userEvent } from 'storybook/test'

import { AdventCalendarScene } from './AdventCalendarScene'

function pixel(...layers: string[]): number[] {
    const context = document.createElement('canvas').getContext('2d', { willReadFrequently: true })
    if (!context) {
        throw new Error('No 2D canvas to resolve a color')
    }
    for (const color of layers) {
        context.fillStyle = color
        context.fillRect(0, 0, 1, 1)
    }
    return Array.from(context.getImageData(0, 0, 1, 1).data.slice(0, 3))
}

function luminance(...layers: string[]): number {
    const [red, green, blue] = pixel(...layers).map((channel) => {
        const value = channel / 255
        return value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4
    })
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue
}

function contrast(ink: string, tile: string): number {
    const [light, dark] = [luminance(tile, ink), luminance(tile)].sort((a, b) => b - a)
    return (light + 0.05) / (dark + 0.05)
}

const meta: Meta<typeof AdventCalendarScene> = {
    title: 'Scenes-App/Workflows/Advent calendar',
    component: AdventCalendarScene,
    parameters: {
        layout: 'fullscreen',
        pageUrl: urls.workflowsAdventCalendar(),
        mockDate: '2026-12-03 09:00:00',
        featureFlags: [FEATURE_FLAGS.WORKFLOWS_ADVENT_CALENDAR],
        testOptions: { snapshotBrowsers: [] },
    },
    decorators: [
        (Story) => (
            <div className="flex h-[720px] w-[1200px] flex-col">
                <Story />
            </div>
        ),
    ],
    beforeEach: () => {
        window.localStorage.removeItem('workflows-advent-calendar-progress')
    },
    play: async ({ canvasElement }) => {
        const canvas = within(canvasElement)
        await canvas.findByText('A very merry PostHog')
        await expect(canvas.queryByRole('button', { name: 'Share' })).toBeNull()
        await waitFor(() => expect(userLogic.findMounted()?.values.user?.uuid).toBeTruthy())

        await userEvent.click(await canvas.findByRole('button', { name: 'Door 1, ready' }))

        const share = await waitFor(() => {
            const button = canvas.getByRole('button', { name: 'Share' })
            expect(button).not.toHaveAttribute('aria-disabled', 'true')
            return button
        })
        await userEvent.click(share)

        const card = await waitFor(() => {
            const shown = document.querySelector<HTMLElement>('[data-attr="advent-share-card"]')
            expect(shown).not.toBeNull()
            return shown as HTMLElement
        })
        const closedDoors = within(within(card).getAllByRole('list')[0])
            .getAllByRole('listitem')
            .filter((door) => /^\d+$/.test(door.textContent ?? ''))
        const doors = closedDoors.map((door) => {
            const style = getComputedStyle(door)
            return {
                day: door.textContent,
                border: style.borderTopColor,
                ratio: contrast(style.color, style.backgroundColor),
            }
        })
        await expect(new Set(doors.map((door) => door.border)).size).toBe(4)
        await expect(doors.filter((door) => door.ratio < 4.5)).toEqual([])
    },
}

export default meta
type Story = StoryObj<typeof AdventCalendarScene>

export const ThirdOfDecember: Story = {}
