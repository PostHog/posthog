import { NO_OPTIONS, type NoOptions, type VizSpec } from '../../vizTypes'

export const proportionSpec: VizSpec<NoOptions> = {
    type: 'proportion',
    label: 'Proportion bar',
    section: 'Total value',
    icon: 'proportionBar',
    // Eight rows fit the title with the bar and legend, or with the empty state. Any shorter cuts the empty state off.
    size: { w: 12, h: 8, minW: 4, minH: 8 },
    optionsSchema: NO_OPTIONS,
}
