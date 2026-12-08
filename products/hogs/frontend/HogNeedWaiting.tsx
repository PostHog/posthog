import './hogChatEvent.scss'

import { IconClock } from '@posthog/icons'

export function HogNeedWaiting({ title }: { title: string }): JSX.Element {
    return (
        <div className="HogsChatProposal--resolved" data-attr="hogs-need-waiting">
            <p className="HogsChatProposal__resolved HogsNeedWaiting">
                <IconClock aria-hidden />
                <span className="HogsNeedWaiting__line">
                    <strong className="HogsNeedWaiting__status">Waiting for you</strong>
                    <span aria-hidden> · </span>
                    <span className="HogsNeedWaiting__title">{title}</span>
                </span>
            </p>
        </div>
    )
}
