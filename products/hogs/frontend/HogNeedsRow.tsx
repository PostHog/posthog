import './hogWork.scss'

import { IconChevronRight } from '@posthog/icons'

import { HogTime } from './HogTime'

export function HogNeedsRow(props: {
    icon: JSX.Element
    tone?: 'danger'
    title: string
    detail?: string | null
    meta?: string
    time?: string
    onOpen: () => void
}): JSX.Element {
    return (
        <button type="button" className="HogsNeedsRow" data-tone={props.tone} onClick={props.onOpen}>
            <span className="HogsNeedsRow__icon">{props.icon}</span>
            <span className="HogsNeedsRow__text">
                <strong>{props.title}</strong>
                {props.detail && <small>{props.detail}</small>}
            </span>
            <span className="HogsNeedsRow__meta">
                {props.meta && <small>{props.meta}</small>}
                {props.time && (
                    <time dateTime={props.time}>
                        <HogTime time={props.time} popover={false} />
                    </time>
                )}
                <IconChevronRight />
            </span>
        </button>
    )
}
