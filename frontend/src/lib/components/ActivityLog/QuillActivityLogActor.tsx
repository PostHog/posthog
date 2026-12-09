import { Tooltip, TooltipContent, TooltipTrigger } from '@posthog/quill'

import { QuillPersonAvatar } from 'lib/components/QuillPersonAvatar/QuillPersonAvatar'
import { ProfilePicture } from 'lib/lemon-ui/ProfilePicture'

import { HumanizedActivityLogItem, serviceAccountActorUser } from './humanizeActivity'

/** The avatar of whoever made a change, with their email or account type on hover when the row may reveal it. */
export function QuillActivityLogActor({ logItem }: { logItem: HumanizedActivityLogItem }): JSX.Element {
    const avatar = logItem.isServiceAccount ? (
        <ProfilePicture user={serviceAccountActorUser(logItem)} size="md" />
    ) : (
        <QuillPersonAvatar
            name={logItem.name ?? ''}
            email={logItem.email ?? undefined}
            system={logItem.isSystem || logItem.wasImpersonated}
        />
    )

    if (!logItem.actorHint) {
        return <span className="flex shrink-0 self-start">{avatar}</span>
    }
    return (
        <Tooltip>
            <TooltipTrigger delay={200} render={<span className="flex shrink-0 self-start" />}>
                {avatar}
            </TooltipTrigger>
            <TooltipContent className="ph-no-capture">{logItem.actorHint}</TooltipContent>
        </Tooltip>
    )
}
