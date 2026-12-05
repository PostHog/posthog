import { IconPlay, IconWarning } from '@posthog/icons'
import { Button, Callout, CalloutContent, CalloutDescription, CalloutIcon, Text } from '@posthog/quill'

export function QuillViewerComputeControls({
    runLabel,
    hint,
    loading,
    error,
    onRun,
}: {
    runLabel: string
    hint: string
    loading: boolean
    error: string | null | undefined
    onRun: () => void
}): JSX.Element {
    return (
        <div data-quill className="flex flex-col gap-2">
            <div className="flex flex-wrap items-center gap-2">
                <Button variant="outline" onClick={onRun} loading={loading}>
                    <IconPlay />
                    {runLabel}
                </Button>
                <Text size="xs" variant="muted">
                    {hint}
                </Text>
            </div>
            {error && (
                <Callout tone="destructive">
                    <CalloutIcon>
                        <IconWarning />
                    </CalloutIcon>
                    <CalloutContent>
                        <CalloutDescription>{error}</CalloutDescription>
                    </CalloutContent>
                </Callout>
            )}
        </div>
    )
}
