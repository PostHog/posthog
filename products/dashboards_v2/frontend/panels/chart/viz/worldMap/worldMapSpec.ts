import { NO_OPTIONS, type NoOptions, type VizSpec } from '../../vizTypes'

export const worldMapSpec: VizSpec<NoOptions> = {
    type: 'world-map',
    label: 'World map',
    size: { w: 12, h: 14, minW: 6, minH: 8 },
    optionsSchema: NO_OPTIONS,
    clickable: true,
}
