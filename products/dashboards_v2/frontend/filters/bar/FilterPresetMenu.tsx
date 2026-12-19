import { IconBookmark, IconBookmarkSolid, IconCheck } from '@posthog/icons'
import {
    Button,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuGroup,
    DropdownMenuItem,
    DropdownMenuLabel,
    DropdownMenuTrigger,
} from '@posthog/quill'

import type { SavedFilter } from '../../dashboard/document/dashboardTypes'
import type { FilterDefinition } from '../filterDefinition'
import { type FilterPreset, appliedPreset, presetValues } from '../presets/filterPresets'

export function FilterPresetMenu({
    presets,
    filters,
    kinds,
    values,
    onValueChange,
    canChangeLocked,
}: {
    presets: FilterPreset[]
    filters: SavedFilter[]
    kinds: FilterDefinition[]
    values: Record<string, unknown>
    onValueChange: (id: string, value: unknown) => void
    canChangeLocked?: boolean
}): JSX.Element {
    const applied = appliedPreset(presets, filters, values, kinds, canChangeLocked)
    const apply = (preset: FilterPreset): void => {
        for (const [id, value] of Object.entries(presetValues(preset, filters, kinds, canChangeLocked))) {
            onValueChange(id, value)
        }
    }
    return (
        <DropdownMenu>
            <DropdownMenuTrigger
                render={
                    <Button
                        size="sm"
                        variant="default"
                        className="group gap-0"
                        aria-label="Filter presets"
                        tooltip={applied ? `Preset: ${applied.label}` : 'Filter presets'}
                        data-attr="dashboard-v2-filter-presets-trigger"
                    />
                }
            >
                {applied ? <IconBookmarkSolid /> : <IconBookmark />}
                {/* Icon only at rest, so presets stay out of the way; the label slides out on hover, focus or while open. */}
                {/* oxlint-disable-next-line react-doctor/no-tailwind-layout-transition */}
                <span className="max-w-0 overflow-hidden whitespace-nowrap opacity-0 transition-[max-width,margin,opacity] duration-200 ease-out group-hover:ml-1 group-hover:max-w-20 group-hover:opacity-100 group-focus-visible:ml-1 group-focus-visible:max-w-20 group-focus-visible:opacity-100 group-data-[popup-open]:ml-1 group-data-[popup-open]:max-w-20 group-data-[popup-open]:opacity-100 motion-reduce:transition-none">
                    Presets
                </span>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end">
                <DropdownMenuGroup>
                    <DropdownMenuLabel>Filter presets</DropdownMenuLabel>
                    {presets.map((preset) => (
                        <DropdownMenuItem
                            key={preset.key}
                            data-attr="dashboard-v2-filter-preset"
                            onClick={() => apply(preset)}
                        >
                            <span className="flex-1 text-left">{preset.label}</span>
                            {preset === applied && <IconCheck />}
                        </DropdownMenuItem>
                    ))}
                </DropdownMenuGroup>
            </DropdownMenuContent>
        </DropdownMenu>
    )
}
