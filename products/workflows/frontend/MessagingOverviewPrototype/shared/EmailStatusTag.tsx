// PROTOTYPE (throwaway).
import { LemonTag } from '@posthog/lemon-ui'

import { EmailStatus, STATUS_TAG } from '../prototypeData'

export function EmailStatusTag({ status }: { status: EmailStatus }): JSX.Element {
    const tag = STATUS_TAG[status]
    return (
        <LemonTag type={tag.type} size="small">
            {tag.label}
        </LemonTag>
    )
}
