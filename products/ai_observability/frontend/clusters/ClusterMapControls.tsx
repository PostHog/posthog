import { LemonSegmentedButton } from '@posthog/lemon-ui'
import { ToggleGroup, ToggleGroupItem } from '@posthog/quill'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import type { ClusterMapHighlight, ClusterMapSize } from './clusterMapSeries'

function MapControl<T extends string>({
    label,
    value,
    options,
    onChange,
    dataAttr,
}: {
    label: string
    value: T
    options: { value: T; label: string }[]
    onChange: (value: T) => void
    dataAttr: string
}): JSX.Element {
    const quillSurface = useQuillSurface()
    return (
        <div className="flex items-center gap-1.5">
            <span className="text-xs text-muted">{label}</span>
            {quillSurface ? (
                <ToggleGroup
                    size="sm"
                    variant="outline"
                    aria-label={label}
                    value={[value]}
                    onValueChange={(selected) => {
                        const option = options.find((item) => item.value === selected[0])
                        if (option) {
                            onChange(option.value)
                        }
                    }}
                >
                    {options.map((option) => (
                        <ToggleGroupItem key={option.value} value={option.value} data-attr={dataAttr}>
                            {option.label}
                        </ToggleGroupItem>
                    ))}
                </ToggleGroup>
            ) : (
                <div role="group" aria-label={label}>
                    <LemonSegmentedButton
                        size="xxsmall"
                        value={value}
                        onChange={onChange}
                        options={options.map((option) => ({ ...option, 'data-attr': dataAttr }))}
                    />
                </div>
            )}
        </div>
    )
}

export function ClusterMapControls({
    highlight,
    sizeBy,
    onHighlightChange,
    onSizeChange,
}: {
    highlight: ClusterMapHighlight
    sizeBy: ClusterMapSize
    onHighlightChange: (value: ClusterMapHighlight) => void
    onSizeChange: (value: ClusterMapSize) => void
}): JSX.Element {
    return (
        <div className="flex items-center justify-between flex-wrap gap-x-3 gap-y-2 mb-3">
            <MapControl
                label="Highlight"
                value={highlight}
                onChange={onHighlightChange}
                dataAttr="clusters-map-highlight"
                options={[
                    { value: 'cluster', label: 'Pattern' },
                    { value: 'errors', label: 'Errors' },
                ]}
            />
            <MapControl
                label="Size by"
                value={sizeBy}
                onChange={onSizeChange}
                dataAttr="clusters-map-size"
                options={[
                    { value: 'none', label: 'None' },
                    { value: 'cost', label: 'Cost' },
                    { value: 'latency', label: 'Latency' },
                ]}
            />
        </div>
    )
}
