import './ChartEditor.css'

import { Accordion } from '@posthog/quill'

import type { PanelEditorProps } from '../../core/panelDefinition'
import { changeVizOption, changeVizType, vizOptionsOf } from '../chartConfigEdits'
import { chartOptionFields, chartOptionsSummary, isFormField } from '../chartOptionFields'
import type { ChartConfig } from '../chartSpec'
import type { VizDefinition } from '../vizTypes'
import { ChartOptions } from './ChartOptions'
import { ChartTypePicker } from './ChartTypePicker'
import { EditorSection } from './EditorSection'
import { useShownFrames } from './useShownFrames'

export function ChartEditor({
    panel,
    setConfig,
    vizTypes,
}: PanelEditorProps<ChartConfig> & { vizTypes: VizDefinition[] }): JSX.Element {
    const { config } = panel
    const frames = useShownFrames(panel)
    const current = vizTypes.find((viz) => viz.type === config.viz.type)
    const fields = (current ? chartOptionFields(current) : []).filter(isFormField)
    const options = vizOptionsOf(config)
    return (
        <Accordion multiple className="ChartEditor w-auto">
            <EditorSection value="chart-type" title="Chart type" summary={current?.label}>
                <ChartTypePicker
                    vizTypes={vizTypes}
                    current={config.viz.type}
                    frames={frames}
                    options={config.viz.options}
                    onPick={(viz) => changeVizType(config, viz.type, 'editor', setConfig)}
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
                        onChange={(key, value) => changeVizOption(config, key, value, 'editor', setConfig)}
                    />
                ) : (
                    <p className="ChartEditor__note">This chart type has no options to change here.</p>
                )}
            </EditorSection>
        </Accordion>
    )
}
