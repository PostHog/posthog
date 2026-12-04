import type { PathCommand, ShapeDef } from '../types'

export const WIDTH = 1080
export const HEIGHT = 1920
/** Distance between two scenes on the strip of world. Wider than the frame, so two scenes never fully share it. */
export const SLOT = 1400
export const STEP_MS = 50
export const GROUND_Y = 1560
/** Every land profile has this many heights, which is what lets one land path morph between scenes. */
export const PROFILE_POINTS = 49
/** How far shared backdrops extend past the frame, so the camera's pull-back never shows an edge. */
export const BLEED = 160
export const FONT = '"Inter", -apple-system, "Segoe UI", "Helvetica Neue", Arial, sans-serif'
export const INK_DARK = '#1d1f27'
export const INK_LIGHT = '#fff8dc'
export const BRAND = '#eb4b0d'

/** A small seeded generator, so motion looks unplanned yet is identical on every playback. */
export function seeded(seed: number): () => number {
    let state = seed >>> 0
    return () => {
        state = (state + 0x6d2b79f5) >>> 0
        let mixed = state
        mixed = Math.imul(mixed ^ (mixed >>> 15), mixed | 1)
        mixed ^= mixed + Math.imul(mixed ^ (mixed >>> 7), mixed | 61)
        return ((mixed ^ (mixed >>> 14)) >>> 0) / 4294967296
    }
}

type Extra = Record<string, number | string | undefined>

export const rect = (
    layer: number,
    x: number,
    y: number,
    width: number,
    height: number,
    fill: string,
    opacity = 1,
    extra: Extra = {}
): ShapeDef => ({ type: 'rect', layer, props: { x, y, width, height, fill, opacity, ...extra } }) as ShapeDef

export const circle = (
    layer: number,
    x: number,
    y: number,
    radius: number,
    fill: string,
    opacity = 1,
    extra: Extra = {}
): ShapeDef => ({ type: 'circle', layer, props: { x, y, radius, fill, opacity, ...extra } }) as ShapeDef

export const text = (
    layer: number,
    content: string,
    x: number,
    y: number,
    fontSize: number,
    fill: string,
    opacity = 1,
    extra: Extra = {}
): ShapeDef =>
    ({
        type: 'text',
        layer,
        props: { text: content, x, y, fontSize, fontWeight: 700, fontFamily: FONT, fill, opacity, ...extra },
    }) as ShapeDef

export const path = (
    layer: number,
    commands: PathCommand[],
    fill: string | undefined,
    opacity = 1,
    extra: Extra = {}
): ShapeDef => ({ type: 'path', layer, props: { commands, fill, opacity, ...extra } }) as ShapeDef

export function polygon(points: [number, number][]): PathCommand[] {
    const commands: PathCommand[] = points.map(([x, y], index) => [index === 0 ? 'M' : 'L', x, y])
    commands.push(['Z'])
    return commands
}

/** Rough width of a line of bold text, since nothing here can measure fonts. */
export const textWidth = (content: string, fontSize: number): number => content.length * fontSize * 0.56
