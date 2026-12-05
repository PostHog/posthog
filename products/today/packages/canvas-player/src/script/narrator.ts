import { clamp01, lerp } from '../easing'
import type { PathCommand, Shapes } from '../types'
import { circle, FONT, INK_DARK, path, polygon, rect, text, textWidth, WIDTH } from './kit'
import { cameraX, locate, type Cue, type Plan } from './timing'

const FUR = '#8a4029'
const SKIN = '#eea985'
const EAR = '#d98c6d'
const OUTLINE = '#1c1512'
const STROKE = { stroke: OUTLINE, strokeWidth: 5.5 }

/** Where the narrator stands in the frame. It follows the camera, so the ground scrolls under it. */
const STAND_X = 267
const STAND_Y = 1792

/** The quill fan: a toothed dome behind the body with a flat base. */
const FAN: PathCommand[] = (() => {
    const points: [number, number][] = []
    const teeth = 19
    for (let i = 0; i <= teeth * 2; i++) {
        const angle = ((-62 - (144 * i) / (teeth * 2)) * Math.PI) / 180
        const reach = i % 2 ? 1 : 0.925
        points.push([-40 + 138 * reach * Math.cos(angle), -140 + 152 * reach * Math.sin(angle)])
    }
    points.push([-164, -12], [66, -12], [66, -150])
    return polygon(points)
})()

/** Quills drawn as dashes that radiate from the middle of the fan. */
const QUILLS: PathCommand[] = (() => {
    const commands: PathCommand[] = []
    for (let ray = 0; ray < 15; ray++) {
        const angle = ((-72 - ray * 9.2) * Math.PI) / 180
        const offset = ray % 2 ? 0.08 : 0
        for (const start of [0.36, 0.56, 0.76]) {
            const from = start + offset
            const to = from + 0.11
            commands.push(
                ['M', -40 + 138 * from * Math.cos(angle), -140 + 152 * from * Math.sin(angle)],
                ['L', -40 + 138 * to * Math.cos(angle), -140 + 152 * to * Math.sin(angle)]
            )
        }
    }
    return commands
})()

const SHADOW: PathCommand[] = [
    ['M', -143, 2],
    ['C', -143, -15, 93, -15, 93, 2],
    ['C', 93, 19, -143, 19, -143, 2],
    ['Z'],
]

/** An arm hangs down from its shoulder, which is the origin, and ends in a point. */
const ARM: PathCommand[] = polygon([
    [-10, -2],
    [10, -2],
    [10, 54],
    [1, 70],
    [-10, 56],
])

const BROWS: PathCommand[] = [
    ['M', -27, -221],
    ['L', -2, -225],
    ['M', 35, -225],
    ['L', 60, -220],
]
const NOSE: PathCommand[] = polygon([
    [7, -196],
    [25, -196],
    [16, -186],
])
const MOUTH: PathCommand[] = [
    ['M', 16, -187],
    ['L', 16, -170],
    ['M', 5, -168],
    ['L', 27, -168],
]

const TAIL: PathCommand[] = polygon([
    [-22, -3],
    [22, -3],
    [0, 42],
])

const BUBBLE_FONT = 40
const BUBBLE_LINE = 46
const BUBBLE_BOTTOM = 1470

interface BubbleSize {
    width: number
    height: number
}

const bubbleSize = (cue: Cue): BubbleSize => {
    const lines = cue.text.split('\n')
    return {
        width: Math.max(...lines.map((line) => textWidth(line, BUBBLE_FONT))) + 92,
        height: lines.length * BUBBLE_LINE + 54,
    }
}

interface BubbleState extends BubbleSize {
    open: number
    cue: Cue | undefined
    words: number
}

const CHAIN_GAP_MS = 600
const OPEN_MS = 280
const WORDS_MS = 240

/**
 * The bubble opens shortly before a line, grows to its size, and only then do the words fade in. When one
 * line follows another closely it stays open and resizes, with the old words gone before the new ones show.
 */
function bubbleAt(cues: Cue[], timeMs: number): BubbleState {
    for (let i = 0; i < cues.length; i++) {
        const cue = cues[i]
        const previous = cues[i - 1]
        const next = cues[i + 1]
        const chainedBefore = !!previous && cue.startMs - previous.endMs <= CHAIN_GAP_MS
        const chainedAfter = !!next && next.startMs - cue.endMs <= CHAIN_GAP_MS
        const from = chainedBefore ? previous.endMs : cue.startMs - OPEN_MS
        const until = chainedAfter ? cue.endMs : cue.endMs + OPEN_MS
        if (timeMs < from || timeMs >= until) {
            continue
        }
        const size = bubbleSize(cue)
        if (timeMs < cue.startMs) {
            const progress = (timeMs - from) / (cue.startMs - from)
            if (chainedBefore) {
                const old = bubbleSize(previous)
                return {
                    width: lerp(old.width, size.width, progress),
                    height: lerp(old.height, size.height, progress),
                    open: 1,
                    cue,
                    words: 0,
                }
            }
            return {
                width: size.width * (0.5 + 0.5 * progress),
                height: size.height * (0.5 + 0.5 * progress),
                open: progress,
                cue,
                words: 0,
            }
        }
        if (timeMs <= cue.endMs) {
            const words = clamp01(Math.min((timeMs - cue.startMs) / WORDS_MS, (cue.endMs - timeMs) / WORDS_MS))
            return { ...size, open: 1, cue, words }
        }
        const closing = 1 - (timeMs - cue.endMs) / OPEN_MS
        return {
            width: size.width * (0.5 + 0.5 * closing),
            height: size.height * (0.5 + 0.5 * closing),
            open: closing,
            cue,
            words: 0,
        }
    }
    const upcoming = cues.find((cue) => cue.startMs > timeMs)
    return { width: 60, height: 40, open: 0, cue: upcoming, words: 0 }
}

const smooth = (value: number): number => {
    const p = clamp01(value)
    return p * p * (3 - 2 * p)
}

const BLINK_EVERY_MS = 3700
const BLINK_MS = 260

/** The narrator and its speech bubble: one character for the whole piece, posed from the plan alone. */
/** `drawn` is the outlined hedgehog with an outlined bubble. `poster` is the hedgehog doctor, with a soft bubble. */
export type NarratorStyle = 'drawn' | 'poster'

// The poster guide: a hedgehog doctor in the brand illustration's colours, drawn as separate parts so that
// its arms, legs and head can move the way the drawn narrator's do.
const INK = '#320601'
const PELT = '#a26045'
const FACE = '#f7b985'
const SCRUBS = '#5d90bc'
const WHITE = '#ffffff'

/** The mound of quills on the guide's back: a tall rounded hump with a flat base. */
const MOUND: PathCommand[] = [
    ['M', 50, -6],
    ['L', -128, -6],
    ['C', -206, -6, -220, -120, -196, -224],
    ['C', -170, -330, -62, -372, 24, -356],
    ['C', 78, -344, 84, -280, 72, -200],
    ['Z'],
]

/** Quills as short dashes laid along arcs, the way the brand hedgehogs wear them. */
const MOUND_QUILLS: PathCommand[] = (() => {
    const commands: PathCommand[] = []
    for (let ring = 0; ring < 5; ring++) {
        const reach = 0.5 + ring * 0.105
        const count = 7 + ring * 2
        for (let i = 0; i < count; i++) {
            const angle = ((-96 - (118 * (i + (ring % 2) * 0.5)) / count) * Math.PI) / 180
            const cx = -44 + 158 * reach * Math.cos(angle)
            const cy = -150 + 200 * reach * Math.sin(angle)
            // Each dash lies along its arc, not across it.
            const dx = -Math.sin(angle) * 8
            const dy = Math.cos(angle) * 8 * 1.2
            commands.push(['M', cx - dx, cy - dy], ['L', cx + dx, cy + dy])
        }
    }
    return commands
})()

const TUBE: PathCommand[] = [
    ['M', -34, -182],
    ['C', -36, -120, -8, -112, 0, -112],
    ['C', 8, -112, 36, -120, 34, -182],
]
const MUZZLE: PathCommand[] = [['M', -54, -178], ['C', -56, -252, 56, -252, 54, -178], ['Z']]
const DOC_NOSE: PathCommand[] = [['M', -12, -234], ['L', 12, -234], ['L', 0, -220], ['Z']]
const DOC_MOUTH: PathCommand[] = [
    ['M', 0, -220],
    ['L', 0, -210],
    ['M', -16, -208],
    ['Q', -8, -198, 0, -208],
    ['Q', 8, -198, 16, -208],
]

export function narratorPose(plan: Plan, timeMs: number, style: NarratorStyle = 'drawn'): Shapes {
    const location = locate(plan, timeMs)
    const x = cameraX(location) + STAND_X

    const travelMs = location.to.arriveMs - location.to.travelStartMs
    const walking =
        location.from === location.to
            ? 0
            : smooth(Math.min(location.progress, 1 - location.progress) * (travelMs / 500))
    const stride = Math.sin(timeMs / 170)
    const y = STAND_Y - 7 * stride * stride * walking

    const cue = plan.cues.find((candidate) => timeMs >= candidate.startMs && timeMs <= candidate.endMs)
    const speaking = cue ? smooth(Math.min((timeMs - cue.startMs) / 450, (cue.endMs - timeMs) / 450)) : 0
    // Which gesture goes with a line is fixed by the line's position, so every playback moves the same way.
    const gesture = cue ? (cue.index * 7 + 3) % 3 : 0
    const talk = speaking * (0.5 + 0.5 * Math.sin(timeMs / 130))
    const nod = speaking * 2.5 * Math.sin(timeMs / 330)

    // A blink closes the eyes for a moment. The phase comes from the clock, so it is the same on every playback.
    const sinceBlink = timeMs % BLINK_EVERY_MS
    const lids = sinceBlink < BLINK_MS ? Math.sin((Math.PI * sinceBlink) / BLINK_MS) : 0
    const eye = lerp(6.5, 1.5, lids)

    // Arms stay down on the move: a gesture belongs to a line spoken standing still.
    const open = gesture === 2 ? speaking * (1 - walking) : 0
    const point = gesture === 1 ? speaking * (1 - walking) : 0

    const at = { translateX: x, translateY: y }
    const head = { translateX: x, translateY: y + nod }
    // The face turns towards where the walk is heading.
    const face = { translateX: x + 9 * walking, translateY: y + nod }
    const swing = 13 * stride * walking

    const bubble = bubbleAt(plan.cues, timeMs)
    const cameraLeft = x - STAND_X
    const left = cameraLeft + Math.max(30, Math.min(200, WIDTH - 30 - bubble.width))
    // The doctor stands taller than the drawn hedgehog, so its bubble sits higher.
    const bottom = style === 'poster' ? 1420 : BUBBLE_BOTTOM
    const top = bottom - bubble.height
    const lines = bubble.cue?.text.split('\n') ?? []
    const centre = left + bubble.width / 2
    const word = (index: number): Shapes[string] =>
        text(
            93,
            lines[index] ?? '',
            centre,
            top + 27 + 36 + index * BUBBLE_LINE,
            BUBBLE_FONT,
            INK_DARK,
            lines[index] ? bubble.words : 0,
            {
                align: 'center',
                fontFamily: FONT,
            }
        )
    const tailX = x + 38

    if (style === 'poster') {
        const coat = { ...at, stroke: INK, strokeWidth: 6 }
        const arm = (side: -1 | 1, rotation: number): Shapes => {
            const shoulder = { translateX: x + side * 62, translateY: y - 158, originX: 0, originY: 0, rotation }
            const name = side < 0 ? 'back' : 'front'
            return {
                [`doc-sleeve-${name}`]: rect(85 + (side > 0 ? 0.5 : 0), -16, -4, 32, 62, WHITE, 1, {
                    ...shoulder,
                    stroke: INK,
                    strokeWidth: 6,
                    radius: 15,
                }),
                [`doc-paw-${name}`]: circle(85.2 + (side > 0 ? 0.5 : 0), 0, 64, 15, PELT, 1, {
                    ...shoulder,
                    stroke: INK,
                    strokeWidth: 6,
                }),
            }
        }
        const leg = (side: -1 | 1, lift: number): Shapes => {
            const stepping = { translateX: x + side * 30, translateY: y - 12 * lift * walking }
            const name = side < 0 ? 'back' : 'front'
            return {
                [`doc-leg-${name}`]: rect(82, -18, -44, 36, 30, SCRUBS, 1, {
                    ...stepping,
                    stroke: INK,
                    strokeWidth: 6,
                }),
                [`doc-foot-${name}`]: rect(82.5, -22, -20, 46, 20, PELT, 1, {
                    ...stepping,
                    stroke: INK,
                    strokeWidth: 6,
                    radius: 9,
                }),
            }
        }
        return {
            'doc-shadow': path(80, SHADOW, 'rgba(0, 0, 0, 0.2)', 1, { translateX: x, translateY: STAND_Y }),
            'doc-mound': path(81, MOUND, PELT, 1, coat),
            'doc-quills': path(81.5, MOUND_QUILLS, undefined, 1, { ...at, stroke: INK, strokeWidth: 5 }),
            ...leg(-1, Math.max(0, stride)),
            ...leg(1, Math.max(0, -stride)),
            'doc-scrubs': rect(83, -62, -176, 124, 140, SCRUBS, 1, { ...coat, radius: 40 }),
            'doc-coat-back': rect(83.5, -80, -180, 66, 156, WHITE, 1, { ...coat, radius: 22 }),
            'doc-coat-front': rect(83.6, 14, -180, 66, 156, WHITE, 1, { ...coat, radius: 22 }),
            'doc-badge': rect(83.7, -66, -138, 34, 24, '#a9d5f5', 1, { ...at, stroke: INK, strokeWidth: 4, radius: 4 }),
            'doc-pocket': rect(83.8, 28, -92, 38, 36, WHITE, 1, { ...at, stroke: INK, strokeWidth: 5, radius: 8 }),
            'doc-pen': rect(83.75, 44, -106, 8, 22, '#f0a23c', 1, { ...at, stroke: INK, strokeWidth: 3 }),
            // The stethoscope hangs round the neck: a dark tube under a red one, so the red keeps the art's outline.
            'doc-tube-edge': path(84, TUBE, undefined, 1, { ...at, stroke: INK, strokeWidth: 15 }),
            'doc-tube': path(84.1, TUBE, undefined, 1, { ...at, stroke: '#c43625', strokeWidth: 7 }),
            'doc-chestpiece': circle(84.2, 0, -104, 13, '#7fb0d8', 1, { ...at, stroke: INK, strokeWidth: 6 }),
            ...arm(-1, 14 + swing + 46 * open + 6 * point),
            ...arm(1, -14 - swing - 46 * open - 68 * point),
            'doc-ear-back': circle(86, -62, -292, 22, FACE, 1, { ...head, stroke: INK, strokeWidth: 6 }),
            'doc-ear-back-inner': circle(86.2, -62, -292, 10, '#c43625', 1, head),
            'doc-ear-front': circle(86.4, 62, -292, 22, FACE, 1, { ...head, stroke: INK, strokeWidth: 6 }),
            'doc-ear-front-inner': circle(86.6, 62, -292, 10, '#c43625', 1, head),
            'doc-head': rect(87, -80, -306, 160, 136, FACE, 1, { ...head, stroke: INK, strokeWidth: 6, radius: 62 }),
            'doc-muzzle': path(88, MUZZLE, '#c9956a', 1, { ...face, stroke: INK, strokeWidth: 6 }),
            'doc-brow-back': rect(88.2, -52, -262, 36, 13, PELT, 1, {
                ...face,
                stroke: INK,
                strokeWidth: 4,
                radius: 4,
            }),
            'doc-brow-front': rect(88.3, 16, -262, 36, 13, PELT, 1, {
                ...face,
                stroke: INK,
                strokeWidth: 4,
                radius: 4,
            }),
            'doc-eye-back': rect(88.4, -42, -240 - eye, 15, eye * 2.2, INK, 1, { ...face, radius: Math.min(7.5, eye) }),
            'doc-eye-front': rect(88.5, 27, -240 - eye, 15, eye * 2.2, INK, 1, { ...face, radius: Math.min(7.5, eye) }),
            'doc-nose': path(88.7, DOC_NOSE, PELT, 1, { ...face, stroke: INK, strokeWidth: 4 }),
            'doc-mouth': path(88.8, DOC_MOUTH, undefined, 1, { ...face, stroke: INK, strokeWidth: 5 }),
            'doc-voice': circle(88.9, 0, -196, 1 + 5 * talk, INK, speaking, face),
            'bubble-shadow': rect(89, left, top + 10, bubble.width, bubble.height, 'rgba(0, 0, 0, 0.16)', bubble.open, {
                radius: 34,
            }),
            'bubble-box': rect(90, left, top, bubble.width, bubble.height, '#ffffff', bubble.open, { radius: 34 }),
            'bubble-tail': path(91, TAIL, '#ffffff', bubble.open, { translateX: tailX, translateY: bottom - 2 }),
            'bubble-line-1': word(0),
            'bubble-line-2': word(1),
        }
    }

    return {
        'max-shadow': path(80, SHADOW, '#c9c9c9', 1, { translateX: x, translateY: STAND_Y }),
        'max-fan': path(81, FAN, FUR, 1, { ...at, ...STROKE }),
        'max-quills': path(81.5, QUILLS, undefined, 1, { ...at, stroke: OUTLINE, strokeWidth: 4 }),
        'max-foot-back': rect(82, -42, -24, 27, 24, FUR, 1, {
            translateX: x,
            translateY: y - 12 * Math.max(0, stride) * walking,
            ...STROKE,
        }),
        'max-foot-front': rect(83, 12, -24, 27, 24, FUR, 1, {
            translateX: x,
            translateY: y - 12 * Math.max(0, -stride) * walking,
            ...STROKE,
        }),
        'max-body': rect(84, -69, -164, 137, 144, SKIN, 1, { ...at, ...STROKE, radius: 54 }),
        'max-arm-back': path(85, ARM, FUR, 1, {
            translateX: x - 36,
            translateY: y - 128,
            ...STROKE,
            rotation: 17 + swing + 50 * open + 8 * point,
        }),
        'max-arm-front': path(85.5, ARM, FUR, 1, {
            translateX: x + 61,
            translateY: y - 128,
            ...STROKE,
            rotation: -21 - swing - 44 * open - 62 * point,
        }),
        'max-ear-back': circle(86, -39, -247, 18, SKIN, 1, { ...head, ...STROKE }),
        'max-ear-back-inner': circle(86.2, -39, -247, 9, EAR, 1, head),
        'max-ear-front': circle(86.4, 53, -249, 18, SKIN, 1, { ...head, ...STROKE }),
        'max-ear-front-inner': circle(86.6, 53, -249, 9, EAR, 1, head),
        'max-head': rect(87, -57, -250, 132, 103, SKIN, 1, { ...head, ...STROKE, radius: 50 }),
        'max-brows': path(88, BROWS, undefined, 1, { ...face, stroke: OUTLINE, strokeWidth: 5.5 }),
        'max-eye-back': rect(88.2, -13 - 6.5, -211 - eye, 13, eye * 2, OUTLINE, 1, { ...face, radius: eye }),
        'max-eye-front': rect(88.4, 46 - 6.5, -211 - eye, 13, eye * 2, OUTLINE, 1, { ...face, radius: eye }),
        'max-muzzle': circle(88.6, 16, -178, 30, SKIN, 1, { ...face, ...STROKE }),
        'max-nose': path(88.7, NOSE, OUTLINE, 1, { ...face, stroke: OUTLINE, strokeWidth: 3 }),
        'max-mouth': path(88.8, MOUTH, undefined, 1, { ...face, stroke: OUTLINE, strokeWidth: 4.5 }),
        'max-voice': circle(88.9, 16, -165, 1 + 4 * talk, OUTLINE, speaking, face),
        'bubble-box': rect(90, left, top, bubble.width, bubble.height, '#ffffff', bubble.open, {
            ...STROKE,
            radius: 24,
        }),
        'bubble-tail': path(91, TAIL, '#ffffff', bubble.open, {
            translateX: tailX,
            translateY: BUBBLE_BOTTOM,
            ...STROKE,
        }),
        // The box's own bottom edge would cut across the tail, so a patch the colour of the box hides that stretch.
        'bubble-patch': rect(92, tailX - 18, BUBBLE_BOTTOM - 8, 36, 8.5, '#ffffff', bubble.open),
        'bubble-line-1': word(0),
        'bubble-line-2': word(1),
    }
}
