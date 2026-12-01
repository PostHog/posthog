import { useDraggable } from '@dnd-kit/core'
import clsx from 'clsx'
import { useValues } from 'kea'

import { sendCalendarLogic } from './sendCalendarLogic'
import { SendCalendarSendButton } from './SendCalendarSendButton'
import { CalendarSend, moveBlockedReason } from './sendCalendarUtils'

export function SendCalendarDraggableSend({ send }: { send: CalendarSend }): JSX.Element {
    const { savingScheduleIds } = useValues(sendCalendarLogic)
    const canMove = !moveBlockedReason(send) && !(send.schedule && savingScheduleIds[send.schedule.id])
    const { setNodeRef, listeners, isDragging } = useDraggable({
        id: send.key,
        data: { send },
        disabled: !canMove,
    })

    return (
        <div
            ref={setNodeRef}
            {...listeners}
            className={clsx('min-w-0', canMove && 'cursor-grab', isDragging && 'opacity-40')}
        >
            <SendCalendarSendButton send={send} />
        </div>
    )
}
