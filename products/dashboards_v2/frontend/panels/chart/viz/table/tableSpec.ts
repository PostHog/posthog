import { NO_OPTIONS, type NoOptions, type VizSpec } from '../../vizTypes'

export const tableSpec: VizSpec<NoOptions> = {
    type: 'table',
    label: 'Table',
    section: 'Total value',
    icon: 'table',
    size: { w: 8, h: 14, minW: 6, minH: 10 },
    optionsSchema: NO_OPTIONS,
    queryFormat: 'table',
}
