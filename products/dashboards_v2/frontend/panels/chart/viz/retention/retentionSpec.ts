import { NO_OPTIONS, type NoOptions, type VizSpec } from '../../vizTypes'

export const retentionSpec: VizSpec<NoOptions> = {
    type: 'retention-grid',
    label: 'Retention',
    size: { w: 12, h: 14, minW: 6, minH: 8 },
    optionsSchema: NO_OPTIONS,
}
