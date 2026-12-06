import { useValues } from 'kea'

import { IconSparkles } from '@posthog/icons'
import { Avatar, AvatarFallback, AvatarGroup, Tooltip, TooltipContent, TooltipTrigger } from '@posthog/quill'

import { QuillPersonAvatar } from 'lib/components/QuillPersonAvatar/QuillPersonAvatar'

import { NotebookLogicProps, notebookLogic } from './notebookLogic'
import { MAX_NOTEBOOK_PRESENCE_BUBBLES, notebookPresenceTooltip } from './notebookPresence'

export function QuillNotebookPresence(props: NotebookLogicProps): JSX.Element | null {
    const { notebookPresenceParticipants: participants } = useValues(notebookLogic(props))

    if (!participants.length) {
        return null
    }

    const shownParticipants = participants.slice(0, MAX_NOTEBOOK_PRESENCE_BUBBLES)
    const overflowCount = participants.length - shownParticipants.length
    const tooltip = notebookPresenceTooltip(participants)

    return (
        <Tooltip>
            <TooltipTrigger render={<AvatarGroup stacked size="xs" aria-label={tooltip} className="shrink-0" />}>
                {shownParticipants.map((participant) =>
                    participant.isAI ? (
                        <Avatar key={`${participant.userId}-${participant.clientId}`}>
                            <AvatarFallback>
                                <IconSparkles />
                            </AvatarFallback>
                        </Avatar>
                    ) : (
                        <QuillPersonAvatar
                            key={`${participant.userId}-${participant.clientId}`}
                            name={participant.userName}
                            email={participant.profileUser?.email}
                            size="xs"
                        />
                    )
                )}
                {overflowCount > 0 ? (
                    <Avatar>
                        <AvatarFallback>+{overflowCount}</AvatarFallback>
                    </Avatar>
                ) : null}
            </TooltipTrigger>
            <TooltipContent side="bottom">{tooltip}</TooltipContent>
        </Tooltip>
    )
}
