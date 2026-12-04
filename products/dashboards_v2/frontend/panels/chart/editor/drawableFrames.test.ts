import type { DataFrame } from '../../../query/queryTypes'
import { DEFAULT_VIZ_TYPES } from '../createChartPanel'
import type { VizDefinition } from '../vizTypes'
import { drawableFrames } from './drawableFrames'

const total: DataFrame[] = [{ fields: [{ name: 'value', type: 'number', values: [7] }] }]

function draw(type: string): DataFrame[] | undefined {
    const viz = DEFAULT_VIZ_TYPES.find((one) => one.type === type) as VizDefinition
    return drawableFrames(viz, total, viz.optionsSchema.parse({}))
}

describe('drawableFrames', () => {
    it.each(['line', 'heatmap', 'scatter'])(
        'gives a %s chart no frames for a total, so its preview draws sample data',
        (type) => {
            expect(draw(type)).toBeUndefined()
        }
    )

    it('gives a kind that draws a total its frames', () => {
        expect(draw('metric')).toBe(total)
    })
})
