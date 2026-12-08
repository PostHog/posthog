import { useValues } from 'kea'
import posthog from 'posthog-js'
import { useEffect, useState } from 'react'

import { IconX } from '@posthog/icons'
import { Button, Item, ItemActions, ItemContent, ItemDescription } from '@posthog/quill'

import { TZLabel } from 'lib/components/TZLabel'
import { readLogoutScoped, writeLogoutScoped } from 'lib/utils/logoutScopedStorage'
import { materializationJobsLogic } from 'scenes/data-warehouse/saved_queries/materializationJobsLogic'

import { nodeDetailSceneLogic } from './nodeDetailSceneLogic'
import { scheduleOverrunMessage } from './scheduleOverrunMessage'

const SCHEDULE_OVERRUN_NOTICE_SHOWN_EVENT = 'model schedule overrun notice shown'

export function QuillScheduleOverrunNotice({ id }: { id: string }): JSX.Element | null {
    const { node, savedQuery: initialSavedQuery } = useValues(nodeDetailSceneLogic({ id }))
    const { savedQuery: currentSavedQuery } = useValues(
        materializationJobsLogic({
            viewId: node?.saved_query_id ?? '',
            kind: node?.type === 'endpoint' ? 'endpoint' : 'view',
        })
    )
    const [dismissedAt, setDismissedAt] = useState<string | null>(null)
    const overrun = (currentSavedQuery ?? initialSavedQuery)?.schedule_overrun
    const dismissKey = `schedule-overrun-dismissed:${node?.saved_query_id}`

    const visible = !!overrun && dismissedAt !== overrun.at && readLogoutScoped<string>(dismissKey) !== overrun.at
    const shownAt = visible ? overrun.at : null
    const intervalSeconds = overrun?.interval_seconds
    const durationSeconds = overrun?.duration_seconds

    useEffect(() => {
        if (shownAt) {
            posthog.capture(SCHEDULE_OVERRUN_NOTICE_SHOWN_EVENT, {
                interval_seconds: intervalSeconds,
                duration_seconds: durationSeconds,
            })
        }
    }, [shownAt, intervalSeconds, durationSeconds])

    if (!visible || !overrun) {
        return null
    }

    const dismiss = (): void => {
        writeLogoutScoped(dismissKey, overrun.at)
        setDismissedAt(overrun.at)
    }

    return (
        <Item variant="outline" size="sm" tone="warning" className="flex-wrap" data-attr="schedule-overrun-notice">
            <ItemContent className="min-w-0">
                <ItemDescription className="line-clamp-none">
                    <span>{scheduleOverrunMessage(overrun.interval_seconds, overrun.duration_seconds)}</span>{' '}
                    <span>
                        The run started <TZLabel time={overrun.at} />.
                    </span>{' '}
                    <span>
                        Make the slowest of these models faster, or set them and the models that read them to refresh
                        less often.
                    </span>
                </ItemDescription>
            </ItemContent>
            <ItemActions>
                <Button
                    size="icon-sm"
                    onClick={dismiss}
                    aria-label="Dismiss"
                    tooltip="Dismiss"
                    data-attr="schedule-overrun-notice-dismiss"
                >
                    <IconX />
                </Button>
            </ItemActions>
        </Item>
    )
}
