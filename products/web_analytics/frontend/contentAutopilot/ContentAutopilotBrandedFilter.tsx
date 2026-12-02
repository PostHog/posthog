import { useActions, useValues } from 'kea'

import {
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
    Tooltip,
    TooltipContent,
    TooltipTrigger,
} from '@posthog/quill'

import { BrandedSegmentEnumApi } from 'products/web_analytics/frontend/generated/api.schemas'

import type { AiVisibilityFilterTab } from './aiVisibilityFilters'
import { contentAutopilotFiltersLogic } from './contentAutopilotFiltersLogic'

// The trigger names the segment even when it is collapsed, because branded prompts lift visibility close to 100%.
const SEGMENTS: { value: BrandedSegmentEnumApi; label: string; selectedLabel: string; tooltip: string }[] = [
    {
        value: BrandedSegmentEnumApi.NonBranded,
        label: 'Non-branded prompts',
        selectedLabel: 'Prompts: Non-branded',
        tooltip: "Prompts that don't name your brand. Use them to judge how visible you are.",
    },
    {
        value: BrandedSegmentEnumApi.Branded,
        label: 'Branded prompts only',
        selectedLabel: 'Prompts: Branded only',
        tooltip: 'Prompts that name your brand. Answers to them almost always mention you.',
    },
    {
        value: BrandedSegmentEnumApi.All,
        label: 'All prompts',
        selectedLabel: 'Prompts: All',
        tooltip: 'Every prompt, branded ones included.',
    },
]

export const ContentAutopilotBrandedFilter = ({ tab }: { tab: AiVisibilityFilterTab }): JSX.Element => {
    const { brandedSegment } = useValues(contentAutopilotFiltersLogic)
    const { setBrandedSegment } = useActions(contentAutopilotFiltersLogic)
    const selected = SEGMENTS.find(({ value }) => value === brandedSegment)

    return (
        <Select<BrandedSegmentEnumApi>
            value={brandedSegment}
            onValueChange={(value) => value !== null && setBrandedSegment(value, tab)}
        >
            <Tooltip>
                <TooltipTrigger
                    render={
                        <SelectTrigger
                            aria-label="Branded prompts"
                            data-attr={`content-autopilot-${tab}-branded-segment`}
                        />
                    }
                >
                    <SelectValue>{() => selected?.selectedLabel}</SelectValue>
                </TooltipTrigger>
                {selected ? <TooltipContent>{selected.tooltip}</TooltipContent> : null}
            </Tooltip>
            <SelectContent>
                {SEGMENTS.map(({ value, label }) => (
                    <SelectItem key={value} value={value}>
                        {label}
                    </SelectItem>
                ))}
            </SelectContent>
        </Select>
    )
}
