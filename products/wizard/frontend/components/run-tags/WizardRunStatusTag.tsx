import { IconCheckCircle, IconClock, IconMinus, IconX, IconXCircle } from '@posthog/icons'
import { Badge, Spinner } from '@posthog/quill-primitives'

import type { WizardRunApi } from '../../generated/api.schemas'

export function WizardRunStatusTag({
    status,
    nothingToSetUp = false,
}: {
    status: WizardRunApi['status']
    nothingToSetUp?: boolean
}): JSX.Element {
    if (status === 'completed' && nothingToSetUp) {
        return (
            <Badge variant="default">
                <IconMinus />
                Nothing to set up
            </Badge>
        )
    }

    if (status === 'completed') {
        return (
            <Badge variant="success">
                <IconCheckCircle />
                Completed
            </Badge>
        )
    }

    if (status === 'failed') {
        return (
            <Badge variant="destructive">
                <IconXCircle />
                Failed
            </Badge>
        )
    }

    if (status === 'running') {
        return (
            <Badge variant="warning">
                <Spinner />
                Running
            </Badge>
        )
    }

    if (status === 'cancelled') {
        return (
            <Badge variant="default">
                <IconX />
                Canceled
            </Badge>
        )
    }

    return (
        <Badge variant="warning">
            <IconClock />
            Starting
        </Badge>
    )
}
