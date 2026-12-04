import { useValues } from 'kea'

import { IconCheckCircle } from '@posthog/icons'
import { Empty, EmptyDescription, EmptyHeader, EmptyTitle, IconStack, IconStackItem, Skeleton } from '@posthog/quill'

import { dataHealthSceneLogic } from './dataHealthSceneLogic'
import { DataHealthSignalSection } from './DataHealthSignalSection'

// pinned: the data-attr values in this file feed autocapture and dashboards, so renaming them breaks both.

/** A section for each signal that has failing items or could not load. Healthy signals stay out of the way. */
export function DataHealthNeedsAttention(): JSX.Element {
    const { signals } = useValues(dataHealthSceneLogic)

    const shown = signals.filter((signal) => signal.error !== null || (signal.rows?.length ?? 0) > 0)
    const pending = signals.some((signal) => signal.rows === null && signal.error === null)

    if (shown.length === 0) {
        if (pending) {
            return <Skeleton className="h-32 w-full" />
        }
        return (
            <Empty data-attr="data-health-all-healthy">
                <EmptyHeader>
                    <IconStack>
                        <IconStackItem color="var(--color-product-data-warehouse-light)">
                            <IconCheckCircle />
                        </IconStackItem>
                    </IconStack>
                    <EmptyTitle>Nothing needs attention</EmptyTitle>
                    <EmptyDescription>Nothing on this page is failing right now.</EmptyDescription>
                </EmptyHeader>
            </Empty>
        )
    }

    return (
        <div className="flex flex-col gap-3">
            {shown.map((signal) => (
                <DataHealthSignalSection key={signal.key} signal={signal} />
            ))}
            {pending && <Skeleton className="h-24 w-full" />}
        </div>
    )
}
