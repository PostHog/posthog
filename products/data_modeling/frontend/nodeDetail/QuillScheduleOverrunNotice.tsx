import { useValues } from 'kea'
import { useState } from 'react'

import { IconX } from '@posthog/icons'
import { Button, Item, ItemActions, ItemContent, ItemDescription } from '@posthog/quill'

import { dayjs } from 'lib/dayjs'
import { readLogoutScoped, writeLogoutScoped } from 'lib/utils/logoutScopedStorage'
import { materializationJobsLogic } from 'scenes/data-warehouse/saved_queries/materializationJobsLogic'
import { everyCadence } from 'scenes/data-warehouse/saved_queries/PlanFloorClampBanner'

import { nodeDetailSceneLogic } from './nodeDetailSceneLogic'

const MINUTES_SHOWN_AS_HOURS = 120

function runLength(seconds: number): string {
    const minutes = Math.round(seconds / 60)
    return minutes < MINUTES_SHOWN_AS_HOURS ? `${minutes} minutes` : `${Math.round(minutes / 60)} hours`
}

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

    if (!overrun || dismissedAt === overrun.at || readLogoutScoped<string>(dismissKey) === overrun.at) {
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
                    A scheduled run {dayjs(overrun.at).fromNow()} took {runLength(overrun.duration_seconds)}, but this
                    model refreshes {everyCadence(overrun.interval_seconds)}, so the next refresh may have been skipped.
                    Make the slowest queries faster, or set them and the models that read them to refresh less often.
                </ItemDescription>
            </ItemContent>
            <ItemActions>
                <Button size="icon-sm" onClick={dismiss} aria-label="Dismiss" tooltip="Dismiss">
                    <IconX />
                </Button>
            </ItemActions>
        </Item>
    )
}
