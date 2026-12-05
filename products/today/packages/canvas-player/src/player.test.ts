import { Player, type PlayerState, type Ticker } from './player'
import { buildTimeline } from './timeline'
import type { Reel } from './types'

const reel: Reel = {
    id: 'test',
    width: 10,
    height: 10,
    scenes: [
        { id: 'first', keyframes: [{ id: 'a', transitionMs: 1000, shapes: {} }] },
        {
            id: 'second',
            keyframes: [
                { id: 'b', transitionMs: 1000, shapes: {} },
                { id: 'c', transitionMs: 0, shapes: {} },
            ],
        },
    ],
}

function setup(loop = false): {
    player: Player
    drawn: number[]
    states: PlayerState[]
    advance: (toMs: number) => void
} {
    let pending: ((nowMs: number) => void) | null = null
    const ticker: Ticker = {
        request: (callback) => {
            pending = callback
            return 1
        },
        cancel: () => {
            pending = null
        },
    }
    const drawn: number[] = []
    const states: PlayerState[] = []
    const player = new Player({ timeline: buildTimeline(reel), draw: (timeMs) => drawn.push(timeMs), ticker, loop })
    player.subscribe((state) => states.push(state))
    const advance = (toMs: number): void => {
        const callback = pending
        pending = null
        callback?.(toMs)
    }
    return { player, drawn, states, advance }
}

describe('Player', () => {
    it('advances by the real time between display frames, whatever their rate', () => {
        const { player, drawn, advance } = setup()

        player.play()
        advance(5000)
        advance(5016)
        advance(5700)

        expect(drawn).toEqual([0, 0, 16, 700])
    })

    it('pauses on the final frame when it reaches the end', () => {
        const { player, states, advance } = setup()

        player.play()
        advance(0)
        advance(2500)

        expect(states[states.length - 1]).toMatchObject({ timeMs: 2000, playing: false, ended: true, sceneIndex: 1 })
    })

    it('starts again from zero at the end when looping', () => {
        const { player, advance } = setup(true)

        player.play()
        advance(0)
        advance(2500)

        expect(player.state).toMatchObject({ timeMs: 500, playing: true, sceneIndex: 0 })
    })

    it('seeks to a scene while playing without losing or adding time', () => {
        const { player, drawn, advance } = setup()

        player.play()
        advance(0)
        advance(300)
        player.seekToScene(1)
        advance(9000)
        advance(9100)

        expect(drawn.slice(-3)).toEqual([1000, 1000, 1100])
        expect(player.state.sceneIndex).toBe(1)
    })

    it('draws the frame immediately when seeking while paused', () => {
        const { player, drawn, states } = setup()

        player.seek(1500)

        expect(drawn).toEqual([1500])
        expect(states).toEqual([expect.objectContaining({ timeMs: 1500, playing: false, sceneIndex: 1 })])
    })
})
