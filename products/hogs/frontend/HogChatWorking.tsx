import './hogStatus.scss'

import { useLayoutEffect, useRef } from 'react'

import { HogChatActivity } from './HogChatActivity'
import { rememberPlace } from './keepInPlace'

export function HogChatWorking({
    project,
    hog,
    thread,
    revision,
}: {
    project: number
    hog: string
    thread: string
    revision: number
}): JSX.Element {
    const box = useRef<HTMLDivElement>(null)
    useLayoutEffect(() => {
        const element = box.current
        return () => rememberPlace(thread, element?.querySelector('.HogsWork__summary') ?? element)
    }, [thread])
    return (
        <div ref={box} className="HogsChatWorking" data-attr="hogs-chat-working">
            <HogChatActivity project={project} hog={hog} thread={thread} revision={revision} />
        </div>
    )
}
