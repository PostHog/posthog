import { useActions, useValues } from 'kea'

import { IconCopy } from '@posthog/icons'
import {
    Button,
    Card,
    CardAction,
    CardContent,
    CardHeader,
    Credenza,
    CredenzaBody,
    CredenzaContent,
    CredenzaDescription,
    CredenzaFooter,
    CredenzaHeader,
    CredenzaTitle,
    Text,
} from '@posthog/quill'

import { MarkdownTextDiff } from 'lib/components/MarkdownNotebook'
import type { NotebookCollaborationConflict } from 'lib/components/MarkdownNotebook'

import { notebookLogic } from './notebookLogic'
import {
    MERGE_CONFLICTS_DESCRIPTION,
    MERGE_CONFLICTS_TITLE,
    copyCollaboratorVersion,
    getMergeConflictMessage,
    isRemoteDeletion,
} from './notebookMergeConflicts'

function QuillConflictItem({ conflict }: { conflict: NotebookCollaborationConflict }): JSX.Element {
    return (
        <Card size="sm">
            <CardHeader>
                <Text size="xs" weight="medium" variant="muted" render={<span />}>
                    {getMergeConflictMessage(conflict)}
                </Text>
                {!isRemoteDeletion(conflict) && (
                    <CardAction>
                        <Button variant="outline" onClick={() => copyCollaboratorVersion(conflict)}>
                            <IconCopy />
                            Copy their version
                        </Button>
                    </CardAction>
                )}
            </CardHeader>
            <CardContent className="max-h-60 overflow-y-auto overflow-x-hidden break-words font-mono text-sm">
                <MarkdownTextDiff before={conflict.remoteMarkdown} after={conflict.localMarkdown} />
            </CardContent>
        </Card>
    )
}

export function QuillNotebookMergeConflictDetails(): JSX.Element {
    const { markdownMergeConflictDetails } = useValues(notebookLogic)
    const { dismissMarkdownMergeConflictDetails } = useActions(notebookLogic)

    return (
        <Credenza
            open={!!markdownMergeConflictDetails}
            onOpenChange={(open) => {
                if (!open) {
                    dismissMarkdownMergeConflictDetails()
                }
            }}
        >
            <CredenzaContent className="sm:max-w-180">
                <CredenzaHeader>
                    <CredenzaTitle>{MERGE_CONFLICTS_TITLE}</CredenzaTitle>
                    <CredenzaDescription>{MERGE_CONFLICTS_DESCRIPTION}</CredenzaDescription>
                </CredenzaHeader>
                <CredenzaBody viewportClassName="flex flex-col gap-3">
                    <div className="flex flex-wrap gap-4 text-xs">
                        <del className="bg-destructive text-destructive-foreground line-through">
                            A collaborator wrote
                        </del>
                        <ins className="bg-success text-success-foreground no-underline">Your version (kept)</ins>
                    </div>
                    {(markdownMergeConflictDetails ?? []).map((conflict, index) => (
                        <QuillConflictItem key={`${conflict.nodeId}-${index}`} conflict={conflict} />
                    ))}
                </CredenzaBody>
                <CredenzaFooter>
                    <Button variant="primary" onClick={dismissMarkdownMergeConflictDetails}>
                        Close
                    </Button>
                </CredenzaFooter>
            </CredenzaContent>
        </Credenza>
    )
}
