import './hogsWorkspace.scss'
import './hogKnowledge.scss'

import { useAsyncActions, useValues } from 'kea'
import { useEffect, useState } from 'react'

import { Callout, CalloutContent, CalloutDescription, CalloutIcon, Switch } from '@posthog/quill'

import type {
    HogPermissionGroupApi,
    HogPermissionRowApi,
    HogPermissionValueEnumApi,
    HogTopicStateApi,
} from './generated/api.schemas'
import { hogCommandLogic } from './hogCommandLogic'
import { HogPermissionGroup } from './HogPermissionGroup'
import { HogPermissionRow } from './HogPermissionRow'
import {
    confirmsDefault,
    fromAllowAll,
    limitsRepositories,
    POSTHOG_CHANGES_GROUP,
    rowNote,
    underAllowAll,
} from './hogPermissionValues'
import { HogSectionProps } from './hogSections'

interface PendingPermission {
    key: string
    value: HogPermissionValueEnumApi
}

export function HogPermissions({
    context,
    project,
    hog,
    item,
}: HogSectionProps & { context: HogTopicStateApi }): JSX.Element {
    const commandLogic = hogCommandLogic({ project, hog, intent: 'permissions' })
    const { busy, error } = useValues(commandLogic)
    const { runCommand: run } = useAsyncActions(commandLogic)
    const [pending, setPending] = useState<PendingPermission>()
    const allowAll = context.topic.posthog_changes === 'allow_all'
    const groups = context.permissions ?? []
    useEffect(() => {
        if (item) {
            document.getElementById(item)?.scrollIntoView({ block: 'center' })
        }
    }, [item])
    const pendingFor = (row: HogPermissionRowApi): boolean => pending?.key === row.key
    const shown = (row: HogPermissionRowApi): HogPermissionValueEnumApi =>
        pending && pendingFor(row) ? pending.value : row.effective_value
    const inherited = (row: HogPermissionRowApi): boolean => !pendingFor(row) && fromAllowAll(row)
    const unconfirmed = (row: HogPermissionRowApi): boolean => !pendingFor(row) && confirmsDefault(row)
    const change = async (row: HogPermissionRowApi, value: HogPermissionValueEnumApi): Promise<void> => {
        setPending({ key: row.key, value })
        await run({
            kind: 'SetPermission',
            key: row.key,
            value,
            ...(limitsRepositories(row) ? { detail: row.detail } : {}),
        })
        setPending(undefined)
    }
    const note = (row: HogPermissionRowApi): string | null =>
        inherited(row) ? 'From Allow all' : rowNote(row, shown(row))
    const askOff = (group: HogPermissionGroupApi): string | null =>
        underAllowAll(group, allowAll) ? 'Off while Allow all is on. Turn it off to use Ask again.' : null
    const allowAllSwitch = (group: HogPermissionGroupApi): JSX.Element | undefined =>
        group.key === POSTHOG_CHANGES_GROUP ? (
            <Switch
                size="sm"
                className="HogsPermissionGroup__switch"
                checked={allowAll}
                disabled={busy}
                data-attr="hogs-permissions-allow-all"
                onCheckedChange={(checked: boolean) =>
                    void run({ kind: 'SetPostHogChanges', posthog_changes: checked ? 'allow_all' : 'ask_first' })
                }
            >
                Allow all
            </Switch>
        ) : undefined
    const allowAllNotice = (group: HogPermissionGroupApi): JSX.Element | undefined =>
        group.key === POSTHOG_CHANGES_GROUP && allowAll ? (
            <Callout tone="warning" className="HogsPermissionGroup__notice">
                <CalloutIcon />
                <CalloutContent>
                    <CalloutDescription>
                        This Hog changes PostHog data in every area below without asking, unless it is set to Deny. Flag
                        changes reach your users right away.
                    </CalloutDescription>
                </CalloutContent>
            </Callout>
        ) : undefined
    return (
        <div className="HogsSection HogsKnowledge" data-section="permissions">
            <p className="HogsSectionIntro">
                Choose what this Hog may do on its own. With Ask, it checks with you in chat first.
            </p>
            {error && (
                <p role="alert" className="text-danger">
                    {error}
                </p>
            )}
            {groups.map((group) => (
                <HogPermissionGroup
                    key={group.key}
                    group={group}
                    action={allowAllSwitch(group)}
                    notice={allowAllNotice(group)}
                >
                    {group.rows.map((row) => (
                        <HogPermissionRow
                            key={row.key}
                            row={row}
                            value={shown(row)}
                            quiet={inherited(row) || unconfirmed(row)}
                            note={note(row)}
                            askOffReason={askOff(group)}
                            lockedReason={row.locked ? 'Set for the whole project' : null}
                            selected={row.key === item}
                            disabled={busy}
                            onChange={(value) => void change(row, value)}
                        />
                    ))}
                </HogPermissionGroup>
            ))}
        </div>
    )
}
