import { type CompiledScript, type Timeline, renderFrame } from 'products/today/packages/canvas-player/src/index'

/** How long before its last line ends a part is pictured, so the bubble still shows the whole line. */
const BEFORE_LINE_END_MS = 200

/**
 * The moment of a part worth keeping as a picture: the narrator has arrived, everything is drawn in,
 * and the last line said there is still in the bubble.
 */
export function stillTimeMs(compiled: CompiledScript, placeIndex: number): number {
    const place = compiled.places[placeIndex]
    // A lead-in line is said on the way to a place, so it never counts as said there.
    const said = compiled.cues.filter((cue) => cue.place === placeIndex && cue.kind !== 'leadIn')
    const last = said[said.length - 1]
    const timeMs = last ? last.endMs - BEFORE_LINE_END_MS : place.leaveMs
    return Math.min(Math.max(timeMs, place.arriveMs), place.leaveMs)
}

/** Draws one moment at the picture's full logical size, whatever size the player is shown at. */
export function renderStill(timeline: Timeline, timeMs: number): Promise<Blob> {
    const canvas = document.createElement('canvas')
    canvas.width = timeline.width
    canvas.height = timeline.height
    const context = canvas.getContext('2d')
    if (!context) {
        return Promise.reject(new Error('This browser gave no 2D canvas to draw the image on.'))
    }
    renderFrame(context, timeline, timeMs)
    return new Promise((resolve, reject) =>
        canvas.toBlob(
            (blob) => (blob ? resolve(blob) : reject(new Error('The canvas could not be encoded as a PNG.'))),
            'image/png'
        )
    )
}

export function canShareImages(): boolean {
    return (
        typeof navigator.canShare === 'function' &&
        navigator.canShare({ files: [new File([], 'wrapped.png', { type: 'image/png' })] })
    )
}

export function downloadImage(image: File): void {
    const url = URL.createObjectURL(image)
    const link = document.createElement('a')
    link.href = url
    link.download = image.name
    link.click()
    URL.revokeObjectURL(url)
}
