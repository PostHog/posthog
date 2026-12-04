import './ChartEditor.css'

import { Accordion } from '@posthog/quill'

import type { PanelEditorProps } from '../../core/panelDefinition'
import { withVizOption, withVizType } from '../chartConfigEdits'
import { captureChartOptionChanged, captureChartTypeChanged } from '../chartEditTracking'
import { chartOptionFields, chartOptionsSummary } from '../chartOptionFields'
import type { ChartConfig } from '../chartSpec'
import type { VizDefinition } from '../vizTypes'
import { ChartOptions } from './ChartOptions'
import { ChartTypePicker } from './ChartTypePicker'
import { EditorSection } from './EditorSection'
import { useShownFrames } from './useShownFrames'

/** A chart tile's Edit panel: sections that start closed, for the kind of chart and the options of that kind. */
export function ChartEditor({
    panel,
    setConfig,
    vizTypes,
}: PanelEditorProps<ChartConfig> & { vizTypes: VizDefinition[] }): JSX.Element {
    const { config } = panel
    const frames = useShownFrames(panel)
    const current = vizTypes.find((viz) => viz.type === config.viz.type)
    const fields = current ? chartOptionFields(current) : []
    const options = (config.viz.options ?? {}) as Record<string, unknown>
    return (
        <Accordion multiple className="ChartEditor w-auto">
            <EditorSection value="chart-type" title="Chart type" summary={current?.label}>
                <ChartTypePicker
                    vizTypes={vizTypes}
                    current={config.viz.type}
                    frames={frames}
                    options={config.viz.options}
                    onPick={(viz) => {
                        if (viz.type === config.viz.type) {
                            return
                        }
                        captureChartTypeChanged(config.viz.type, viz.type, 'editor')
                        setConfig(withVizType(config, viz.type))
                    }}
                />
            </EditorSection>
            <EditorSection
                value="display-options"
                title="Display options"
                summary={fields.length > 0 ? chartOptionsSummary(fields, options) : 'None'}
            >
                {fields.length > 0 ? (
                    <ChartOptions
                        fields={fields}
                        values={options}
                        onChange={(key, value) => {
                            captureChartOptionChanged(config.viz.type, key, 'editor')
                            setConfig(withVizOption(config, key, value))
                        }}
                    />
                ) : (
                    <p className="ChartEditor__note">This chart type has no display options.</p>
                )}
            </EditorSection>
        </Accordion>
    )
}
