import './TileEditorPreview.css'

import { type RefObject, useLayoutEffect, useRef } from 'react'

import { AppearanceScope } from '../panels/core/appearance'
import type { PanelType } from '../panels/core/panelDefinition'
import type { ColorThemeId, SavedPanel } from '../panels/core/panelSchema'
import { ContentTile } from './core/ContentTile'

// The same curve and time as quill's drawer, so the tile and the panel move together.
const FLIGHT = { duration: 250, easing: 'cubic-bezier(0.215, 0.61, 0.355, 1)' }

// A small tile grows to fill most of the room beside the panel, so its chart is easy to read while editing.
const MOST_GROWTH = 2.5

// Past this height a tile is mostly empty space, such as a big number grown to fill the room.
const MOST_HEIGHT_PX = 480

type Pose = { transform: string; opacity: string }

const LIFTED: Pose = { transform: 'none', opacity: '1' }

function liftedScale(tile: DOMRect, room: DOMRect): number {
    return Math.min(
        MOST_GROWTH,
        room.width / tile.width,
        Math.min(room.height, Math.max(tile.height, MOST_HEIGHT_PX)) / tile.height
    )
}

function poseInGrid(cell: HTMLElement, room: HTMLElement): Pose {
    const home = cell.getBoundingClientRect()
    const middle = room.getBoundingClientRect()
    const x = home.left + home.width / 2 - (middle.left + middle.width / 2)
    const y = home.top + home.height / 2 - (middle.top + middle.height / 2)
    return { transform: `translate(${x}px, ${y}px) scale(${1 / liftedScale(home, middle)})`, opacity: '1' }
}

/** A second copy of the tile being edited, above the dimmed dashboard. Its cell in the grid hides while the copy is up. */
export function TileEditorPreview({
    tileId,
    panel,
    panels,
    sectionThemeId,
    open,
    dashboardRef,
}: {
    tileId: string
    panel: SavedPanel
    panels: PanelType[]
    sectionThemeId?: ColorThemeId
    open: boolean
    dashboardRef: RefObject<HTMLElement | null>
}): JSX.Element {
    const lifted = useRef<HTMLDivElement>(null)
    // Where the copy was when its last flight stopped, so a flight that interrupts another carries on from there.
    const lastPose = useRef<Pose>()

    useLayoutEffect(() => {
        const copy = lifted.current
        const room = copy?.parentElement
        const cell = dashboardRef.current?.querySelector<HTMLElement>(`[data-dv2-tile="${CSS.escape(tileId)}"]`)
        if (!copy || !room?.offsetWidth || !cell) {
            return
        }
        const fit = (): void => {
            const size = cell.getBoundingClientRect()
            const scale = liftedScale(size, room.getBoundingClientRect())
            copy.style.width = `${size.width * scale}px`
            copy.style.height = `${size.height * scale}px`
        }
        fit()
        const observer = new ResizeObserver(fit)
        observer.observe(cell)
        observer.observe(room)
        const inGrid = poseInGrid(cell, room)
        // The copy is laid out bigger than its cell, so its content never matches the cell's. It fades out over the cell.
        const end = open ? LIFTED : { ...inGrid, opacity: '0' }
        copy.style.transform = end.transform
        copy.style.opacity = end.opacity
        // Not `visibility`, which the tile's header animates, so its title would linger behind the copy.
        cell.style.opacity = open ? '0' : ''
        const flights = window.matchMedia('(prefers-reduced-motion: reduce)').matches
            ? []
            : [
                  copy.animate([lastPose.current ?? inGrid, end], FLIGHT),
                  ...(open ? [] : [cell.animate([{ opacity: 0 }, { opacity: 1 }], FLIGHT)]),
              ]
        return () => {
            observer.disconnect()
            const { transform, opacity } = getComputedStyle(copy)
            lastPose.current = { transform, opacity }
            flights.forEach((flight) => flight.cancel())
            cell.style.opacity = ''
        }
    }, [open, tileId, dashboardRef])

    return (
        <div className="TileEditorPreview" data-quill aria-hidden>
            <div ref={lifted} className="TileEditorPreview__tile">
                <AppearanceScope themeId={sectionThemeId}>
                    <ContentTile panel={panel} panels={panels} />
                </AppearanceScope>
            </div>
        </div>
    )
}
