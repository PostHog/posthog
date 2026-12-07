import { z } from 'zod'

import { chartOptionFields, drawnOptions } from '../chartOptionFields'
import { barSpec } from '../viz/bar/barSpec'
import { lineSpec } from '../viz/line/lineSpec'
import { displayOptionsFor } from './displayOptions'

describe('displayOptions', () => {
    const display = {
        shown: ['showGrid'],
        hidden: ['orientation'],
        defaults: { legend: { position: 'right' }, stroke: { width: 1 }, barCornerRadius: 0 },
        byType: { line: { shown: 'all', defaults: { legend: { show: false } } } },
    } as const

    it('gives a kind the general settings, with its own on top, and only the defaults for options it has', () => {
        expect(displayOptionsFor(display, barSpec)).toEqual({
            shown: ['showGrid'],
            hidden: ['orientation'],
            defaults: { legend: { position: 'right' }, barCornerRadius: 0 },
        })
        expect(displayOptionsFor(display, lineSpec)).toEqual({
            shown: 'all',
            hidden: ['orientation'],
            defaults: { legend: { position: 'right', show: false }, stroke: { width: 1 } },
        })
        expect(displayOptionsFor(undefined, barSpec)).toEqual({ shown: [], hidden: [], defaults: {} })
    })

    it("draws a chart with what its dashboard saved, on top of the host's defaults", () => {
        const saved = { legend: { position: 'top' }, stack: true }
        expect(drawnOptions({ legend: { position: 'right', show: false }, barCornerRadius: 0 }, saved)).toEqual({
            legend: { position: 'top', show: false },
            barCornerRadius: 0,
            stack: true,
        })
        expect(drawnOptions({}, saved)).toBe(saved)
    })

    it('keeps its own prototype when saved options carry a `__proto__` key', () => {
        const saved = JSON.parse('{ "__proto__": { "stack": true } }')
        const drawn = drawnOptions({ barCornerRadius: 0 }, saved)
        expect(Object.getPrototypeOf(drawn)).toBe(Object.prototype)
        expect(drawn.stack).toBeUndefined()
    })

    it('leaves out the options a chart ignores because of a host default', () => {
        const host = displayOptionsFor({ shown: 'all', defaults: { orientation: 'horizontal' } }, barSpec)
        const keys = chartOptionFields(barSpec, {}, host).map((field) => field.key)
        expect(keys).not.toContain('legend.show')
        expect(keys).toContain('barCornerRadius')
    })

    it('gives the chart a host default as its schema reads it', () => {
        const viz = {
            ...lineSpec,
            optionsSchema: z.strictObject({ buckets: z.string().transform(Number).optional() }),
        }
        expect(displayOptionsFor({ defaults: { buckets: '12' } }, viz).defaults).toEqual({ buckets: 12 })
    })

    it("offers the everyday options, the advanced ones the host shows and none it hides, with the host's defaults", () => {
        const fields = chartOptionFields(barSpec, {}, displayOptionsFor(display, barSpec))
        expect(fields.map((field) => field.key)).toEqual([
            'stack',
            'valueLabels',
            'legend.show',
            'legend.position',
            'yAxis.scale',
            'showGrid',
        ])
        expect(fields.find((field) => field.key === 'legend.position')?.default).toBe('right')
    })
})
