import { z } from 'zod'

import { chartOptionFields, withOption } from './chartOptionFields'
import { barSpec } from './viz/bar/barSpec'
import { lineSpec } from './viz/line/lineSpec'

describe('chartOptionFields', () => {
    it('gives a control for each option a form can set, with the path and section of a nested one', () => {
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
                    .meta({ group: 'Y-axis' }),
            }),
            optionEditors: { bands: () => null },
        }
        expect(chartOptionFields(viz)).toEqual([
            { key: 'stack', label: 'Stack', group: 'Display options', control: 'switch' },
            {
                key: 'format',
                label: 'Format',
                group: 'Display options',
                default: 'number',
                control: 'choice',
                choices: ['number', 'currency'],
                labels: { currency: 'Money' },
            },
            { key: 'bands', label: 'Bands', group: 'Display options', control: 'custom' },
            { key: 'yAxis.label', label: 'Label', group: 'Y-axis', control: 'text' },
            { key: 'yAxis.max', label: 'Maximum', group: 'Y-axis', control: 'number' },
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
