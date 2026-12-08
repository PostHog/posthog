import { NO_OPTIONS, type NoOptions, type VizSpec } from '../../vizTypes'

export const worldMapSpec: VizSpec<NoOptions> = {
    type: 'world-map',
    label: 'World map',
    section: 'Total value',
    icon: 'worldMap',
    size: { w: 12, h: 14, minW: 6, minH: 8 },
    optionsSchema: NO_OPTIONS,
    clickable: true,
}
