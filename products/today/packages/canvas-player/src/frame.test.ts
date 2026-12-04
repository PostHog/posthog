import { computeFrame } from './frame'
import { buildTimeline } from './timeline'
import type { PathCommand, Reel, ShapeDef } from './types'

const circle = (y: number, fill: string, opacity: number): ShapeDef => ({
    type: 'circle',
    layer: 1,
    props: { x: 200, y, radius: 60, fill, opacity },
})

const outline = (commands: PathCommand[]): ShapeDef => ({
    type: 'path',
    layer: 2,
    props: { commands, fill: '#000000' },
})

const reel = (shapes: [Record<string, ShapeDef>, Record<string, ShapeDef>]): Reel => ({
    id: 'test',
    width: 100,
    height: 100,
    scenes: [
        {
            id: 'only',
            keyframes: [
                { id: 'a', transitionMs: 800, camera: { scale: 1, translateX: 0, translateY: 0 }, shapes: shapes[0] },
                { id: 'b', transitionMs: 0, camera: { scale: 2, translateX: -100, translateY: 0 }, shapes: shapes[1] },
            ],
        },
    ],
})

describe('computeFrame', () => {
    it('blends numbers, colours and the camera by progress through the keyframe', () => {
        const timeline = buildTimeline(reel([{ sun: circle(900, '#000000', 0) }, { sun: circle(300, '#ffffff', 1) }]))

        const frame = computeFrame(timeline, 400)

        expect(frame.shapes).toEqual([
            {
                id: 'sun',
                type: 'circle',
                props: { x: 200, y: 600, radius: 60, fill: 'rgba(128, 128, 128, 1)', opacity: 0.5 },
            },
        ])
        expect(frame.camera).toEqual({ scale: 1.5, translateX: -50, translateY: 0 })
    })

    it('carries a shape forward into keyframes that do not mention it', () => {
        const timeline = buildTimeline(
            reel([
                { sun: circle(300, '#ffffff', 1), moon: circle(100, '#cccccc', 1) },
                { sun: circle(500, '#ffffff', 1) },
            ])
        )

        const moon = computeFrame(timeline, 799).shapes.find((shape) => shape.id === 'moon')

        expect(moon?.props).toMatchObject({ y: 100, opacity: 1 })
    })

    it.each<[string, PathCommand[], PathCommand[]]>([
        [
            'morphs an outline with the same commands',
            [['M', 0, 0], ['L', 10, 0], ['Z']],
            [['M', 0, 20], ['L', 30, 20], ['Z']],
        ],
        [
            'keeps the current outline when the commands differ',
            [['M', 0, 0], ['L', 10, 0], ['Z']],
            [['M', 0, 20], ['Q', 5, 5, 30, 20], ['Z']],
        ],
    ])('%s', (name, from, to) => {
        const timeline = buildTimeline(reel([{ land: outline(from) }, { land: outline(to) }]))

        const [land] = computeFrame(timeline, 400).shapes

        expect(land.type === 'path' && land.props.commands).toEqual(
            name.startsWith('morphs') ? [['M', 0, 10], ['L', 20, 10], ['Z']] : from
        )
    })

    it('draws the final frame an instant before the end and leaves hidden shapes out', () => {
        const timeline = buildTimeline(reel([{ sun: circle(900, '#000000', 1) }, { sun: circle(300, '#000000', 0) }]))

        expect(computeFrame(timeline, 5000).shapes[0].props.opacity).toBeCloseTo(0, 4)
        expect(computeFrame(timeline, -5).shapes[0].props.opacity).toBe(1)
    })
})
