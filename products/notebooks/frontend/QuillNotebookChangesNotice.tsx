import { IconInfo, IconX } from '@posthog/icons'
import {
    Badge,
    Button,
    Credenza,
    CredenzaBody,
    CredenzaContent,
    CredenzaDescription,
    CredenzaFooter,
    CredenzaHeader,
    CredenzaTitle,
    Spinner,
    Tooltip,
    TooltipContent,
    TooltipTrigger,
} from '@posthog/quill'

import { TZLabel } from 'lib/components/TZLabel'

import { NotebookChangesDiffEditor } from './NotebookChangesDiffEditor'
import { useNotebookChangesNotice } from './useNotebookChangesNotice'

export function QuillNotebookChangesNotice({
    notebookId,
    markdown,
}: {
    notebookId: string
    markdown: string
}): JSX.Element | null {
    const { hasChanges, showChanges, previousVisit, setShowChanges, dismissChanges } = useNotebookChangesNotice(
        notebookId,
        markdown
    )

    if (!hasChanges || !previousVisit) {
        return null
    }

    return (
        <div data-quill className="flex items-center gap-1">
            <Tooltip>
                <TooltipTrigger
                    render={
                        <Button
                            variant="outline"
                            size="sm"
                            onClick={() => setShowChanges(true)}
                            data-attr="notebook-review-changes"
                        >
                            <IconInfo />
                            Review changes
                        </Button>
                    }
                />
                <TooltipContent side="bottom">This notebook has changed since your last visit.</TooltipContent>
            </Tooltip>
            <Button
                size="icon-sm"
                tooltip="Dismiss changes"
                aria-label="Dismiss changes"
                onClick={dismissChanges}
                data-attr="notebook-dismiss-changes"
            >
                <IconX />
            </Button>
            <Credenza open={showChanges} onOpenChange={setShowChanges}>
                <CredenzaContent className="sm:max-w-200">
                    <CredenzaHeader>
                        <CredenzaTitle>Changes since your last visit</CredenzaTitle>
                        <CredenzaDescription>
                            <span>Compared with the version you viewed </span>
                            <TZLabel time={new Date(previousVisit.viewedAt).toISOString()} />
                            <span> on this browser.</span>
                        </CredenzaDescription>
                    </CredenzaHeader>
                    <CredenzaBody viewportClassName="flex flex-col gap-2">
                        <div className="flex flex-wrap gap-2">
                            <Badge variant="destructive">Removed</Badge>
                            <Badge variant="success">Added</Badge>
                        </div>
                        <div className="break-words font-mono text-sm" data-attr="notebook-visit-diff">
                            <NotebookChangesDiffEditor
                                original={previousVisit.markdown}
                                modified={markdown}
                                fallback={
                                    <div className="flex justify-center py-4">
                                        <Spinner />
                                    </div>
                                }
                            />
                        </div>
                    </CredenzaBody>
                    <CredenzaFooter>
                        <Button variant="primary" onClick={() => setShowChanges(false)}>
                            Close
                        </Button>
                    </CredenzaFooter>
                </CredenzaContent>
            </Credenza>
        </div>
    )
}
