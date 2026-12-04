import { chartOptionFields } from './chartOptionFields'
import { barSpec } from './viz/bar/barSpec'
import { metricSpec } from './viz/metric/metricSpec'

describe('chartOptionFields', () => {
    it('gives a control for each boolean and enum option, and none for the rest', () => {
        expect(chartOptionFields(metricSpec)).toEqual([
            { key: 'format', label: 'Format', control: 'choice', choices: ['number', 'currency', 'percentage'] },
            { key: 'lowerIsBetter', label: 'Lower is better', control: 'switch' },
        ])
    })

    it("labels an option with its title, over the description that explains it to a dashboard's author", () => {
        expect(chartOptionFields(barSpec).map((field) => field.label)).toEqual(['Stack bars', 'Orientation'])
    })
})
