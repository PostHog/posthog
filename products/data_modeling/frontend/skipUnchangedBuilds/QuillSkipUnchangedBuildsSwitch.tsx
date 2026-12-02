import { useActions, useValues } from 'kea'
import { useId } from 'react'

import { IconWarning } from '@posthog/icons'
import {
    Callout,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    Field,
    FieldContent,
    FieldDescription,
    FieldLabel,
    Skeleton,
    Switch,
    Text,
} from '@posthog/quill'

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
    const switchId = useId()
    const logic = skipUnchangedBuildsLogic({ savedQueryId })
    const { node, nodeLoading, isMaterializedView, skipsUnchangedBuilds, note, saving } = useValues(logic)
    const { setSkipUnchangedBuilds } = useActions(logic)

    if (nodeLoading && !node) {
        return <Skeleton className="h-6 w-60 max-w-full" />
    }
    if (!isMaterializedView) {
        return null
    }
    return (
        <div className="flex flex-col gap-2 max-w-160">
            <Field orientation="horizontal">
                <Switch
                    id={switchId}
                    checked={skipsUnchangedBuilds}
                    onCheckedChange={(checked: boolean) => setSkipUnchangedBuilds(checked)}
                    disabledReason={saving ? 'Saving' : disabledReason}
                    data-attr="materialization-skip-unchanged-builds"
                />
                <FieldContent>
                    <FieldLabel htmlFor={switchId}>{SKIP_UNCHANGED_BUILDS_LABEL}</FieldLabel>
                    <FieldDescription>{SKIP_UNCHANGED_BUILDS_DESCRIPTION}</FieldDescription>
                </FieldContent>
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
                </Callout>
            )}
        </div>
    )
}
