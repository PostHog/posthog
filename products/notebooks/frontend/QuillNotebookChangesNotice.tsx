import { useActions, useValues } from 'kea'

import { IconInfo } from '@posthog/icons'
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
import { teamLogic } from 'scenes/teamLogic'
import { userLogic } from 'scenes/userLogic'

import { NotebookChangesDiffEditor } from './NotebookChangesDiffEditor'
import { notebookChangesLogic } from './notebookChangesLogic'

export function QuillNotebookChangesNotice({
    notebookId,
    markdown,
}: {
    notebookId: string
    markdown: string
}): JSX.Element | null {
    const { user } = useValues(userLogic)
    const { currentTeamId } = useValues(teamLogic)
    const logic = notebookChangesLogic({
        scope: user && currentTeamId ? JSON.stringify([user.id, currentTeamId, notebookId]) : null,
        markdown,
    })
    const { hasChanges, showChanges, previousVisit } = useValues(logic)
    const { setShowChanges } = useActions(logic)

    if (!hasChanges || !previousVisit) {
        return null
    }

    return (
        <div data-quill className="flex items-center">
            <Tooltip>
                <TooltipTrigger
                    render={
                        <Button
                            variant="outline"
                            size="sm"
                            icon={<IconInfo />}
                            onClick={() => setShowChanges(true)}
                            data-attr="notebook-review-changes"
                        >
                            Review changes
                        </Button>
                    }
                />
                <TooltipContent side="bottom">This notebook has changed since your last visit.</TooltipContent>
            </Tooltip>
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
