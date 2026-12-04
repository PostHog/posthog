import { z } from 'zod'

import { chartOptionFields } from './chartOptionFields'
import { barSpec } from './viz/bar/barSpec'
import { lineSpec } from './viz/line/lineSpec'

describe('chartOptionFields', () => {
    it('gives a control for a boolean, an enum and an option with its own form, and none for the rest', () => {
        const viz = {
            ...lineSpec,
            optionsSchema: z.strictObject({
                stack: z.boolean().optional().describe('Stack'),
                format: z.enum(['number', 'currency']).optional(),
                bands: z.array(z.number()).optional().describe('Bands'),
                max: z.number().optional(),
            }),
            optionEditors: { bands: () => null },
        }
        expect(chartOptionFields(viz)).toEqual([
            { key: 'stack', label: 'Stack', control: 'switch' },
            { key: 'format', label: 'Format', control: 'choice', choices: ['number', 'currency'] },
            { key: 'bands', label: 'Bands', control: 'custom' },
        ])
    })

    it("labels an option with its title, over the description that explains it to a dashboard's author", () => {
        expect(chartOptionFields(barSpec).map((field) => field.label)).toEqual(['Stack bars', 'Orientation'])
    })
})
