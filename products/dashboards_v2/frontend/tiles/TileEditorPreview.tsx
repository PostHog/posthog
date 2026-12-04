import './TileEditorPreview.css'

import { type RefObject, useLayoutEffect, useRef } from 'react'

import { AppearanceScope } from '../panels/core/appearance'
import type { PanelType } from '../panels/core/panelDefinition'
import type { ColorThemeId, SavedPanel } from '../panels/core/panelSchema'
import { ContentTile } from './core/ContentTile'

// The same curve and time as quill's drawer, so the tile and the panel move together.
const FLIGHT = { duration: 250, easing: 'cubic-bezier(0.215, 0.61, 0.355, 1)' }

const MOST_GROWTH = 1.5

/** How much bigger the lifted copy is than its tile: as much as the room allows, and smaller when the tile does not fit. */
function liftedScale(tile: DOMRect, room: DOMRect): number {
    return Math.min(MOST_GROWTH, room.width / tile.width, room.height / tile.height)
}

/**
 * The tile being edited, lifted above the dimmed dashboard and held beside the panel. It is a second copy in the
 * tile's shape, drawn bigger where there is room, and its cell in the grid hides while the copy is up.
 */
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
        // Not `visibility`, which the tile's header animates, so its title would linger behind the copy.
        cell.style.opacity = '0'
        const observer = new ResizeObserver(fit)
        observer.observe(cell)
        observer.observe(room)
        return () => {
            observer.disconnect()
            cell.style.opacity = ''
        }
    }, [tileId, dashboardRef])

    useLayoutEffect(() => {
        const copy = lifted.current
        const room = copy?.parentElement
        const cell = dashboardRef.current?.querySelector<HTMLElement>(`[data-dv2-tile="${CSS.escape(tileId)}"]`)
        if (
            !copy ||
            !room?.offsetWidth ||
            !cell ||
            typeof copy.animate !== 'function' ||
            window.matchMedia('(prefers-reduced-motion: reduce)').matches
        ) {
            return
        }
        const home = cell.getBoundingClientRect()
        const middle = room.getBoundingClientRect()
        const x = home.left + home.width / 2 - (middle.left + middle.width / 2)
        const y = home.top + home.height / 2 - (middle.top + middle.height / 2)
        const inGrid = {
            transform: `translate(${x}px, ${y}px) scale(${1 / liftedScale(home, middle)})`,
            boxShadow: 'none',
        }
        const beside = { transform: 'translate(0px, 0px) scale(1)' }
        const flight = copy.animate(open ? [inGrid, beside] : [beside, inGrid], {
            ...FLIGHT,
            fill: open ? 'none' : 'forwards',
        })
        return () => flight.cancel()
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
