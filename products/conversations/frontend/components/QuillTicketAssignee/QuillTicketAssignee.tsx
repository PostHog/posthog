import { useValues } from 'kea'

import { Text } from '@posthog/quill'

import { QuillPersonAvatar } from 'lib/components/QuillPersonAvatar/QuillPersonAvatar'
import { fullName } from 'lib/utils/strings'

import { assigneeSelectLogic } from '../Assignee/assigneeSelectLogic'
import type { TicketAssignee } from '../Assignee/types'

export function QuillTicketAssignee({ assignee }: { assignee: TicketAssignee | undefined }): JSX.Element {
    const { resolveAssignee } = useValues(assigneeSelectLogic)
    const resolved = resolveAssignee(assignee ?? null)

    if (!resolved) {
        return (
            <Text size="xs" variant="muted" render={<span />}>
                Unassigned
            </Text>
        )
    }

    const name = resolved.type === 'user' ? fullName(resolved.user) : resolved.role.name
    return (
        <div className="flex min-w-0 items-center gap-2">
            <QuillPersonAvatar
                name={name}
                email={resolved.type === 'user' ? resolved.user.email : undefined}
                size="xs"
            />
            <Text size="xs" render={<span />} className="truncate">
                {name}
            </Text>
        </div>
    )
}
