import './ChartTypePicker.css'

import { useState } from 'react'

import { Tabs, TabsContent, TabsList, TabsTrigger } from '@posthog/quill'

import type { DataFrame } from '../../../query/queryTypes'
import { useElementSize } from '../viz/metric/useElementSize'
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
                            data-attr={`dashboard-v2-chart-editor-type-group-${section.label.toLowerCase().replace(/\W+/g, '-')}`}
                        >
                            {section.label}
                        </TabsTrigger>
                    ))}
                </TabsList>
            </div>
            <SmoothHeight>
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
            </SmoothHeight>
        </Tabs>
    )
}

function SmoothHeight({ children }: { children: React.ReactNode }): JSX.Element {
    const [inner, { height }] = useElementSize<HTMLDivElement>()
    return (
        // No height before the first measure, so the picker opens at its size instead of growing from nothing.
        <div className="ChartTypePicker__height" style={{ height: height || undefined }}>
            <div ref={inner}>{children}</div>
        </div>
    )
}
