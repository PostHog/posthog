import { EASINGS } from '../easing'
import type { Camera, PathCommand, Reel, ReelScene, Shapes } from '../types'
import { closingPose, ENTER_BEFORE_MS, EXIT_AFTER_MS, isPlayable, scenePose } from './content'
import { BLEED, circle, GROUND_Y, HEIGHT, path, PROFILE_POINTS, rect, seeded, STEP_MS, WIDTH } from './kit'
import { lookFor, mixLook, openingLook, type Look } from './looks'
import { narratorPose } from './narrator'
import { sampleTracks, type Track } from './sampler'
import { cameraX, locate, planScript, type Cue, type Place, type Plan } from './timing'
import type { Script } from './types'

export interface CompiledScript {
    reel: Reel
    /** Every spoken line with its start and end, for captions and for keeping voice-over in step. */
    cues: Cue[]
    places: Place[]
    durationMs: number
}

function landCommands(left: number, heights: number[]): PathCommand[] {
    const commands: PathCommand[] = [
        ['M', left - BLEED, HEIGHT + BLEED],
        ['L', left - BLEED, heights[0]],
    ]
    heights.forEach((height, index) => commands.push(['L', left + (index * WIDTH) / (PROFILE_POINTS - 1), height]))
    commands.push(
        ['L', left + WIDTH + BLEED, heights[heights.length - 1]],
        ['L', left + WIDTH + BLEED, HEIGHT + BLEED],
        ['Z']
    )
    return commands
}

/** A toothed edge along the whole strip of world. It holds still, so it scrolls past as the narrator walks. */
function grassCommands(worldWidth: number): PathCommand[] {
    const commands: PathCommand[] = [['M', -BLEED * 2, GROUND_Y + 4]]
    for (let x = -BLEED * 2; x < worldWidth + BLEED * 2; x += 44) {
        commands.push(['L', x + 10, GROUND_Y + 4], ['L', x + 16, GROUND_Y - 16], ['L', x + 22, GROUND_Y + 4])
    }
    commands.push(['Z'])
    return commands
}

/** The backdrop every scene shares. Its colours and land blend between neighbours, which is the transition. */
function backdropTrack(plan: Plan, looks: Look[]): Track {
    const random = seeded(2026)
    const stars = Array.from({ length: 36 }, () => ({
        x: random() * WIDTH,
        y: random() * 1100,
        radius: 2 + random() * 2.5,
        glow: 0.4 + 0.6 * random(),
    }))
    const grass = grassCommands(plan.places[plan.places.length - 1].slotX + WIDTH)
    const settled = new Map<number, PathCommand[]>()

    return {
        startMs: 0,
        endMs: plan.durationMs,
        pose: (timeMs) => {
            const location = locate(plan, timeMs)
            const left = cameraX(location)
            const holding = location.from === location.to
            const look = mixLook(
                looks[location.from.index],
                looks[location.to.index],
                EASINGS.easeInOut(location.progress)
            )
            let land = holding ? settled.get(location.to.index) : undefined
            if (!land) {
                land = landCommands(left, look.profile)
                if (holding) {
                    settled.set(location.to.index, land)
                }
            }
            const shapes: Shapes = {
                sky: rect(0, left - BLEED, -BLEED, WIDTH + BLEED * 2, HEIGHT + BLEED * 2, look.sky),
                halo: circle(2, left + look.sunX, look.sunY, 104, look.halo),
                sun: circle(3, left + look.sunX, look.sunY, 56, look.sunFill),
                land: path(10, land, look.land),
                ground: rect(70, left - BLEED, GROUND_Y, WIDTH + BLEED * 2, HEIGHT - GROUND_Y + BLEED, look.ground),
                grass: path(71, grass, look.ground),
            }
            stars.forEach((star, index) => {
                shapes[`star-${index}`] = circle(
                    1,
                    left + star.x,
                    star.y,
                    star.radius,
                    '#ffffff',
                    look.stars * star.glow
                )
            })
            return shapes
        },
    }
}

/**
 * Compiles a script into a reel by sampling. Every slot in space and time comes from the index among the
 * scenes actually shown, so any scene can be left out and its neighbours still meet cleanly.
 */
export function compileScript(script: Script): CompiledScript {
    const scenes = script.scenes.filter(isPlayable)
    const plan = planScript(script, scenes)
    const sceneLooks = scenes.map(lookFor)
    const lastLook = sceneLooks[sceneLooks.length - 1]
    // One look per place: the opening has no landscape yet, and the closing card keeps the last scene's look.
    const looks = [openingLook(sceneLooks[0]), ...sceneLooks, lastLook ?? openingLook(undefined)]

    const tracks: Track[] = [backdropTrack(plan, looks)]
    scenes.forEach((scene, index) => {
        const place = plan.places[index + 1]
        tracks.push({
            startMs: Math.max(0, place.arriveMs - ENTER_BEFORE_MS),
            endMs: place.leaveMs + EXIT_AFTER_MS,
            pose: scenePose({ key: `s${index}`, x0: place.slotX, place, scene, look: sceneLooks[index] }),
        })
    })
    const closing = plan.places[plan.places.length - 1]
    const card = script.outro.card ?? { title: 'That was', value: String(script.year), caption: 'See you next year.' }
    tracks.push({
        startMs: Math.max(0, closing.arriveMs - ENTER_BEFORE_MS),
        endMs: plan.durationMs,
        pose: closingPose(closing.slotX, closing, looks[closing.index].ink, card),
    })
    tracks.push({ startMs: 0, endMs: plan.durationMs, pose: (timeMs) => narratorPose(plan, timeMs) })

    const cameraAt = (timeMs: number): Camera => {
        const location = locate(plan, timeMs)
        // A slight pull-back mid-way softens the change of place.
        const pullBack = location.from === location.to ? 0 : Math.sin(Math.PI * location.progress)
        return { scale: 1 - 0.05 * pullBack, translateX: -cameraX(location), translateY: 0 }
    }
    const keyframes = sampleTracks(tracks, plan.durationMs, STEP_MS, cameraAt)

    // A place owns the travel towards it and its hold, so seeking to a scene starts on its lead-in line.
    const reelScenes: ReelScene[] = plan.places.map((place) => ({ id: place.id, keyframes: [] }))
    keyframes.forEach((keyframe, sample) => {
        const timeMs = sample * STEP_MS
        let owner = 0
        for (const place of plan.places) {
            if (place.travelStartMs <= timeMs) {
                owner = place.index
            }
        }
        reelScenes[owner].keyframes.push(keyframe)
    })

    return {
        reel: { id: `wrapped-${script.year}`, width: WIDTH, height: HEIGHT, scenes: reelScenes },
        cues: plan.cues,
        places: plan.places,
        durationMs: plan.durationMs,
    }
}
