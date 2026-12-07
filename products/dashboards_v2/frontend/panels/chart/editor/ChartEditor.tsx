import './ChartEditor.css'

import { Accordion } from '@posthog/quill'

import type { PanelEditorProps } from '../../core/panelDefinition'
import { changeVizOption, changeVizType, vizOptionsOf } from '../chartConfigEdits'
import { DEFAULT_OPTION_GROUP, chartOptionFields, optionSections, withOption } from '../chartOptionFields'
import type { ChartConfig } from '../chartSpec'
import { type DisplayOptions, displayOptionsFor } from '../options/displayOptions'
import type { OptionValue, VizDefinition } from '../vizTypes'
import { ChartOptions } from './ChartOptions'
import { ChartTypePicker } from './ChartTypePicker'
import { EditorSection } from './EditorSection'
import { useShownFrames } from './useShownFrames'

export function ChartEditor({
    panel,
    setConfig,
    vizTypes,
    displayOptions,
}: PanelEditorProps<ChartConfig> & { vizTypes: VizDefinition[]; displayOptions?: DisplayOptions }): JSX.Element {
    const { config } = panel
    const frames = useShownFrames(panel)
    const current = vizTypes.find((viz) => viz.type === config.viz.type)
    const options = vizOptionsOf(config)
    const fields = current ? chartOptionFields(current, options, displayOptionsFor(displayOptions, current)) : []
    const sections = optionSections(fields)
    const main = sections.find((section) => section.group === DEFAULT_OPTION_GROUP)
    const groups = sections.filter((section) => section !== main)
    const form = {
        values: options,
        editors: current?.optionEditors,
        accepts: (key: string, value: OptionValue | undefined): boolean =>
            !!current?.optionsSchema.safeParse(withOption(options, key, value)).success,
        onChange: (key: string, value: OptionValue | undefined): void =>
            changeVizOption(config, key, value, 'editor', setConfig),
    }
    return (
        <Accordion multiple className="ChartEditor w-auto">
            <EditorSection value="chart-type" title="Chart type" summary={current?.label}>
                <ChartTypePicker
                    vizTypes={vizTypes}
                    current={config.viz.type}
                    frames={frames}
                    options={config.viz.options}
                    onPick={(viz) => changeVizType(config, viz, 'editor', setConfig)}
                />
            </EditorSection>
            <EditorSection value="display-options" title={DEFAULT_OPTION_GROUP}>
                {fields.length === 0 && (
                    <p className="ChartEditor__note">This chart type has no options to change here.</p>
                )}
                {main && <ChartOptions fields={main.fields} {...form} />}
                {groups.length > 0 && (
                    <Accordion multiple className="ChartEditor__groups">
                        {groups.map(({ group, fields: grouped }) => (
                            <EditorSection
                                key={group}
                                nested
                                value={group.toLowerCase().replace(/\s+/g, '-')}
                                title={group}
                            >
                                <ChartOptions fields={grouped} {...form} />
                            </EditorSection>
                        ))}
                    </Accordion>
                )}
            </EditorSection>
        </Accordion>
    )
}
