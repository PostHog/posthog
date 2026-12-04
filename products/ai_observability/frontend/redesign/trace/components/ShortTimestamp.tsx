import { TZLabel } from 'lib/components/TZLabel'

export interface ShortTimestampProps {
    time: string
    /** Off inside a link, where the hover card's own buttons would also follow the link. */
    showPopover?: boolean
}

export function ShortTimestamp({ time, showPopover }: ShortTimestampProps): JSX.Element {
    return (
        <TZLabel
            time={time}
            timestampStyle="absolute"
            formatDate="MMM D,"
            formatTime="HH:mm"
            showPopover={showPopover}
        />
    )
}
