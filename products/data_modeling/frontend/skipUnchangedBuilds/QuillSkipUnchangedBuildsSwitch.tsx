import { useActions, useValues } from 'kea'

import { IconWarning } from '@posthog/icons'
import {
    Button,
    Callout,
    CalloutActions,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    Field,
    FieldDescription,
    Skeleton,
    Switch,
    Text,
} from '@posthog/quill'

import { canCheckAgain } from './eligibilityNote'
import { SKIP_UNCHANGED_BUILDS_DESCRIPTION, SKIP_UNCHANGED_BUILDS_LABEL } from './skipUnchangedBuildsCopy'
import { skipUnchangedBuildsLogic } from './skipUnchangedBuildsLogic'

/** Render it only behind the `data-modeling-skip-unchanged-builds` flag: it loads the node and checks the query on mount. */
export function QuillSkipUnchangedBuildsSwitch({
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
        return <Skeleton className="h-6 w-60 max-w-full" />
    }
    if (!isMaterializedView) {
        return null
    }
    return (
        <div className="flex flex-col gap-2 max-w-160">
            <Field>
                {/* The label is the switch's child, so hovering it shows why the switch is disabled. */}
                <Switch
                    checked={skipsUnchangedBuilds}
                    onCheckedChange={(checked: boolean) => setSkipUnchangedBuilds(checked)}
                    disabledReason={saving ? 'Saving' : disabledReason}
                    data-attr="materialization-skip-unchanged-builds"
                >
                    {SKIP_UNCHANGED_BUILDS_LABEL}
                </Switch>
                <FieldDescription>{SKIP_UNCHANGED_BUILDS_DESCRIPTION}</FieldDescription>
            </Field>
            {note?.kind === 'checking' && (
                <Text size="xs" variant="muted" className="m-0">
                    {note.text}
                </Text>
            )}
            {note && note.kind !== 'checking' && (
                <Callout tone="warning" data-attr="materialization-skip-unchanged-builds-note">
                    <CalloutIcon>
                        <IconWarning />
                    </CalloutIcon>
                    <CalloutContent>
                        <CalloutDescription className="text-xs">{note.text}</CalloutDescription>
                    </CalloutContent>
                    {canCheckAgain(note) && (
                        <CalloutActions>
                            <Button
                                variant="outline"
                                size="sm"
                                onClick={checkEligibilityAgain}
                                data-attr="materialization-skip-unchanged-builds-check-again"
                            >
                                Check again
                            </Button>
                        </CalloutActions>
                    )}
                </Callout>
            )}
        </div>
    )
}
