import { useActions, useValues } from 'kea'

import { LemonBanner, LemonButton, LemonModal, Spinner } from '@posthog/lemon-ui'

import { TZLabel } from 'lib/components/TZLabel'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { teamLogic } from 'scenes/teamLogic'
import { userLogic } from 'scenes/userLogic'

import { NotebookChangesDiffEditor } from './NotebookChangesDiffEditor'
import { notebookChangesLogic } from './notebookChangesLogic'
import { QuillNotebookChangesNotice } from './QuillNotebookChangesNotice'

export function NotebookChangesNotice({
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
    const { setShowChanges, dismissChanges } = useActions(logic)
    const quillSurface = useQuillSurface()
    if (!hasChanges || !previousVisit) {
        return null
    }
    if (quillSurface) {
        return (
            <QuillNotebookChangesNotice
                previousMarkdown={previousVisit.markdown}
                previousViewedAt={new Date(previousVisit.viewedAt).toISOString()}
                markdown={markdown}
                showChanges={showChanges}
                setShowChanges={setShowChanges}
                dismissChanges={dismissChanges}
            />
        )
    }
    return (
        <>
            <LemonBanner
                type="info"
                className="mb-4"
                onClose={dismissChanges}
                action={{ children: 'Review changes', onClick: () => setShowChanges(true) }}
            >
                This notebook has changed since your last visit on this browser.
            </LemonBanner>
            <LemonModal
                isOpen={showChanges}
                onClose={() => setShowChanges(false)}
                title="Changes since your last visit"
                width={800}
                footer={
                    <LemonButton type="primary" onClick={() => setShowChanges(false)}>
                        Close
                    </LemonButton>
                }
            >
                <p>
                    Compared with the version you viewed{' '}
                    <TZLabel time={new Date(previousVisit.viewedAt).toISOString()} /> on this browser.
                </p>
                <div className="flex flex-wrap gap-4 mb-3 text-sm">
                    <del className="text-danger bg-danger-highlight">Removed</del>
                    <ins className="text-success bg-success-highlight no-underline">Added</ins>
                </div>
                <div
                    className="max-h-[60vh] overflow-y-auto overflow-x-hidden break-words font-mono text-sm"
                    data-attr="notebook-visit-diff"
                >
                    <NotebookChangesDiffEditor
                        original={previousVisit.markdown}
                        modified={markdown}
                        fallback={
                            <div className="flex justify-center my-4">
                                <Spinner className="text-2xl" />
                            </div>
                        }
                    />
                </div>
            </LemonModal>
        </>
    )
}
