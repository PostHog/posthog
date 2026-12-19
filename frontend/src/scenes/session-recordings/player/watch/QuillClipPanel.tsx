import { Button, Field, FieldDescription, FieldLabel, ToggleGroup, ToggleGroupItem } from '@posthog/quill'

import { ExporterFormat } from '~/types'

import { ClipDurationOption } from '../controller/clipRange'

const FORMATS = [
    {
        value: ExporterFormat.MP4,
        label: 'MP4',
        hint: 'Video file. Higher quality, better for detailed analysis.',
        'data-attr': 'replay-screenshot-mp4',
    },
    {
        value: ExporterFormat.GIF,
        label: 'GIF',
        hint: 'Animated GIF. Smaller file size, good for sharing.',
        'data-attr': 'replay-screenshot-gif',
    },
]

export function QuillClipPanel({
    startClip,
    endClip,
    current,
    format,
    onFormatChange,
    duration,
    onDurationChange,
    durationOptions,
    createDisabledReason,
    onCreate,
}: {
    startClip: string
    endClip: string
    current: string
    format: ExporterFormat
    onFormatChange: (format: ExporterFormat) => void
    duration: number
    onDurationChange: (duration: number) => void
    durationOptions: ClipDurationOption[]
    createDisabledReason?: string
    onCreate: () => void
}): JSX.Element {
    return (
        <div
            data-quill
            className="absolute bottom-4 right-4 z-20 flex w-64 flex-col gap-3 rounded-lg border border-border bg-card p-3 text-foreground shadow-lg"
        >
            <div className="text-center">
                <div className="text-sm font-medium">
                    <span>Clipping from&nbsp;</span>
                    <span translate="no">
                        {startClip} to {endClip}
                    </span>
                </div>
                <div className="text-xs text-muted-foreground">
                    <span>centered around&nbsp;</span>
                    <span translate="no">{current}</span>
                </div>
            </div>
            <Field>
                <FieldLabel>Format</FieldLabel>
                <ToggleGroup
                    variant="outline"
                    size="sm"
                    aria-label="Format"
                    className="w-full"
                    value={[format]}
                    onValueChange={(next: string[]) => next[0] && onFormatChange(next[0] as ExporterFormat)}
                >
                    {FORMATS.map((option) => (
                        <ToggleGroupItem
                            key={option.value}
                            value={option.value}
                            className="flex-1"
                            data-attr={option['data-attr']}
                        >
                            {option.label}
                        </ToggleGroupItem>
                    ))}
                </ToggleGroup>
                <FieldDescription>{FORMATS.find((option) => option.value === format)?.hint}</FieldDescription>
            </Field>
            <Field>
                <FieldLabel>Duration</FieldLabel>
                <ToggleGroup
                    variant="outline"
                    size="sm"
                    aria-label="Duration"
                    className="w-full"
                    value={[String(duration)]}
                    onValueChange={(next: string[]) => next[0] && onDurationChange(Number(next[0]))}
                >
                    {durationOptions.map((option) => (
                        <ToggleGroupItem
                            key={option.value}
                            value={String(option.value)}
                            className="flex-1 px-0"
                            data-attr={option['data-attr']}
                        >
                            {option.label}
                        </ToggleGroupItem>
                    ))}
                </ToggleGroup>
            </Field>
            <Button
                variant="primary"
                className="mx-auto"
                disabledReason={createDisabledReason}
                data-attr="replay-clip-create"
                onClick={onCreate}
            >
                Create clip
            </Button>
        </div>
    )
}
