import { mixColor } from '../color'
import { clamp01, EASINGS, lerp } from '../easing'
import { formatCompact } from '../format'
import type { PathCommand, ShapeDef, Shapes } from '../types'
import {
    across,
    entrance,
    EXIT_AFTER_MS,
    fadeIn,
    full,
    LANDSCAPES,
    points,
    visibility,
    type Pose,
    type SceneContext,
} from './content'
import { circle, FONT, GROUND_Y, INK_DARK, INK_LIGHT, path, polygon, rect, text, textWidth, WIDTH } from './kit'
import { flat, hills, profile, profileAt, ridgeProfile, type Look } from './looks'
import type { Theme } from './theme'
import type { ScriptScene } from './types'

const MONO = 'ui-monospace, "SF Mono", Menlo, Consolas, monospace'
const WHITE = '#ffffff'

/** One bright ground per scene, each with the darker shade its land is cut from. */
const GROUNDS = {
    blue: ['#1490E8', '#106FB2'],
    cobalt: ['#0457FF', '#0045D1'],
    violet: ['#6D4FFF', '#512EFF'],
    purple: ['#A737D2', '#8927AF'],
    tangerine: ['#FF5C1C', '#E04A0E'],
    coral: ['#FF474D', '#D92B31'],
} as const

const NO_SUN = { sunFill: 'rgba(255, 255, 255, 0)', halo: 'rgba(255, 255, 255, 0)' }

function ground(name: keyof typeof GROUNDS, extra: Partial<Look> = {}): Look {
    const [bright, shade] = GROUNDS[name]
    return {
        sky: bright,
        land: shade,
        ground: mixColor(shade, '#000000', 0.28),
        ink: WHITE,
        sunX: 870,
        sunY: 680,
        sunRadius: 74,
        sunFill: 'rgba(255, 255, 255, 0.92)',
        halo: 'rgba(255, 255, 255, 0.18)',
        stars: 0,
        profile: flat(),
        ...extra,
    }
}

/** Where a value sits on the trail: months run left to right, and more is higher. */
const TRAIL = { left: 150, right: WIDTH - 150, low: 1170, climb: 440 }

function trailPoints(values: number[]): [number, number][] {
    const peak = Math.max(1, ...values)
    return values.map((value, index) => [
        values.length > 1 ? lerp(TRAIL.left, TRAIL.right, index / (values.length - 1)) : WIDTH / 2,
        TRAIL.low - TRAIL.climb * (value / peak),
    ])
}

/** The hillside the trail climbs: the land follows the line, so the chart is the landscape. */
function trailProfile(values: number[]): number[] {
    const camps = trailPoints(values)
    return profile((u) => {
        const x = u * WIDTH
        if (camps.length < 2 || x <= camps[0][0]) {
            return (camps[0]?.[1] ?? TRAIL.low) + 34
        }
        for (let i = 1; i < camps.length; i++) {
            if (x <= camps[i][0]) {
                return lerp(camps[i - 1][1], camps[i][1], (x - camps[i - 1][0]) / (camps[i][0] - camps[i - 1][0])) + 34
            }
        }
        return camps[camps.length - 1][1] + 34
    })
}

function lookFor(scene: ScriptScene): Look {
    const values = points(scene).map((point) => point.value)
    switch (scene.type) {
        case 'ridge':
            return ground('cobalt', { ...NO_SUN, profile: ridgeProfile(values) })
        case 'river':
            return ground('blue', { profile: hills(7, 1040, 120), sunX: 880, sunY: 640 })
        case 'flags':
            return ground('tangerine', { profile: hills(11, 1200, 115), sunX: 880, sunY: 650 })
        case 'dunes':
            return ground('purple', NO_SUN)
        case 'storm':
            return ground('coral', { ...NO_SUN, profile: hills(3, 1180, 60) })
        case 'tide':
            return ground('cobalt', { sunX: 250, sunY: 690 })
        case 'fireflies':
            return ground('purple', { profile: hills(13, 1265, 50), sunX: 900, sunY: 640, sunRadius: 60, stars: 0.5 })
        case 'aurora':
            // Snow, so the columns of light have something pale to rise from.
            return ground('violet', {
                ...NO_SUN,
                land: '#F1EEFF',
                ground: '#D6CEFF',
                profile: hills(17, 1330, 26),
                stars: 0.7,
            })
        case 'constellation':
            return ground('tangerine', { profile: trailProfile(values), sunX: 215, sunY: 700 })
    }
}

/** The poster's headline runs lower than the nature one, so borrowed shapes near it move down by this much. */
const LOWERED: [RegExp, number][] = [
    [/-note$/, 62],
    [/-cloud-\d+-[abc]$/, 110],
    [/-(rim|cloud)$/, 80],
]

/** A nature landscape redrawn in the poster's colours: the shapes and their motion stay, only the paint changes. */
function recolour(pose: Pose, colours: Record<string, string>): Pose {
    return (timeMs) => {
        const painted: Shapes = {}
        for (const [id, def] of Object.entries(pose(timeMs))) {
            const props = def.props as { fill?: string; stroke?: string; translateY?: number }
            const fill = props.fill ? colours[props.fill] : undefined
            const stroke = props.stroke ? colours[props.stroke] : undefined
            const lowered = LOWERED.find(([pattern]) => pattern.test(id))?.[1]
            painted[id] =
                fill || stroke || lowered
                    ? ({
                          ...def,
                          props: {
                              ...def.props,
                              ...(fill ? { fill } : {}),
                              ...(stroke ? { stroke } : {}),
                              ...(lowered ? { translateY: (props.translateY ?? 0) + lowered } : {}),
                          },
                      } as ShapeDef)
                    : def
        }
        return painted
    }
}

function headline(context: SceneContext, timeMs: number): Shapes {
    const { key, x0, scene, place } = context
    const shown = visibility(context, timeMs)
    const counted = EASINGS.easeOut(clamp01((timeMs - (place.arriveMs - 200)) / 2200))
    return {
        [`${key}-label`]: text(60, scene.headline.label.toUpperCase(), x0 + 72, 228, 33, WHITE, shown * 0.9, {
            fontFamily: MONO,
            fontWeight: 500,
        }),
        [`${key}-value`]: {
            type: 'number',
            layer: 61,
            props: {
                value: scene.headline.value * counted,
                format: scene.headline.format,
                x: x0 + 64,
                y: 396,
                fontSize: 172,
                fontWeight: 800,
                fontFamily: FONT,
                fill: WHITE,
                opacity: shown,
            },
        },
        [`${key}-caption`]: text(62, scene.headline.caption, x0 + 72, 468, 40, WHITE, shown, { fontWeight: 600 }),
    }
}

/** A dashed line as its own short strokes, since the renderer keeps its dash pattern for drawing a line on. */
function dashes(from: [number, number], to: [number, number], dash: number, gap: number): PathCommand[] {
    const length = Math.hypot(to[0] - from[0], to[1] - from[1])
    const commands: PathCommand[] = []
    for (let at = 0; at < length; at += dash + gap) {
        const start = at / length
        const end = Math.min(1, (at + dash) / length)
        commands.push(
            ['M', lerp(from[0], to[0], start), lerp(from[1], to[1], start)],
            ['L', lerp(from[0], to[0], end), lerp(from[1], to[1], end)]
        )
    }
    return commands
}

/** A line or area chart as a mountain ridge: altitude is the value, and the lake shore carries the months. */
function ridge(context: SceneContext): Pose {
    const { key, x0, scene, look } = context
    const series = points(scene)
    const values = series.map((point) => point.value)
    const low = Math.min(...values) * 0.7
    const span = Math.max(...values) - low || 1
    const valueAt = (y: number): number => low + ((1010 - y) / 370) * span
    const crest: [number, number][] = look.profile.map((height, index) => [
        x0 + (index * WIDTH) / (look.profile.length - 1),
        height,
    ])
    const outline: PathCommand[] = crest.map(([x, y], index) => [index === 0 ? 'M' : 'L', x, y])
    const shore = 1150
    const [left, width] = full(x0)
    const mirrored = polygon([
        [left, shore],
        ...crest.map(([x, y]): [number, number] => [x, shore + (shore - y) * 0.5]),
        [left + width, shore],
    ])
    const far = polygon([
        [x0, shore],
        ...crest.map(([x, y], index): [number, number] => [x, y + 70 + 40 * Math.sin(index * 0.9)]),
        [x0 + WIDTH, shore],
    ])
    const scale = [730, 860, 990].map((y) => ({
        y,
        line: dashes([x0 + 72, y], [x0 + WIDTH - 72, y], 10, 16),
        label: formatCompact(valueAt(y)),
    }))
    // A tick where each month starts, read from labels such as "Jul 30".
    const months = series
        .map((point, index) => ({ month: point.label.split(' ')[0], u: index / Math.max(1, series.length - 1) }))
        .filter((entry, index, all) => index === 0 || entry.month !== all[index - 1].month)
    const highlight = scene.chart.kind === 'series' ? scene.chart.highlight : undefined
    const u = highlight && series.length > 1 ? highlight.index / (series.length - 1) : 0.5
    const flagX = x0 + u * WIDTH
    const flagY = profileAt(look.profile, u)
    const pillWidth = highlight ? textWidth(highlight.label, 30) + 48 : 0
    const pillX = u > 0.5 ? flagX - pillWidth : flagX

    return (timeMs) => {
        const shown = visibility(context, timeMs)
        const shapes: Shapes = {
            [`${key}-far`]: path(9, far, WHITE, shown * 0.16),
            [`${key}-crest`]: path(12, outline, undefined, shown, {
                stroke: WHITE,
                strokeWidth: 6,
                drawn: clamp01((timeMs - context.place.arriveMs - 300) / 2200),
            }),
            [`${key}-lake`]: rect(
                20,
                left,
                shore,
                width,
                GROUND_Y - shore + 10,
                mixColor(look.sky, WHITE, 0.16),
                shown
            ),
            [`${key}-mirror`]: path(20.5, mirrored, look.land, shown * 0.4),
            [`${key}-shore`]: rect(21, left, shore - 2, width, 4, WHITE, shown * 0.85),
        }
        scale.forEach((mark, index) => {
            const drawn = shown * fadeIn(context, timeMs, 200 + index * 200, 400)
            shapes[`${key}-level-${index}`] = path(11, mark.line, undefined, drawn * 0.4, {
                stroke: WHITE,
                strokeWidth: 3,
            })
            shapes[`${key}-level-label-${index}`] = text(
                13,
                mark.label,
                x0 + WIDTH - 72,
                mark.y - 12,
                27,
                WHITE,
                drawn * 0.8,
                { align: 'right' }
            )
        })
        months.forEach((entry, index) => {
            const x = x0 + 24 + entry.u * (WIDTH - 48)
            shapes[`${key}-tick-${index}`] = rect(22, x - 1.5, shore, 3, 16, WHITE, shown * 0.85)
            shapes[`${key}-month-${index}`] = text(23, entry.month[0], x, shore + 50, 27, WHITE, shown * 0.85, {
                align: 'center',
            })
        })
        if (highlight) {
            const planted = entrance(context, timeMs, 1400) * shown
            const rise = (1 - entrance(context, timeMs, 1400)) * 40
            shapes[`${key}-pole`] = rect(24, flagX - 3, flagY - 110, 6, 110, WHITE, planted, { translateY: rise })
            shapes[`${key}-summit`] = circle(24.5, flagX, flagY, 12, WHITE, planted)
            shapes[`${key}-pill`] = rect(25, pillX, flagY - 116, pillWidth, 58, WHITE, planted, {
                translateY: rise,
                radius: 12,
            })
            shapes[`${key}-pill-text`] = text(26, highlight.label, pillX + 24, flagY - 76, 30, look.sky, planted, {
                translateY: rise,
            })
        }
        return shapes
    }
}

/** A bar chart as columns of light: each value is a column rising from the snow, the tallest in full white. */
function columns(context: SceneContext): Pose {
    const { key, x0, scene } = context
    const series = points(scene)
    const peak = Math.max(1, ...series.map((point) => point.value))
    const tallest = series.findIndex((point) => point.value === peak)
    const base = 1190
    const pitch = (WIDTH - 150) / Math.max(1, series.length)
    const every = Math.ceil(series.length / 4)
    const bars = series.map((point, index) => {
        const x = x0 + 75 + index * pitch
        const height = 40 + 540 * (point.value / peak)
        const bright = index === tallest
        const shape = (grown: number): ShapeDef =>
            ({
                type: 'path',
                layer: 20,
                props: {
                    commands: polygon([
                        [x + 5, base],
                        [x + 5, base - height * grown],
                        [x + pitch - 5, base - height * grown],
                        [x + pitch - 5, base],
                    ]),
                    gradient: {
                        x0: 0,
                        y0: base - height * grown,
                        x1: 0,
                        y1: base,
                        stops: [
                            { offset: 0, color: bright ? WHITE : 'rgba(255, 255, 255, 0.75)' },
                            { offset: 1, color: bright ? 'rgba(255, 255, 255, 0.4)' : 'rgba(255, 255, 255, 0.08)' },
                        ],
                    },
                    opacity: 1,
                },
            }) as ShapeDef
        return {
            shape,
            settled: shape(1),
            x: x + pitch / 2,
            top: base - height,
            value: formatCompact(point.value),
            label: point.label[0],
            named: index === tallest || index % every === 0,
        }
    })

    return (timeMs) => {
        const shown = visibility(context, timeMs)
        const shapes: Shapes = {}
        bars.forEach((bar, index) => {
            const grown = entrance(context, timeMs, 200 + index * 110, 900)
            const def = grown >= 1 ? bar.settled : bar.shape(Math.max(0.02, grown))
            const lit = shown * fadeIn(context, timeMs, 200 + index * 110)
            shapes[`${key}-bar-${index}`] = { ...def, props: { ...def.props, opacity: lit } } as ShapeDef
            shapes[`${key}-month-${index}`] = text(21, bar.label, bar.x, base + 44, 27, WHITE, shown * 0.85, {
                align: 'center',
            })
            shapes[`${key}-value-${index}`] = text(
                22,
                bar.value,
                bar.x,
                bar.top - 18,
                28,
                WHITE,
                bar.named ? shown * fadeIn(context, timeMs, 1000 + index * 110, 400) : 0,
                { align: 'center' }
            )
        })
        return shapes
    }
}

/** Parts of a whole as strata: each layer is a part, as deep as its share, with the largest in white. */
function strata(context: SceneContext): Pose {
    const { key, x0, scene, look } = context
    const items = scene.chart.kind === 'shares' ? scene.chart.items.slice(0, 4) : []
    const total = items.reduce((sum, item) => sum + item.share, 0) || 1
    const depth = 1240 - 620
    const raw = items.map((item) => Math.max(110, (depth * item.share) / total))
    const fit = depth / (raw.reduce((sum, value) => sum + value, 0) || 1)
    const [left, width] = full(x0)
    let top = 620
    const layers = items.map((item, index) => {
        const crest = across(left, width, 58, (step) => top + 20 * Math.sin(step * 0.7 + index * 1.9))
        const layer = {
            top,
            // The layers fade from white towards the ground, so the order of size reads at a glance.
            fill: mixColor(WHITE, look.sky, [0, 0.42, 0.62, 0.78][index]),
            ink: index < 2 ? look.land : WHITE,
            name: item.label,
            share: `${Math.round(item.share)}%`,
            outline: polygon([...crest, [left + width, GROUND_Y + 10], [left, GROUND_Y + 10]]),
        }
        top += raw[index] * fit
        return layer
    })

    return (timeMs) => {
        const shown = visibility(context, timeMs)
        const shapes: Shapes = {}
        layers.forEach((layer, index) => {
            const arrived = entrance(context, timeMs, 200 + index * 380, 800)
            const rise = (1 - arrived) * 50
            shapes[`${key}-layer-${index}`] = path(20 + index, layer.outline, layer.fill, shown * arrived, {
                translateY: rise,
            })
            shapes[`${key}-name-${index}`] = text(
                40 + index,
                layer.name,
                x0 + 84,
                layer.top + 86,
                40,
                layer.ink,
                shown * arrived,
                { translateY: rise }
            )
            shapes[`${key}-share-${index}`] = text(
                45 + index,
                layer.share,
                x0 + WIDTH - 84,
                layer.top + 86,
                40,
                layer.ink,
                shown * arrived,
                { translateY: rise, align: 'right' }
            )
        })
        return shapes
    }
}

const TENT: PathCommand[] = polygon([
    [-24, -20],
    [0, -60],
    [24, -20],
])
const PENNANT: PathCommand[] = polygon([
    [0, -92],
    [-60, -74],
    [0, -56],
])

/** A line chart as a trail up a hillside: every point is a camp, and a flag stands at the last one. */
function trail(context: SceneContext): Pose {
    const { key, x0, scene } = context
    const series = points(scene)
    const camps = trailPoints(series.map((point) => point.value)).map(([x, y]): [number, number] => [x0 + x, y])
    const path0: PathCommand[] = camps.slice(1).flatMap((camp, index) => dashes(camps[index], camp, 4, 20))
    const every = Math.ceil(series.length / 6)
    const last = camps.length - 1

    return (timeMs) => {
        const shown = visibility(context, timeMs)
        const shapes: Shapes = {
            [`${key}-trail`]: path(20, path0, undefined, shown * fadeIn(context, timeMs, 300, 900), {
                stroke: WHITE,
                strokeWidth: 8,
            }),
        }
        camps.forEach(([x, y], index) => {
            const reached = shown * entrance(context, timeMs, 300 + (index / Math.max(1, last)) * 2000, 400)
            const top = index === last
            const named = top || index % every === 0
            shapes[`${key}-camp-${index}`] = circle(22, x, y, top ? 17 : 13, WHITE, reached)
            shapes[`${key}-tent-${index}`] = path(21, top ? PENNANT : TENT, WHITE, reached * (top ? 1 : 0.6), {
                translateX: x,
                translateY: y,
            })
            shapes[`${key}-pole-${index}`] = rect(21.5, x - 3, y - 92, 6, 92, WHITE, top ? reached : 0)
            shapes[`${key}-name-${index}`] = text(
                23,
                `${series[index].label} ${formatCompact(series[index].value)}`,
                top ? x + 10 : x + 34,
                top ? y - 112 : y + 52,
                28,
                WHITE,
                named ? reached : 0,
                {
                    align: top ? 'right' : 'left',
                }
            )
        })
        return shapes
    }
}

const tint = (look: Look, towardsWhite: number): string => mixColor(look.sky, WHITE, towardsWhite)

/** The landscapes that carry no chart of their own keep their nature shapes and take the poster's paint. */
function borrowed(context: SceneContext): Pose {
    const { look, scene } = context
    const pose = LANDSCAPES[scene.type](context)
    switch (scene.type) {
        case 'river':
            return recolour(pose, {
                '#56a8dc': WHITE,
                '#2f7d5b': look.ground,
                '#2c6b50': look.ground,
                '#4fb983': look.land,
                '#6b4a34': look.ground,
                [INK_DARK]: WHITE,
            })
        case 'flags':
            return recolour(pose, {
                [INK_DARK]: WHITE,
                '#f0a830': tint(look, 0.55),
                '#eb4b0d': WHITE,
                '#2f54eb': tint(look, 0.7),
                '#5b1ea8': tint(look, 0.4),
                '#4a8f86': tint(look, 0.85),
            })
        case 'storm':
            return recolour(pose, { '#8e8fc4': WHITE, '#2a2b42': look.ground, '#f2bd3a': '#FFDCA3', '#c9cbe6': WHITE })
        case 'tide':
            return recolour(pose, {
                '#63b0c9': tint(look, 0.5),
                '#4494b3': tint(look, 0.32),
                '#2f7697': tint(look, 0.16),
                '#8a5a3c': look.ground,
                '#a5482f': look.ground,
                '#fff8ec': WHITE,
                [INK_DARK]: WHITE,
            })
        case 'fireflies':
            return recolour(pose, {
                '#1f4a2e': look.ground,
                '#255a36': look.land,
                '#6b4a34': look.ground,
                'rgba(255, 238, 150, 0.22)': 'rgba(255, 255, 255, 0.25)',
                '#fff2a0': WHITE,
                [INK_LIGHT]: WHITE,
            })
        default:
            return pose
    }
}

const CHARTS: Partial<Record<ScriptScene['type'], (context: SceneContext) => Pose>> = {
    ridge,
    aurora: columns,
    dunes: strata,
    constellation: trail,
}

export const posterTheme: Theme = {
    lookFor,
    opening: () => ground('blue', { profile: hills(21, 1230, 80), sunX: 860, sunY: 960 }),
    // The walk ends on the ground it opened on, with nothing behind the card.
    closing: () => ground('blue', { ...NO_SUN, profile: hills(21, 1230, 80) }),
    scenePose: (context) => {
        const landscape = (CHARTS[context.scene.type] ?? borrowed)(context)
        return (timeMs) => ({ ...headline(context, timeMs), ...landscape(timeMs) })
    },
    coverPose: (place, script) => (timeMs) => {
        const shown = clamp01((place.leaveMs + EXIT_AFTER_MS - timeMs) / EXIT_AFTER_MS)
        return {
            'cover-label': text(60, 'YOUR YEAR IN POSTHOG', place.slotX + 72, 228, 33, WHITE, shown * 0.9, {
                fontFamily: MONO,
                fontWeight: 500,
            }),
            'cover-year': text(61, String(script.year), place.slotX + 60, 500, 300, WHITE, shown, { fontWeight: 800 }),
        }
    },
    narrator: 'poster',
    grass: false,
    closingValue: WHITE,
}
