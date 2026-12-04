import { clamp01, lerp } from '../easing'
import { SLOT, STEP_MS } from './kit'
import type { Script, ScriptLine, ScriptScene } from './types'

export interface Cue {
    index: number
    kind: 'intro' | 'leadIn' | 'narration' | 'outro'
    place: number
    startMs: number
    endMs: number
    text: string
    audio?: string
}

/** A stop on the walk: the intro, one per scene, then the closing card. */
export interface Place {
    index: number
    id: string
    slotX: number
    travelStartMs: number
    arriveMs: number
    leaveMs: number
}

export interface Plan {
    places: Place[]
    cues: Cue[]
    durationMs: number
}

const MIN_TRAVEL_MS = 3200
const MIN_HOLD_MS = 5000
const LINE_GAP_MS = 350

const snap = (ms: number): number => Math.ceil(ms / STEP_MS) * STEP_MS

/** A comfortable reading speed plus a short pause, for lines that have no recording. */
export function lineDuration(line: ScriptLine): number {
    if (line.durationMs && line.durationMs > 0) {
        return line.durationMs
    }
    const words = line.text.split(/\s+/).filter(Boolean).length
    return Math.max(2500, Math.round((words / 2.6) * 1000) + 800)
}

/**
 * Derives every time from the lines and the order of the scenes shown. Nothing is set per scene,
 * so leaving a scene out simply closes the gap.
 */
export function planScript(script: Script, scenes: ScriptScene[]): Plan {
    const places: Place[] = []
    const cues: Cue[] = []
    const say = (kind: Cue['kind'], place: number, startMs: number, line: ScriptLine): number => {
        const endMs = startMs + lineDuration(line)
        cues.push({ index: cues.length, kind, place, startMs, endMs, text: line.text, audio: line.audio })
        return endMs
    }

    let clock = snap(say('intro', 0, 300, script.intro) + 300)
    places.push({ index: 0, id: 'intro', slotX: 0, travelStartMs: 0, arriveMs: 0, leaveMs: clock })

    const travelTo = (place: number, id: string, leadIn: ScriptLine | undefined): Place => {
        const travelStartMs = clock
        const spoken = leadIn ? say('leadIn', place, travelStartMs + 200, leadIn) - travelStartMs : 0
        const arriveMs = travelStartMs + snap(Math.max(MIN_TRAVEL_MS, spoken + 500))
        return { index: place, id, slotX: place * SLOT, travelStartMs, arriveMs, leaveMs: arriveMs }
    }

    scenes.forEach((scene, sceneIndex) => {
        const place = travelTo(sceneIndex + 1, `${sceneIndex + 1}-${scene.type}`, scene.leadIn)
        let end = place.arriveMs + 900 - LINE_GAP_MS
        for (const line of scene.narration) {
            end = say('narration', place.index, end + LINE_GAP_MS, line)
        }
        place.leaveMs = snap(Math.max(place.arriveMs + MIN_HOLD_MS, end + 500))
        clock = place.leaveMs
        places.push(place)
    })

    const closing = travelTo(scenes.length + 1, 'outro', script.outro.leadIn)
    // The last moments are silent so the narrator can come to rest and the piece ends on a still picture.
    closing.leaveMs = snap(say('outro', closing.index, closing.arriveMs + 400, script.outro) + 1800)
    places.push(closing)

    return { places, cues, durationMs: closing.leaveMs }
}

export interface Location {
    from: Place
    to: Place
    /** 0 when leaving `from`, 1 once `to` is reached. Always 1 while holding. */
    progress: number
}

export function locate(plan: Plan, timeMs: number): Location {
    let to = plan.places[0]
    for (const place of plan.places) {
        if (place.travelStartMs <= timeMs) {
            to = place
        }
    }
    if (to.index === 0 || timeMs >= to.arriveMs) {
        return { from: to, to, progress: 1 }
    }
    const from = plan.places[to.index - 1]
    return { from, to, progress: (timeMs - to.travelStartMs) / (to.arriveMs - to.travelStartMs) }
}

/** A gentle ease for travel: it never moves faster than one and a half times its average speed. */
export function glide(progress: number): number {
    const p = clamp01(progress)
    return p * p * (3 - 2 * p)
}

/** The camera stays on a slot during the hold and glides to the next one during travel. */
export function cameraX({ from, to, progress }: Location): number {
    return lerp(from.slotX, to.slotX, glide(progress))
}

/** The cue whose line is up at a time, for captions and voice-over. */
export function activeCue(cues: Cue[], timeMs: number): Cue | undefined {
    return cues.find((cue) => timeMs >= cue.startMs && timeMs < cue.endMs)
}
