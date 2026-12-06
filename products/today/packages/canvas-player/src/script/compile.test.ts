import { buildTimeline } from '../timeline'
import { validateTimeline } from '../validate'
import { compileScript } from './compile'
import { sampleScript } from './sampleScript'
import type { ThemeName } from './theme'
import type { Script, ScriptScene } from './types'

const { scenes } = sampleScript
const only = (kept: ScriptScene[]): Script => ({ ...sampleScript, scenes: kept })

// Leaving scenes out can only ever produce these neighbourhoods: each scene alone, each ordered pair, and all of them.
const alone = scenes.map((scene): [string, Script] => [scene.type, only([scene])])
const pairs = scenes.flatMap((first, index) =>
    scenes
        .slice(index + 1)
        .map((second): [string, Script] => [`${first.type} then ${second.type}`, only([first, second])])
)

// The poster theme shares the plan and the camera, so it only needs its own scenes checked, not every pairing again.
const poster = [['every scene', sampleScript] as [string, Script], ...alone].map(
    ([name, script]): [string, Script, ThemeName] => [`${name} as a poster`, script, 'poster']
)

describe('compileScript', () => {
    // Every row names its theme: with a row one value short, jest would take the last parameter for a done callback.
    it.each<[string, Script, ThemeName]>([
        ...[
            ['no scenes', only([])] as [string, Script],
            ['every scene', sampleScript] as [string, Script],
            ...alone,
            ...pairs,
        ].map(([name, script]): [string, Script, ThemeName] => [name, script, 'nature']),
        ...poster,
    ])('plays %s without a pop, a camera jump or a shape that appears from nowhere', (_, script, theme) => {
        const timeline = buildTimeline(compileScript(script, { theme }).reel)

        expect(validateTimeline(timeline)).toEqual([])
    })

    it('gives every scene shown its own stop and speaks its lead-in on the way there', () => {
        const { places, cues, reel } = compileScript(only([scenes[3], scenes[0]]))

        expect(places.map((place) => place.id)).toEqual(['intro', '1-dunes', '2-ridge', 'outro'])
        expect(reel.scenes.map((scene) => scene.id)).toEqual(places.map((place) => place.id))
        const leadIn = cues.find((cue) => cue.text === scenes[0].leadIn?.text)
        expect(leadIn && leadIn.startMs >= places[2].travelStartMs && leadIn.endMs <= places[2].arriveMs).toBe(true)
        expect(cues.every((cue, index) => index === 0 || cue.startMs >= cues[index - 1].endMs)).toBe(true)
    })

    it('holds a line for the length of its recording and skips scenes it cannot draw', () => {
        const voiced: ScriptScene = {
            ...scenes[2],
            narration: [{ text: 'One line.', durationMs: 7300, audio: 's0-n0' }],
        }
        const broken = { ...scenes[1], chart: { kind: 'series', points: [] } } as ScriptScene

        const { cues, places } = compileScript(only([broken, voiced]))

        expect(places.map((place) => place.id)).toEqual(['intro', '1-flags', 'outro'])
        expect(cues.find((cue) => cue.audio === 's0-n0')).toMatchObject({ kind: 'narration', place: 1 })
        const voicedCue = cues.find((cue) => cue.audio === 's0-n0')
        expect(voicedCue && voicedCue.endMs - voicedCue.startMs).toBe(7300)
    })

    it('ends on a still picture', () => {
        const { reel } = compileScript(only([scenes[4]]))
        const keyframes = reel.scenes.flatMap((scene) => scene.keyframes)

        const moving = keyframes
            .slice(-20)
            .filter((keyframe) =>
                Object.keys(keyframe.shapes).some((id) => id.startsWith('max-') || id.startsWith('bubble-'))
            )

        expect(moving).toEqual([])
    })
})
