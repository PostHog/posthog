import { useActions, useValues } from 'kea'

import { Button, Text } from '@posthog/quill'

import { humanFriendlyNumber } from 'lib/utils/numbers'

import { dataNodeLogic } from '~/queries/nodes/DataNode/dataNodeLogic'

export function QuillEventsTableFooter(): JSX.Element {
    const { numberOfRows, canLoadNextData, nextDataLoading, hasMoreData } = useValues(dataNodeLogic)
    const { loadNextData } = useActions(dataNodeLogic)

    return (
        <div className="flex items-center justify-between gap-2 px-3">
            <Text size="xs" className="text-muted-foreground tabular-nums">
                {eventCountLabel(numberOfRows ?? 0)}
            </Text>
            {canLoadNextData || nextDataLoading ? (
                <Button onClick={loadNextData} loading={nextDataLoading} data-attr="events-table-load-more">
                    Load more
                </Button>
            ) : hasMoreData ? (
                <Text size="xs" className="text-muted-foreground">
                    Reached the end of results
                </Text>
            ) : null}
        </div>
    )
}

function eventCountLabel(count: number): string {
    return `${humanFriendlyNumber(count)} ${count === 1 ? 'event' : 'events'}`
}
