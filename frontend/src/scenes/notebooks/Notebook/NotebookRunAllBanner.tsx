import { useActions, useValues } from 'kea'

import {
    Button,
    Callout,
    CalloutActions,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    Spinner as QuillSpinner,
} from '@posthog/quill'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { Spinner } from 'lib/lemon-ui/Spinner'

import { notebookRunLogic } from './notebookRunLogic'

/**
 * Progress for a whole-notebook run, above the document. Styled like the downstream-run banner
 * on a cell, because it is the same kind of nudge rather than an error state.
 */
export const NotebookRunAllBanner = ({ shortId }: { shortId: string }): JSX.Element | null => {
    const { isRunning, isInterrupting, progressLabel } = useValues(notebookRunLogic({ shortId }))
    const { interruptRun } = useActions(notebookRunLogic({ shortId }))
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')

    if (!isRunning) {
        return null
    }

    const label = progressLabel ?? 'Starting the run'
    const stopProps = {
        onClick: () => interruptRun(),
        loading: isInterrupting,
        disabledReason: isInterrupting ? 'Stopping the run' : undefined,
        'data-attr': 'notebook-run-all-banner-stop',
    }

    if (todayRailNav) {
        return (
            <div data-quill className="mx-2 mt-1">
                <Callout tone="info" toneLabel={null} aria-live="polite">
                    <CalloutIcon>
                        <QuillSpinner />
                    </CalloutIcon>
                    <CalloutContent>
                        <CalloutDescription>{label}</CalloutDescription>
                    </CalloutContent>
                    <CalloutActions>
                        <Button variant="outline" {...stopProps}>
                            Stop
                        </Button>
                    </CalloutActions>
                </Callout>
            </div>
        )
    }

    return (
        <div className="mx-2 mt-1 flex flex-wrap items-center gap-2 rounded border border-accent bg-accent-highlight-secondary p-2 text-xs">
            <Spinner textColored />
            <span>{label}</span>
            <LemonButton type="secondary" size="xsmall" {...stopProps}>
                Stop
            </LemonButton>
        </div>
    )
}
