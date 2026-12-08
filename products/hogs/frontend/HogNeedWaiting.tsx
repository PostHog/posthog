import './hogChatEvent.scss'

import { IconClock } from '@posthog/icons'

export function HogNeedWaiting({ title }: { title: string }): JSX.Element {
    return (
        <div className="HogsChatProposal--resolved" data-attr="hogs-need-waiting">
            <p className="HogsChatProposal__resolved">
                <IconClock aria-hidden />
                <span className="HogsChatNeed__lines">
                    <span className="HogsChatNeed__question">{title}</span>
                    <span>Waiting for you</span>
                </span>
            </p>
        </div>
    )
}
