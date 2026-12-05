import { Button, Spinner, Text } from '@posthog/quill'

export function QuillNotebookInsightDataframeFooter({
    returnVariable,
    validationError,
    isPreparing,
    error,
    unsupported,
    hasRun,
    retry,
}: {
    returnVariable: string
    validationError: string | null
    isPreparing: boolean
    error: string | null
    unsupported: boolean
    hasRun: boolean
    retry: () => void
}): JSX.Element {
    if (validationError) {
        return (
            <Text size="xs" variant="destructive">
                {validationError}
            </Text>
        )
    }
    if (isPreparing) {
        return (
            <span className="flex items-center gap-1">
                <Spinner />
                <span>Preparing {returnVariable}</span>
            </span>
        )
    }
    if (error) {
        return (
            <span className="flex flex-wrap items-center gap-1">
                <Text size="xs" variant={unsupported ? 'muted' : 'destructive'}>
                    {error}
                </Text>
                {!unsupported && (
                    <Button size="sm" onClick={retry}>
                        Try again
                    </Button>
                )}
            </span>
        )
    }
    if (hasRun) {
        return (
            <Button size="sm" onClick={retry}>
                Refresh dataframe
            </Button>
        )
    }
    return (
        <Text size="xs" variant="muted">
            Prepared when used
        </Text>
    )
}
