import './ChartEditor.css'

import { Accordion } from '@posthog/quill'

import type { PanelEditorProps } from '../../core/panelDefinition'
import { changeVizOption, changeVizType, vizOptionsOf } from '../chartConfigEdits'
import {
    DEFAULT_OPTION_GROUP,
    chartOptionFields,
    chartOptionsSummary,
    optionSections,
    withOption,
} from '../chartOptionFields'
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
    const sections = optionSections(current ? chartOptionFields(current) : [])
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
            {sections.map(({ group, fields }) => (
                <EditorSection
                    key={group}
                    value={group.toLowerCase().replace(/\s+/g, '-')}
                    title={group}
                    summary={chartOptionsSummary(fields, options)}
                >
                    <ChartOptions
                        fields={fields}
                        values={options}
                        editors={current?.optionEditors}
                        accepts={(key, value) =>
                            !!current?.optionsSchema.safeParse(withOption(options, key, value)).success
                        }
                        onChange={(key, value) => changeVizOption(config, key, value, 'editor', setConfig)}
                    />
                </EditorSection>
            ))}
            {sections.length === 0 && (
                <EditorSection value="display-options" title={DEFAULT_OPTION_GROUP} summary="None">
                    <p className="ChartEditor__note">This chart type has no options to change here.</p>
                </EditorSection>
            )}
        </Accordion>
    )
}
