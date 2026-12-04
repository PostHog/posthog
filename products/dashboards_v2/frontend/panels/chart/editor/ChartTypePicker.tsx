import './ChartTypePicker.css'

import { useState } from 'react'

import { Tabs, TabsContent, TabsList, TabsTrigger } from '@posthog/quill'

import type { DataFrame } from '../../../query/queryTypes'
import { VIZ_SECTIONS, type VizDefinition } from '../vizTypes'
import { ChartTypeChoices } from './ChartTypeChoices'

const NO_SECTION = 'Other'

function sectionsOf(vizTypes: VizDefinition[]): { label: string; vizTypes: VizDefinition[] }[] {
    return [...VIZ_SECTIONS, NO_SECTION]
        .map((label) => ({ label, vizTypes: vizTypes.filter((viz) => (viz.section ?? NO_SECTION) === label) }))
        .filter((section) => section.vizTypes.length > 0)
}

export function ChartTypePicker({
    vizTypes,
    current,
    frames,
    options,
    onPick,
}: {
    vizTypes: VizDefinition[]
    current: string
    /** Left out, the previews draw sample data and a note says so. */
    frames: DataFrame[] | undefined
    options: unknown
    onPick: (viz: VizDefinition) => void
}): JSX.Element {
    const sections = sectionsOf(vizTypes)
    const [picked, setPicked] = useState(
        () =>
            sections.find((section) => section.vizTypes.some((viz) => viz.type === current))?.label ??
            sections[0]?.label
    )
    return (
        <Tabs className="ChartTypePicker" value={picked} onValueChange={setPicked}>
            <div className="ChartTypePicker__sections">
                <TabsList className="w-full" aria-label="Chart type section">
                    {sections.map((section) => (
                        <TabsTrigger
                            key={section.label}
                            value={section.label}
                            data-attr={`dashboard-v2-chart-editor-section-${section.label.toLowerCase().replace(/\W+/g, '-')}`}
                        >
                            {section.label}
                        </TabsTrigger>
                    ))}
                </TabsList>
            </div>
            {!frames && (
                <p className="ChartTypePicker__note">There is no data to show, so these previews use sample data.</p>
            )}
            {sections.map((section) => (
                <TabsContent key={section.label} value={section.label}>
                    <ChartTypeChoices
                        vizTypes={section.vizTypes}
                        current={current}
                        frames={frames}
                        options={options}
                        onPick={onPick}
                    />
                </TabsContent>
            ))}
        </Tabs>
    )
}
