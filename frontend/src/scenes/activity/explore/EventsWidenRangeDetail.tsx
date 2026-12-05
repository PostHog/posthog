import { Button } from '@posthog/quill'

import { LemonButton } from 'lib/lemon-ui/LemonButton'

export interface EventsWidenRangeDetailProps {
    label: string
    onWiden: () => void
    quill: boolean
}

export function EventsWidenRangeDetail({ label, onWiden, quill }: EventsWidenRangeDetailProps): JSX.Element {
    return (
        <div className="flex flex-col items-center gap-2">
            <span>Try changing the date range, or pick another action, event or breakdown.</span>
            {quill ? (
                <Button variant="outline" data-attr="events-empty-widen-date-range" onClick={onWiden}>
                    {label}
                </Button>
            ) : (
                <LemonButton type="secondary" size="small" data-attr="events-empty-widen-date-range" onClick={onWiden}>
                    {label}
                </LemonButton>
            )}
        </div>
    )
}
