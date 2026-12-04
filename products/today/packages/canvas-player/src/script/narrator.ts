import { clamp01, lerp } from '../easing'
import type { PathCommand, Shapes } from '../types'
import { circle, FONT, INK_DARK, path, polygon, rect, text, textWidth, WIDTH } from './kit'
import { cameraX, locate, type Cue, type Plan } from './timing'

const FUR = '#8b3f2a'
const SKIN = '#eba47b'
const OUTLINE = '#2a1712'
const STROKE = { stroke: OUTLINE, strokeWidth: 4 }

/** Where the narrator stands in the frame. It follows the camera, so the ground scrolls under it. */
const STAND_X = 200
const STAND_Y = 1800

const SPIKES: PathCommand[] = (() => {
    const points: [number, number][] = []
    const count = 22
    for (let i = 0; i <= count; i++) {
        const angle = ((-75 - (185 * i) / count) * Math.PI) / 180
        const radius = i % 2 ? 112 : 92
        points.push([-30 + radius * Math.cos(angle), -122 + radius * Math.sin(angle)])
    }
    points.push([-20, -4], [30, -4], [30, -200])
    return polygon(points)
})()

const SHADOW: PathCommand[] = [
    ['M', -100, 6],
    ['C', -100, -2, 100, -2, 100, 6],
    ['C', 100, 14, -100, 14, -100, 6],
    ['Z'],
]

const TAIL: PathCommand[] = polygon([
    [-18, -2],
    [18, -2],
    [-6, 36],
])

const BUBBLE_FONT = 36
const BUBBLE_LINE = 44
const BUBBLE_BOTTOM = 1470

interface BubbleSize {
    width: number
    height: number
}

const bubbleSize = (cue: Cue): BubbleSize => {
    const lines = cue.text.split('\n')
    return {
        width: Math.max(...lines.map((line) => textWidth(line, BUBBLE_FONT))) + 84,
        height: lines.length * BUBBLE_LINE + 48,
    }
}

interface BubbleState extends BubbleSize {
    open: number
    cue: Cue | undefined
    words: number
}

const CHAIN_GAP_MS = 600
const OPEN_MS = 250
const WORDS_MS = 200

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

/** The narrator and its speech bubble: one character for the whole piece, posed from the plan alone. */
export function narratorPose(plan: Plan, timeMs: number): Shapes {
    const location = locate(plan, timeMs)
    const x = cameraX(location) + STAND_X

    const travelMs = location.to.arriveMs - location.to.travelStartMs
    const walking =
        location.from === location.to
            ? 0
            : clamp01(Math.min(location.progress, 1 - location.progress) * (travelMs / 300))
    const stride = Math.sin(timeMs / 140)
    const y = STAND_Y - 8 * Math.abs(stride) * walking

    const cue = plan.cues.find((candidate) => timeMs >= candidate.startMs && timeMs <= candidate.endMs)
    const speaking = cue ? clamp01(Math.min((timeMs - cue.startMs) / 300, (cue.endMs - timeMs) / 300)) : 0
    // Which gesture goes with a line is fixed by the line's position, so every playback moves the same way.
    const gesture = cue ? (cue.index * 7 + 3) % 3 : 0
    const pointing = gesture === 0 ? 0 : speaking
    const mouth = speaking * (3.5 + 3.5 * Math.abs(Math.sin(timeMs / 85)))
    const nod = speaking * 3 * Math.sin(timeMs / 210)

    const at = { translateX: x, translateY: y }
    const head = { translateX: x, translateY: y + nod }
    const swing = 18 * stride * walking

    const bubble = bubbleAt(plan.cues, timeMs)
    const cameraLeft = x - STAND_X
    const left = cameraLeft + (bubble.width > WIDTH - 180 ? (WIDTH - bubble.width) / 2 : 90)
    const top = BUBBLE_BOTTOM - bubble.height
    const lines = bubble.cue?.text.split('\n') ?? []
    const centre = left + bubble.width / 2
    const word = (index: number): Shapes[string] =>
        text(
            93,
            lines[index] ?? '',
            centre,
            top + 24 + 34 + index * BUBBLE_LINE,
            BUBBLE_FONT,
            INK_DARK,
            lines[index] ? bubble.words : 0,
            {
                align: 'center',
                fontFamily: FONT,
            }
        )

    return {
        'max-shadow': path(80, SHADOW, 'rgba(0, 0, 0, 0.18)', 1, { translateX: x, translateY: STAND_Y }),
        'max-spikes': path(81, SPIKES, FUR, 1, { ...at, ...STROKE }),
        'max-arm-back': rect(82, -62, -122, 20, 64, FUR, 1, {
            ...at,
            ...STROKE,
            radius: 10,
            originX: -52,
            originY: -116,
            rotation: swing,
        }),
        'max-foot-back': rect(83, -42, -10, 34, 16, FUR, 1, {
            translateX: x,
            translateY: y - 14 * Math.max(0, stride) * walking,
            ...STROKE,
            radius: 6,
        }),
        'max-foot-front': rect(84, 8, -10, 34, 16, FUR, 1, {
            translateX: x,
            translateY: y - 14 * Math.max(0, -stride) * walking,
            ...STROKE,
            radius: 6,
        }),
        'max-body': rect(85, -54, -152, 108, 148, SKIN, 1, { ...at, ...STROKE, radius: 46 }),
        'max-arm-front': rect(86, 42, -122, 20, 64, FUR, 1, {
            ...at,
            ...STROKE,
            radius: 10,
            originX: 52,
            originY: -116,
            rotation: -swing - 72 * pointing,
        }),
        'max-ear-back': circle(87, -46, -252, 17, SKIN, 1, { ...head, ...STROKE }),
        'max-ear-front': circle(87.5, 46, -252, 17, SKIN, 1, { ...head, ...STROKE }),
        'max-head': circle(88, 0, -202, 64, SKIN, 1, { ...head, ...STROKE }),
        'max-eye-back': circle(88.2, -24, -212, 6.5, OUTLINE, 1, head),
        'max-eye-front': circle(88.4, 24, -212, 6.5, OUTLINE, 1, head),
        'max-snout': circle(88.6, 0, -186, 24, '#f7c9a8', 1, { ...head, stroke: OUTLINE, strokeWidth: 3 }),
        'max-mouth': circle(88.7, 0, -172, mouth, OUTLINE, 1, head),
        'max-nose': circle(88.8, 0, -196, 8, OUTLINE, 1, head),
        'bubble-box': rect(90, left, top, bubble.width, bubble.height, '#ffffff', bubble.open, {
            ...STROKE,
            strokeWidth: 3,
            radius: 20,
        }),
        'bubble-tail': path(91, TAIL, '#ffffff', bubble.open, {
            translateX: x - 10,
            translateY: BUBBLE_BOTTOM,
            ...STROKE,
            strokeWidth: 3,
        }),
        // The box's own bottom edge would cut across the tail, so a patch the colour of the box hides that stretch.
        'bubble-patch': rect(92, x - 25, BUBBLE_BOTTOM - 6, 30, 7, '#ffffff', bubble.open),
        'bubble-line-1': word(0),
        'bubble-line-2': word(1),
    }
}
