import { z } from 'zod'

import { chartOptionFields, withOption } from './chartOptionFields'
import { barSpec } from './viz/bar/barSpec'
import { lineSpec } from './viz/line/lineSpec'

describe('chartOptionFields', () => {
    it('gives a control for each option a form can set, with the path, section and level of a nested one', () => {
        const viz = {
            ...lineSpec,
            optionsSchema: z.strictObject({
                stack: z.boolean().optional().describe('Stack'),
                format: z
                    .enum(['number', 'currency'])
                    .optional()
                    .meta({ default: 'number', labels: { currency: 'Money' } }),
                bands: z.array(z.number()).optional().describe('Bands'),
                colors: z.array(z.string()).optional(),
                yAxis: z
                    .strictObject({
                        label: z.string().optional().describe('Label'),
                        max: z.number().optional().describe('Maximum'),
                    })
                    .optional()
                    .meta({ group: 'Y-axis', advanced: true }),
            }),
            optionEditors: { bands: () => null },
        }
        expect(chartOptionFields(viz)).toEqual([
            { key: 'stack', label: 'Stack', group: 'Display options', advanced: false, control: 'switch' },
            {
                key: 'format',
                label: 'Format',
                group: 'Display options',
                advanced: false,
                default: 'number',
                control: 'choice',
                choices: ['number', 'currency'],
                labels: { currency: 'Money' },
            },
            { key: 'bands', label: 'Bands', group: 'Display options', advanced: false, control: 'custom' },
            { key: 'yAxis.label', label: 'Label', group: 'Y-axis', advanced: true, control: 'text' },
            { key: 'yAxis.max', label: 'Maximum', group: 'Y-axis', advanced: true, control: 'number' },
        ])
    })

    it("labels an option with its title, over the description that explains it to a dashboard's author", () => {
        expect(chartOptionFields(barSpec).find((field) => field.key === 'orientation')?.label).toBe('Orientation')
    })

    it.each([
        {
            name: 'sets a nested option and keeps the ones beside it',
            options: { stack: true, yAxis: { label: 'Requests' } },
            value: 10,
            expected: { stack: true, yAxis: { label: 'Requests', max: 10 } },
        },
        {
            name: 'removes an unset option, and the parent it leaves empty',
            options: { stack: true, yAxis: { max: 10 } },
            value: undefined,
            expected: { stack: true },
        },
    ])('$name', ({ options, value, expected }) => {
        expect(withOption(options, 'yAxis.max', value)).toEqual(expected)
    })
})
