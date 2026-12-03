import { useActions, useValues } from 'kea'

import { LemonBanner, LemonSkeleton, LemonSwitch } from '@posthog/lemon-ui'

import { canCheckAgain } from './eligibilityNote'
import { SKIP_UNCHANGED_BUILDS_DESCRIPTION, SKIP_UNCHANGED_BUILDS_LABEL } from './skipUnchangedBuildsCopy'
import { skipUnchangedBuildsLogic } from './skipUnchangedBuildsLogic'

/** Render it only behind the `data-modeling-skip-unchanged-builds` flag: it loads the node and checks the query on mount. */
export function SkipUnchangedBuildsSwitch({
    savedQueryId,
    disabledReason,
}: {
    savedQueryId: string
    disabledReason?: string
}): JSX.Element | null {
    const logic = skipUnchangedBuildsLogic({ savedQueryId })
    const { node, nodeLoading, isMaterializedView, skipsUnchangedBuilds, note, saving } = useValues(logic)
    const { setSkipUnchangedBuilds, checkEligibilityAgain } = useActions(logic)

    if (nodeLoading && !node) {
        return <LemonSkeleton className="h-6 w-60" />
    }
    if (!isMaterializedView) {
        return null
    }
    return (
        <div className="flex flex-col gap-1 max-w-160">
            <LemonSwitch
                checked={skipsUnchangedBuilds}
                onChange={setSkipUnchangedBuilds}
                label={SKIP_UNCHANGED_BUILDS_LABEL}
                disabledReason={saving ? 'Saving' : disabledReason}
                loading={saving}
                data-attr="materialization-skip-unchanged-builds"
            />
            <div className="text-xs text-secondary">{SKIP_UNCHANGED_BUILDS_DESCRIPTION}</div>
            {note?.kind === 'checking' && <div className="text-xs text-secondary">{note.text}</div>}
            {note && note.kind !== 'checking' && (
                <LemonBanner
                    type="warning"
                    className="text-xs"
                    action={
                        canCheckAgain(note)
                            ? {
                                  children: 'Check again',
                                  onClick: checkEligibilityAgain,
                                  'data-attr': 'materialization-skip-unchanged-builds-check-again',
                              }
                            : undefined
                    }
                >
                    {note.text}
                </LemonBanner>
            )}
        </div>
    )
}
