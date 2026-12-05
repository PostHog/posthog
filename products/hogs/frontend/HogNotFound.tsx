import './hogWork.scss'

import { Button } from '@posthog/quill'

import { HogFloat } from './HogFloat'

export function HogNotFound({
    title,
    description,
    action,
    onAction,
}: {
    title: string
    description: string
    action: string
    onAction: () => void
}): JSX.Element {
    return (
        <section className="HogsWorkZero" role="status">
            <HogFloat size={112} />
            <h3>{title}</h3>
            <p>{description}</p>
            <Button variant="outline" onClick={onAction}>
                {action}
            </Button>
        </section>
    )
}
