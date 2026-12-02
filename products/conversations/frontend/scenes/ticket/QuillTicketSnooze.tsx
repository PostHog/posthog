import { useState } from 'react'

import { IconChevronDown, IconX } from '@posthog/icons'
import { Button, ButtonGroup, Checkbox, DatePicker, Popover, PopoverContent, PopoverTrigger } from '@posthog/quill'

import { dayjs } from 'lib/dayjs'

/** When a snooze ends: a date and time in the future. Applying can also put the ticket on hold. */
export function QuillTicketSnooze({
    snoozedUntil,
    onSnooze,
    onHold,
    disabledReason,
}: {
    snoozedUntil: string | null
    onSnooze: (until: string | null) => void
    onHold: () => void
    disabledReason?: string
}): JSX.Element {
    const [open, setOpen] = useState(false)
    const [putOnHold, setPutOnHold] = useState(true)
    const value = snoozedUntil ? dayjs(snoozedUntil) : null

    return (
        <ButtonGroup>
            <Popover open={open} onOpenChange={setOpen}>
                <PopoverTrigger
                    render={
                        <Button variant="outline" size="sm" disabledReason={disabledReason} data-attr="ticket-snooze" />
                    }
                >
                    {value ? value.format('MMM D, HH:mm') : 'Not snoozed'}
                    <IconChevronDown />
                </PopoverTrigger>
                <PopoverContent align="end" className="w-auto gap-2 p-2">
                    <DatePicker
                        value={(value ?? dayjs().add(1, 'day').startOf('hour')).toDate()}
                        minDate={new Date()}
                        // The picker caps at today unless told otherwise; a snooze only points forward.
                        maxDate={dayjs().add(5, 'year').toDate()}
                        showTime
                        showTimeToggle={false}
                        onApply={(date) => {
                            onSnooze(dayjs(date).startOf('minute').toISOString())
                            if (putOnHold) {
                                onHold()
                            }
                            setOpen(false)
                        }}
                        onCancel={() => setOpen(false)}
                    />
                    <Checkbox checked={putOnHold} onCheckedChange={setPutOnHold} className="px-1">
                        Set status to on hold
                    </Checkbox>
                </PopoverContent>
            </Popover>
            {value ? (
                <Button
                    variant="outline"
                    size="icon-sm"
                    aria-label="Clear snooze"
                    tooltip="Clear snooze"
                    disabledReason={disabledReason}
                    onClick={() => onSnooze(null)}
                >
                    <IconX />
                </Button>
            ) : null}
        </ButtonGroup>
    )
}
