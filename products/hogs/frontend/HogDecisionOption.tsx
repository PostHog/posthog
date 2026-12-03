import './hogDecision.scss'

import { IconArrowRight } from '@posthog/icons'

export function HogDecisionOption(props: {
    label: string
    hint?: string
    disabled?: boolean
    onClick: () => void
}): JSX.Element {
    return (
        <button type="button" className="HogsDecision__option" disabled={props.disabled} onClick={props.onClick}>
            <span>
                <strong>{props.label}</strong>
                {props.hint && <small>{props.hint}</small>}
            </span>
            <IconArrowRight />
        </button>
    )
}
