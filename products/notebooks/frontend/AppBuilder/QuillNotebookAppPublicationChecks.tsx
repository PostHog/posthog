import { useState } from 'react'

import {
    AlertDialog,
    AlertDialogClose,
    AlertDialogContent,
    AlertDialogDescription,
    AlertDialogFooter,
    AlertDialogHeader,
    AlertDialogTitle,
    Button,
    Card,
    CardContent,
    CardHeader,
    CardTitle,
    Collapsible,
    CollapsibleContent,
    CollapsibleTrigger,
    Text,
} from '@posthog/quill'

import { TZLabel } from 'lib/components/TZLabel'

import type { NotebookAppReleaseReviewApi } from '../generated/api.schemas'

export function QuillNotebookAppPublicationChecks({
    title,
    releaseReview,
    checkAgainDisabledReason,
    restoreDisabledReason,
    onCheckAgain,
    onRestore,
    onOpenSource,
}: {
    title: string
    releaseReview: NotebookAppReleaseReviewApi | null
    checkAgainDisabledReason: string | undefined
    restoreDisabledReason: string | undefined
    onCheckAgain: () => void
    onRestore: () => void
    onOpenSource: (nodeId: string) => void
}): JSX.Element {
    const [restoreOpen, setRestoreOpen] = useState(false)
    const hasDetails =
        !!releaseReview?.problems.length || !!releaseReview?.results_as_of || !!releaseReview?.dependencies?.length
    return (
        <Card size="sm" data-quill role="region" aria-label="Publication checks">
            <CardHeader className="flex flex-wrap items-center justify-between gap-2">
                <CardTitle>{title}</CardTitle>
                <div className="flex flex-wrap gap-2">
                    <Button variant="outline" disabledReason={checkAgainDisabledReason} onClick={onCheckAgain}>
                        Check again
                    </Button>
                    {releaseReview?.has_previous && (
                        <Button disabledReason={restoreDisabledReason} onClick={() => setRestoreOpen(true)}>
                            Restore previous release
                        </Button>
                    )}
                </div>
            </CardHeader>
            {hasDetails && (
                <CardContent className="flex flex-col gap-2">
                    {releaseReview?.problems.length ? (
                        <ul className="m-0 flex list-disc flex-col gap-1 pl-4">
                            {releaseReview.problems.map((problem, index) => (
                                <li key={index}>
                                    <Text size="xs">{problem}</Text>
                                </li>
                            ))}
                        </ul>
                    ) : null}
                    {releaseReview?.results_as_of && (
                        <Text size="xs" variant="muted" render={<p className="m-0" />}>
                            <span>Oldest displayed result ran </span>
                            <TZLabel time={releaseReview.results_as_of} />
                            <span>.</span>
                        </Text>
                    )}
                    {!!releaseReview?.dependencies?.length && (
                        <Collapsible>
                            <CollapsibleTrigger>Data dependencies</CollapsibleTrigger>
                            <CollapsibleContent>
                                <ul className="m-0 flex flex-col gap-1 pl-4">
                                    {releaseReview.dependencies.map((cell) => (
                                        <li key={cell.node_id} className="flex flex-wrap items-center gap-1">
                                            <Button variant="link" size="sm" onClick={() => onOpenSource(cell.node_id)}>
                                                {cell.dataframe}
                                            </Button>
                                            {cell.upstream.length > 0 && (
                                                <Text size="xs" variant="muted">
                                                    reads {cell.upstream.join(', ')}
                                                </Text>
                                            )}
                                        </li>
                                    ))}
                                </ul>
                            </CollapsibleContent>
                        </Collapsible>
                    )}
                </CardContent>
            )}
            <AlertDialog open={restoreOpen} onOpenChange={setRestoreOpen}>
                <AlertDialogContent>
                    <AlertDialogHeader>
                        <AlertDialogTitle>Restore the previous release?</AlertDialogTitle>
                        <AlertDialogDescription>
                            Viewers will see the preceding release. You can keep editing your current draft.
                        </AlertDialogDescription>
                    </AlertDialogHeader>
                    <AlertDialogFooter>
                        <AlertDialogClose render={<Button variant="outline" />}>Cancel</AlertDialogClose>
                        <Button
                            variant="primary"
                            onClick={() => {
                                setRestoreOpen(false)
                                onRestore()
                            }}
                        >
                            Restore release
                        </Button>
                    </AlertDialogFooter>
                </AlertDialogContent>
            </AlertDialog>
        </Card>
    )
}
