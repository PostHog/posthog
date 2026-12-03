import { NO_OPTIONS, type NoOptions, type VizSpec } from '../../vizTypes'

export const lineSpec: VizSpec<NoOptions> = {
    type: 'line',
    label: 'Line chart',
    section: 'Time series',
    icon: 'line',
    size: { w: 12, h: 16, minW: 4, minH: 8, stackedRows: { min: 10, max: 16 } },
    drawsAnnotations: true,
    optionsSchema: NO_OPTIONS,
    drawsPrevious: true,
}
