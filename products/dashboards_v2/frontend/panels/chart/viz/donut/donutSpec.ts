import { NO_OPTIONS, type NoOptions, type VizSpec } from '../../vizTypes'

export const donutSpec: VizSpec<NoOptions> = {
    type: 'donut',
    label: 'Donut chart',
    section: 'Total value',
    icon: 'donut',
    size: { w: 8, h: 14, minW: 4, minH: 8 },
    optionsSchema: NO_OPTIONS,
    clickable: true,
}
