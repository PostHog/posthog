import { Link } from '@posthog/lemon-ui'

import { urls } from 'scenes/urls'

import type { ChatMessage } from '../../types'
import { aiKnowledgeHintClickProps, aiKnowledgeHintReason, aiKnowledgeHintText } from '../Chat/aiKnowledgeHint'

export function AiKnowledgeHint({ message }: { message: ChatMessage }): JSX.Element | null {
    const reason = aiKnowledgeHintReason(message)
    if (!reason) {
        return null
    }
    return (
        <p className="mt-2 mb-0 text-xs text-muted-alt">
            {aiKnowledgeHintText[reason]}{' '}
            <Link
                to={urls.businessKnowledge()}
                target="_blank"
                data-attr="support-ai-knowledge-hint"
                {...aiKnowledgeHintClickProps(reason)}
            >
                Add this topic to Business knowledge
            </Link>{' '}
            to improve future answers.
        </p>
    )
}
