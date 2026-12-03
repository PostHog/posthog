import { LemonCollapse } from '@posthog/lemon-ui'

import { RecentLlmChatsList } from '../RecentLlmChatsList/RecentLlmChatsList'
import { RECENT_LLM_CHATS_DAYS } from '../RecentLlmChatsList/recentLlmChatsLogic'

export function RecentLlmChatsPanel({ personId }: { personId: string }): JSX.Element {
    return (
        <LemonCollapse
            className="bg-surface-primary"
            panels={[
                {
                    key: 'llm-chats',
                    header: (
                        <>
                            Recent LLM chats
                            <span className="text-muted-alt font-normal ml-1">{`(${RECENT_LLM_CHATS_DAYS} days)`}</span>
                        </>
                    ),
                    dataAttr: 'ticket-sidebar-llm-chats',
                    // A closed panel unmounts its body, so the chats load only when someone opens the panel.
                    content: <RecentLlmChatsList personId={personId} />,
                },
            ]}
        />
    )
}
