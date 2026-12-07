import { Button } from '@posthog/quill'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

type ReturnVariableUsage = { nodeId: string; label: string }

/** What the output name footer says after the name: a validation error and the cells that read the dataframe. */
export function NotebookReturnVariableUsage({
    error,
    usages,
    onNavigate,
}: {
    error: string | null
    usages: ReturnVariableUsage[]
    onNavigate: (nodeId: string) => void
}): JSX.Element {
    const quillSurface = useQuillSurface()

    if (quillSurface) {
        return (
            <>
                {error ? <span className="text-destructive-foreground">{error}</span> : null}
                {usages.length > 0 ? (
                    <span className="flex flex-wrap items-center gap-1 text-muted-foreground">
                        Used in
                        {usages.map((usage) => (
                            <Button
                                key={usage.nodeId}
                                variant="link-muted"
                                size="inline"
                                onClick={() => onNavigate(usage.nodeId)}
                            >
                                {usage.label}
                            </Button>
                        ))}
                    </span>
                ) : null}
            </>
        )
    }

    return (
        <>
            {error ? <span className="text-danger">{error}</span> : null}
            {usages.length > 0 ? (
                <span className="text-muted">
                    Used in{' '}
                    {usages.map((usage) => (
                        <button
                            key={usage.nodeId}
                            type="button"
                            className="text-muted hover:text-default underline underline-offset-2 ml-1"
                            onClick={() => onNavigate(usage.nodeId)}
                        >
                            {usage.label}
                        </button>
                    ))}
                </span>
            ) : null}
        </>
    )
}
