import { clamp01, EASINGS, lerp } from '../easing'
import { formatCompact } from '../format'
import type { PathCommand, ShapeDef, Shapes } from '../types'
import {
    BLEED,
    BRAND,
    circle,
    FONT,
    GROUND_Y,
    INK_DARK,
    INK_LIGHT,
    path,
    polygon,
    rect,
    seeded,
    SLOT,
    text,
    textWidth,
    WIDTH,
} from './kit'
import { profileAt, type Look } from './looks'
import type { Place } from './timing'
import type { ScriptScene, SeriesChart } from './types'

/** What a scene's content needs to place itself: its slot in space and time, never absolute positions. */
export interface SceneContext {
    key: string
    x0: number
    place: Place
    scene: ScriptScene
    look: Look
}

export type Pose = (timeMs: number) => Shapes

export const ENTER_BEFORE_MS = 300
export const EXIT_AFTER_MS = 1600

/** Content fades in just before the camera arrives and out as it leaves. */
export const visibility = ({ place }: SceneContext, timeMs: number): number =>
    clamp01((timeMs - (place.arriveMs - ENTER_BEFORE_MS)) / 900) *
    clamp01((place.leaveMs + EXIT_AFTER_MS - timeMs) / 800)

export const entrance = ({ place }: SceneContext, timeMs: number, delayMs = 0, durationMs = 700): number =>
    EASINGS.easeOut(clamp01((timeMs - place.arriveMs - 400 - delayMs) / durationMs))

/** A linear fade, for shapes whose eased entrance would otherwise jump in opacity between two samples. */
export const fadeIn = ({ place }: SceneContext, timeMs: number, delayMs: number, durationMs = 250): number =>
    clamp01((timeMs - place.arriveMs - 400 - delayMs) / durationMs)

export const points = (scene: ScriptScene): SeriesChart['points'] =>
    scene.chart.kind === 'series' ? scene.chart.points : []

/**
 * A band that fills the frame also runs on past the next slot, so the camera never reaches its edge while
 * the band is still fading out behind it.
 */
export const full = (x0: number): [number, number] => [x0 - BLEED, WIDTH + BLEED * 2 + SLOT]

/** Points across a full band at an even pitch, so a wave keeps its shape whatever the band's width. */
export const across = (
    left: number,
    width: number,
    pitch: number,
    heightAt: (step: number) => number
): [number, number][] =>
    Array.from({ length: Math.ceil(width / pitch) + 1 }, (_, step) => [left + step * pitch, heightAt(step)])

function headline(context: SceneContext, timeMs: number): Shapes {
    const { key, x0, scene, look, place } = context
    const shown = visibility(context, timeMs)
    const counted = EASINGS.easeOut(clamp01((timeMs - (place.arriveMs - 200)) / 2200))
    return {
        [`${key}-label`]: text(60, scene.headline.label, x0 + 84, 150, 40, look.ink, shown),
        [`${key}-value`]: {
            type: 'number',
            layer: 61,
            props: {
                value: scene.headline.value * counted,
                format: scene.headline.format,
                x: x0 + 78,
                y: 318,
                fontSize: 176,
                fontWeight: 900,
                fontFamily: FONT,
                fill: look.ink,
                opacity: shown,
            },
        },
        [`${key}-caption`]: text(62, scene.headline.caption, x0 + 84, 400, 40, look.ink, shown),
    }
}

/** A conifer as a trunk and three stacked tiers. Its parts share an entrance so it reads as one object. */
function tree(
    id: string,
    layer: number,
    x: number,
    base: number,
    size: number,
    dark: string,
    light: string,
    opacity: number
): Shapes {
    return {
        [`${id}-trunk`]: rect(layer, x - size * 0.07, base - size * 0.3, size * 0.14, size * 0.3, '#6b4a34', opacity),
        [`${id}-leaves`]: path(layer + 0.1, treeTiers(x, base - size * 0.25, size), dark, opacity),
        [`${id}-top`]: path(
            layer + 0.2,
            polygon([
                [x - size * 0.2, base - size * 0.72],
                [x + size * 0.2, base - size * 0.72],
                [x, base - size],
            ]),
            light,
            opacity
        ),
    }
}

const tiersCache = new Map<string, PathCommand[]>()
function treeTiers(x: number, base: number, size: number): PathCommand[] {
    const cacheKey = `${x}:${base}:${size}`
    let commands = tiersCache.get(cacheKey)
    if (!commands) {
        commands = [0, 1, 2].flatMap((tier) => {
            const bottom = base - tier * size * 0.2
            const half = size * (0.36 - tier * 0.07)
            return polygon([
                [x - half, bottom],
                [x + half, bottom],
                [x, bottom - size * 0.36],
            ])
        })
        tiersCache.set(cacheKey, commands)
    }
    return commands
}

function ridge(context: SceneContext): Pose {
    const { key, x0, scene, look } = context
    const series = points(scene)
    const highlight = scene.chart.kind === 'series' ? scene.chart.highlight : undefined
    const u = highlight && series.length > 1 ? highlight.index / (series.length - 1) : 0.5
    const flagX = x0 + u * WIDTH
    const flagY = profileAt(look.profile, u)
    const labelWidth = highlight ? textWidth(highlight.label, 30) + 44 : 0
    const labelX = u > 0.5 ? flagX - labelWidth : flagX
    const [left, width] = full(x0)
    // The ridge mirrored in the lake, squashed so that it reads as a reflection on water.
    const mirrored: [number, number][] = look.profile.map((height, index) => [
        x0 + (index * WIDTH) / (look.profile.length - 1),
        1190 + (1150 - height) * 0.75,
    ])
    const reflection = polygon([[left, 1190], ...mirrored, [left + width, 1190]])

    return (timeMs) => {
        const shown = visibility(context, timeMs)
        const shapes: Shapes = {
            [`${key}-lake`]: rect(20, left, 1150, width, GROUND_Y - 1140, '#a9c7d6', shown),
            [`${key}-reflection`]: path(20.5, reflection, '#8fb0c3', shown),
            [`${key}-shore`]: rect(21, left, 1150, width, 40, '#a3b6c0', shown),
        }
        if (highlight) {
            const planted = entrance(context, timeMs, 1200) * shown
            const rise = (1 - entrance(context, timeMs, 1200)) * 40
            shapes[`${key}-pole`] = rect(22, flagX - 2.5, flagY - 150, 5, 150, INK_DARK, planted, { translateY: rise })
            shapes[`${key}-flag`] = rect(23, labelX, flagY - 150, labelWidth, 54, BRAND, planted, { translateY: rise })
            shapes[`${key}-flag-text`] = text(24, highlight.label, labelX + 22, flagY - 113, 30, '#ffffff', planted, {
                translateY: rise,
            })
        }
        return shapes
    }
}

function river(context: SceneContext): Pose {
    const { key, x0, scene, look } = context
    const series = points(scene)
    const count = Math.max(2, series.length)
    const source = profileAt(look.profile, 650 / WIDTH) + 14
    const peak = Math.max(1, ...series.map((point) => point.value))
    const rows = Array.from({ length: count }, (_, row) => {
        const depth = row / (count - 1)
        const value = series[Math.min(row, series.length - 1)]?.value ?? 0
        return {
            y: lerp(source, GROUND_Y + 6, depth),
            centre: x0 + 650 + 110 * Math.sin(depth * 4.2) - 70 * depth,
            // The river runs widest in the best month, and nearer water looks wider than far water.
            half: (10 + 64 * (value / peak)) * lerp(0.45, 1.25, depth),
        }
    })
    const water = polygon([
        ...rows.map(({ centre, half, y }): [number, number] => [centre - half, y]),
        ...rows.reverse().map(({ centre, half, y }): [number, number] => [centre + half, y]),
    ])
    const highlight = scene.chart.kind === 'series' ? scene.chart.highlight : undefined

    return (timeMs) => {
        const shown = visibility(context, timeMs)
        return {
            [`${key}-water`]: path(20, water, '#56a8dc', shown * entrance(context, timeMs, 200, 1200)),
            [`${key}-note`]: text(63, highlight?.label ?? '', x0 + 84, 458, 30, INK_DARK, highlight ? shown : 0),
            ...tree(`${key}-tree-a`, 30, x0 + 140, 1130, 320, '#2f7d5b', '#4fb983', shown),
            ...tree(`${key}-tree-b`, 34, x0 + 290, 1330, 400, '#2f7d5b', '#4fb983', shown),
            ...tree(`${key}-tree-c`, 31, x0 + 950, 1020, 290, '#2c6b50', '#4fb983', shown),
            ...tree(`${key}-tree-d`, 35, x0 + 1020, 1250, 340, '#2f7d5b', '#4fb983', shown),
        }
    }
}

const PENNANTS = [BRAND, '#2f54eb', '#f0a830', '#5b1ea8', '#4a8f86']

function flags(context: SceneContext): Pose {
    const { key, x0, scene } = context
    const random = seeded(101)
    const intensity = scene.chart.kind === 'ambient' ? clamp01(scene.chart.intensity) : 0.5
    const count = 5 + Math.round(intensity * 4)
    const poles = Array.from({ length: count }, (_, index) => ({
        x: x0 + 110 + (index * (WIDTH - 220)) / (count - 1) + (random() - 0.5) * 40,
        top: 820 + random() * 270,
        bottom: 1330 + random() * 90,
        color: PENNANTS[index % PENNANTS.length],
    }))
    const clouds = [
        { x: x0 + 180, y: 520 },
        { x: x0 + 820, y: 590 },
    ]

    return (timeMs) => {
        const shown = visibility(context, timeMs)
        const shapes: Shapes = {}
        clouds.forEach((cloud, index) => {
            const drift = 24 * Math.sin(timeMs / 4000 + index * 2)
            shapes[`${key}-cloud-${index}-a`] = circle(20, cloud.x + drift, cloud.y, 66, '#ffffff', shown)
            shapes[`${key}-cloud-${index}-b`] = circle(20.1, cloud.x + 88 + drift, cloud.y + 18, 52, '#ffffff', shown)
            shapes[`${key}-cloud-${index}-c`] = circle(20.2, cloud.x - 84 + drift, cloud.y + 22, 46, '#ffffff', shown)
        })
        poles.forEach((pole, index) => {
            const raised = entrance(context, timeMs, 300 + index * 140, 900)
            const y = lerp(pole.bottom - 60, pole.top + 8, raised)
            const wave = 9 * Math.sin(timeMs / 260 + index * 1.7)
            shapes[`${key}-pole-${index}`] = rect(30, pole.x - 3, pole.top, 5, pole.bottom - pole.top, INK_DARK, shown)
            shapes[`${key}-knob-${index}`] = circle(32, pole.x, pole.top, 11, '#f0a830', shown, {
                stroke: INK_DARK,
                strokeWidth: 3,
            })
            shapes[`${key}-pennant-${index}`] = path(
                31,
                polygon([
                    [pole.x + 2, y],
                    [pole.x + 102, y + 8 + wave],
                    [pole.x + 102, y + 62 + wave],
                    [pole.x + 2, y + 58],
                ]),
                pole.color,
                shown * fadeIn(context, timeMs, 300 + index * 140)
            )
        })
        return shapes
    }
}

const DUNES = ['#e4b673', '#d59b5f', '#c17e4d', '#a9663f']

function dunes(context: SceneContext): Pose {
    const { key, x0, scene } = context
    const items = scene.chart.kind === 'shares' ? scene.chart.items.slice(0, DUNES.length) : []
    const total = items.reduce((sum, item) => sum + item.share, 0) || 1
    // The dunes stack above the speech bubble so every label stays readable; the last one runs on to the ground.
    const depth = 1290 - 560
    // Each dune is as deep as its share, with a floor so that a small channel still has room for its label.
    const raw = items.map((item) => Math.max(110, (depth * item.share) / total))
    const scale = depth / (raw.reduce((sum, value) => sum + value, 0) || 1)
    let top = 560
    const [left, width] = full(x0)
    const bands = items.map((item, index) => {
        const band = { top, label: `${item.label} ${Math.round(item.share)}%`, labelY: 0, crest: [] as PathCommand[] }
        const thickness = raw[index] * scale
        band.labelY = top + 34 + Math.min(thickness / 2, 90)
        const crest = across(left, width, 58, (step) => band.top + 24 * Math.sin(step * 0.7 + index * 1.9))
        band.crest = polygon([...crest, [left + width, GROUND_Y + 10], [left, GROUND_Y + 10]])
        top += thickness
        return band
    })
    const cacti = [
        { x: x0 + 760, y: 760 },
        { x: x0 + 620, y: 1000 },
    ]

    return (timeMs) => {
        const shown = visibility(context, timeMs)
        const shapes: Shapes = {}
        bands.forEach((band, index) => {
            const arrived = entrance(context, timeMs, 300 + index * 450, 800)
            if (index > 0) {
                shapes[`${key}-dune-${index}`] = path(20 + index, band.crest, DUNES[index], shown * arrived, {
                    translateY: (1 - arrived) * 50,
                })
            }
            shapes[`${key}-share-${index}`] = text(
                40 + index,
                band.label,
                x0 + 84,
                band.labelY,
                38,
                index < 2 ? INK_DARK : '#fff3e0',
                shown * arrived
            )
        })
        cacti.forEach((cactus, index) => {
            const grown = shown * entrance(context, timeMs, 1600 + index * 500)
            shapes[`${key}-cactus-${index}-arm-a`] = rect(30, cactus.x - 30, cactus.y - 52, 14, 36, '#4f9d4a', grown, {
                radius: 7,
            })
            shapes[`${key}-cactus-${index}-arm-b`] = rect(
                30.1,
                cactus.x + 16,
                cactus.y - 62,
                14,
                40,
                '#4f9d4a',
                grown,
                { radius: 7 }
            )
            shapes[`${key}-cactus-${index}-stem`] = rect(30.2, cactus.x - 10, cactus.y - 86, 20, 86, '#4f9d4a', grown, {
                radius: 10,
            })
        })
        return shapes
    }
}

function storm(context: SceneContext): Pose {
    const { key, x0, scene, place } = context
    const random = seeded(77)
    const intensity = scene.chart.kind === 'ambient' ? clamp01(scene.chart.intensity) : 0.5
    const [left, width] = full(x0)
    // The top of the cloud is a row of rounded lumps, which is what makes it read as cloud and not as hills.
    const upper = across(
        left,
        width,
        14,
        (step) => 560 - 95 * Math.abs(Math.sin(step * 0.148)) - 18 * Math.sin(step * 0.36)
    )
    const lower = across(left, width, 35, (step) => 640 + 22 * Math.sin(step * 0.8 + 1))
    const cloud = polygon([...upper, ...lower.reverse()])
    const bolt = polygon([
        [x0 + 800, 640],
        [x0 + 740, 880],
        [x0 + 790, 880],
        [x0 + 700, 1180],
        [x0 + 760, 930],
        [x0 + 712, 930],
        [x0 + 760, 640],
    ])
    const drops = Array.from({ length: 8 + Math.round(intensity * 10) }, () => ({
        x: x0 + random() * WIDTH,
        offset: random() * 800,
        speed: 0.45 + random() * 0.25,
    }))

    return (timeMs) => {
        const shown = visibility(context, timeMs)
        const since = timeMs - place.arriveMs - 400
        const cycle = since > 0 ? since % 2600 : 2600
        // Each flash ramps over a few samples rather than cutting in, so it reads as light and not as a pop.
        const flash = cycle < 150 ? cycle / 150 : cycle < 350 ? 1 : clamp01(1 - (cycle - 350) / 550)
        const shapes: Shapes = {
            [`${key}-rim`]: path(40, cloud, '#8e8fc4', shown, { translateY: -10 }),
            [`${key}-cloud`]: path(41, cloud, '#2a2b42', shown),
            [`${key}-bolt`]: path(30, bolt, '#f2bd3a', shown * entrance(context, timeMs, 300) * (0.25 + 0.75 * flash)),
        }
        drops.forEach((drop, index) => {
            const fall = ((timeMs * drop.speed + drop.offset) % 800) / 800
            // A drop fades at both ends of its fall, so wrapping back to the top is never seen.
            shapes[`${key}-rain-${index}`] = rect(
                31,
                drop.x,
                640 + fall * 800,
                3,
                54,
                '#c9cbe6',
                shown * 0.45 * Math.sin(Math.PI * fall)
            )
        })
        return shapes
    }
}

const SEA = ['#63b0c9', '#4494b3', '#2f7697']
const SAIL: PathCommand[] = polygon([
    [46, -24],
    [46, -122],
    [96, -24],
])

function tide(context: SceneContext): Pose {
    const { key, x0, scene, place } = context
    const series = points(scene)
    const peak = Math.max(1, ...series.map((point) => point.value))
    const levelFor = (value: number): number => 1500 - (value / peak) * 640
    const [left, width] = full(x0)
    const last = series.length - 1
    const marked = [...new Set([0, last, Math.floor(last / 2), Math.floor((last * 3) / 4)])].filter(
        (index) => index >= 0
    )
    const marks: { y: number; label: string }[] = []
    for (const index of marked) {
        const y = levelFor(series[index].value)
        if (marks.every((mark) => Math.abs(mark.y - y) > 38)) {
            marks.push({ y, label: `${series[index].label}  ${formatCompact(series[index].value)}` })
        }
    }

    return (timeMs) => {
        const shown = visibility(context, timeMs)
        const risen = EASINGS.easeInOut(clamp01((timeMs - place.arriveMs) / 4500)) * Math.max(0, last)
        const index = Math.min(Math.max(0, last - 1), Math.floor(risen))
        const level = series.length
            ? lerp(levelFor(series[index].value), levelFor(series[Math.min(last, index + 1)].value), risen - index)
            : 1500
        const bob = 6 * Math.sin(timeMs / 600)
        const shapes: Shapes = {
            [`${key}-post`]: rect(36, x0 + 800, 560, 40, GROUND_Y - 550, '#8a5a3c', shown, { radius: 6 }),
            [`${key}-hull`]: rect(31, x0 + 300, -18, 112, 18, '#a5482f', shown, { radius: 6, translateY: level + bob }),
            [`${key}-sail`]: path(31.5, SAIL, '#fff8ec', shown, { translateX: x0 + 300, translateY: level + bob }),
        }
        SEA.forEach((color, band) => {
            const crest = across(
                left,
                width,
                50,
                (step) => level + band * 85 + 14 * Math.sin(step * 0.6 + timeMs / 700 + band * 2)
            )
            shapes[`${key}-sea-${band}`] = path(
                30 + band * 2,
                polygon([...crest, [left + width, GROUND_Y + 10], [left, GROUND_Y + 10]]),
                color,
                shown
            )
        })
        marks.forEach((mark, markIndex) => {
            // A mark shows once the water reaches it.
            const reached = shown * clamp01((mark.y + 30 - level) / 40)
            shapes[`${key}-tick-${markIndex}`] = rect(37, x0 + 772, mark.y - 2, 30, 4, INK_DARK, reached)
            shapes[`${key}-mark-${markIndex}`] = text(38, mark.label, x0 + 760, mark.y + 11, 32, INK_DARK, reached, {
                align: 'right',
            })
        })
        return shapes
    }
}

function fireflies(context: SceneContext): Pose {
    const { key, x0, scene } = context
    const random = seeded(31)
    const series = points(scene)
    const lights = Array.from({ length: 34 }, () => ({
        x: x0 + 60 + random() * (WIDTH - 120),
        y: 560 + random() * 720,
        a: random() * 6,
        b: random() * 6,
        c: random() * 6,
    }))
    const first = series[0]
    const grew = series.length > 1 && series[series.length - 1].value > first.value
    const note = grew ? `up from ${formatCompact(first.value)} in ${first.label}` : ''

    return (timeMs) => {
        const shown = visibility(context, timeMs)
        const shapes: Shapes = {
            [`${key}-note`]: text(63, note, x0 + 84, 458, 30, INK_LIGHT, note ? shown : 0),
            ...tree(`${key}-tree-a`, 30, x0 + 50, 1470, 330, '#1f4a2e', '#255a36', shown),
            ...tree(`${key}-tree-b`, 31, x0 + 190, 1560, 260, '#1f4a2e', '#255a36', shown),
            ...tree(`${key}-tree-c`, 32, x0 + 900, 1500, 360, '#1f4a2e', '#255a36', shown),
            ...tree(`${key}-tree-d`, 33, x0 + 1040, 1560, 300, '#1f4a2e', '#255a36', shown),
        }
        lights.forEach((light, index) => {
            const lit =
                shown * entrance(context, timeMs, index * 90, 600) * (0.6 + 0.4 * Math.sin(timeMs / 500 + light.c))
            const x = light.x + 26 * Math.sin(timeMs / 1700 + light.a)
            const y = light.y + 20 * Math.sin(timeMs / 1300 + light.b)
            shapes[`${key}-glow-${index}`] = circle(40, x, y, 20, 'rgba(255, 238, 150, 0.22)', lit)
            shapes[`${key}-light-${index}`] = circle(41, x, y, 6.5, '#fff2a0', lit)
        })
        return shapes
    }
}

function aurora(context: SceneContext): Pose {
    const { key, x0, scene } = context
    const series = points(scene)
    const peak = Math.max(1, ...series.map((point) => point.value))
    const base = 1345
    const span = WIDTH - 230
    const pitch = span / Math.max(1, series.length)
    const bars = series.map((point, index) => {
        const x = x0 + 140 + index * pitch
        const height = 60 + 660 * (point.value / peak)
        const shape = (grown: number): ShapeDef =>
            ({
                type: 'path',
                layer: 20,
                props: {
                    commands: polygon([
                        [x, base],
                        [x, base - height * grown],
                        [x + pitch * 0.84, base - height * grown],
                        [x + pitch * 0.84, base],
                    ]),
                    gradient: {
                        x0: 0,
                        y0: base - height * grown,
                        x1: 0,
                        y1: base,
                        stops: [
                            { offset: 0, color: '#5cf0b0' },
                            { offset: 1, color: 'rgba(30, 90, 120, 0.3)' },
                        ],
                    },
                    opacity: 1,
                },
            }) as ShapeDef
        // The settled bar is built once, so it stops producing keyframes as soon as it has grown.
        return { shape, settled: shape(1) }
    })

    return (timeMs) => {
        const shown = visibility(context, timeMs)
        const shapes: Shapes = {
            ...tree(`${key}-tree-a`, 30, x0 + 40, 1500, 330, '#1f4a5c', '#27586b', shown),
            ...tree(`${key}-tree-b`, 31, x0 + 990, 1520, 350, '#1f4a5c', '#27586b', shown),
            [`${key}-cabin`]: rect(32, x0 + 760, 1300, 120, 72, '#3a2a2a', shown, { radius: 4 }),
            [`${key}-window`]: rect(33, x0 + 806, 1322, 28, 28, '#f6c453', shown, { radius: 4 }),
        }
        bars.forEach((bar, index) => {
            const grown = entrance(context, timeMs, 200 + index * 120, 900)
            const def = grown >= 1 ? bar.settled : bar.shape(Math.max(0.02, grown))
            shapes[`${key}-bar-${index}`] = {
                ...def,
                props: { ...def.props, opacity: shown * fadeIn(context, timeMs, 200 + index * 120) },
            } as ShapeDef
        })
        return shapes
    }
}

function constellation(context: SceneContext): Pose {
    const { key, x0, scene, place } = context
    const series = points(scene)
    const peak = Math.max(1, ...series.map((point) => point.value))
    const stars = series.map((point, index) => ({
        x: x0 + 130 + (index * (WIDTH - 260)) / Math.max(1, series.length - 1),
        y: 1160 - 430 * (point.value / peak),
        label: `${point.label}  ${formatCompact(point.value)}`,
    }))
    const every = Math.ceil(series.length / 6)
    const line: PathCommand[] = stars.map((star, index) => [index === 0 ? 'M' : 'L', star.x, star.y])
    const drawMs = 2400

    return (timeMs) => {
        const shown = visibility(context, timeMs)
        const drawn = clamp01((timeMs - place.arriveMs - 300) / drawMs)
        const shapes: Shapes = {
            [`${key}-line`]: path(20, line, undefined, stars.length > 1 ? shown : 0, {
                stroke: '#b9b6d6',
                strokeWidth: 3,
                drawn,
            }),
            [`${key}-tent`]: path(
                30,
                polygon([
                    [x0 + 820, GROUND_Y + 2],
                    [x0 + 880, 1480],
                    [x0 + 940, GROUND_Y + 2],
                ]),
                '#f0a830',
                shown
            ),
            [`${key}-door`]: path(
                31,
                polygon([
                    [x0 + 862, GROUND_Y + 2],
                    [x0 + 880, 1515],
                    [x0 + 898, GROUND_Y + 2],
                ]),
                '#7a4a10',
                shown
            ),
        }
        stars.forEach((star, index) => {
            const share = stars.length > 1 ? index / (stars.length - 1) : 0
            const lit = shown * entrance(context, timeMs, 100 + share * drawMs, 400)
            const labelled = index % every === 0 || index === stars.length - 1
            shapes[`${key}-halo-${index}`] = circle(21, star.x, star.y, 22, 'rgba(255, 255, 255, 0.18)', lit)
            shapes[`${key}-star-${index}`] = circle(22, star.x, star.y, 9, INK_LIGHT, lit)
            shapes[`${key}-name-${index}`] = text(
                23,
                star.label,
                star.x + 20,
                star.y - 34,
                28,
                INK_LIGHT,
                labelled ? lit : 0,
                { align: 'right' }
            )
        })
        return shapes
    }
}

export const LANDSCAPES: Record<ScriptScene['type'], (context: SceneContext) => Pose> = {
    ridge,
    river,
    flags,
    dunes,
    storm,
    tide,
    fireflies,
    aurora,
    constellation,
}

/** A scene is shown only when its type is known and its chart holds what that landscape draws. */
export function isPlayable(scene: ScriptScene): boolean {
    if (!(scene.type in LANDSCAPES) || !scene.chart || !scene.headline) {
        return false
    }
    switch (scene.type) {
        case 'flags':
        case 'storm':
            return scene.chart.kind === 'ambient'
        case 'dunes':
            return scene.chart.kind === 'shares' && scene.chart.items.length > 0
        default:
            return scene.chart.kind === 'series' && scene.chart.points.length > 0
    }
}

export function scenePose(context: SceneContext): Pose {
    const landscape = LANDSCAPES[context.scene.type](context)
    return (timeMs) => ({ ...headline(context, timeMs), ...landscape(timeMs) })
}

/** The closing card, in the look of whichever scene came last. */
export function closingPose(
    x0: number,
    place: Place,
    ink: string,
    card: { title: string; value: string; caption: string },
    valueFill: string = BRAND
): Pose {
    const centre = x0 + WIDTH / 2
    return (timeMs) => {
        const shown = clamp01((timeMs - (place.arriveMs - ENTER_BEFORE_MS)) / 900)
        const step = (delayMs: number): { opacity: number; rise: number } => {
            const arrived = EASINGS.easeOut(clamp01((timeMs - place.arriveMs - delayMs) / 700))
            return { opacity: shown * arrived, rise: (1 - arrived) * 40 }
        }
        const [title, value, caption] = [step(0), step(350), step(800)]
        return {
            'closing-title': text(60, card.title, centre, 480, 136, ink, title.opacity, {
                align: 'center',
                fontWeight: 800,
                translateY: title.rise,
            }),
            'closing-value': text(61, card.value, centre, 800, 310, valueFill, value.opacity, {
                align: 'center',
                fontWeight: 800,
                translateY: value.rise,
            }),
            'closing-caption': text(62, card.caption, centre, 950, 52, ink, caption.opacity, {
                align: 'center',
                translateY: caption.rise,
            }),
        }
    }
}
