import { Button, Text } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import type { ChatMessage } from '../../types'
import { aiKnowledgeHintClickProps, aiKnowledgeHintReason, aiKnowledgeHintText } from '../Chat/aiKnowledgeHint'

export function QuillAiKnowledgeHint({ message }: { message: ChatMessage }): JSX.Element | null {
    const reason = aiKnowledgeHintReason(message)
    if (!reason) {
        return null
    }
    return (
        <Text size="xs" variant="muted" render={<p className="m-0 pt-1" />}>
            {aiKnowledgeHintText[reason]}{' '}
            <Button
                variant="link-muted"
                size="inline"
                nativeButton={false}
                render={
                    <LinkPrimitive
                        to={urls.businessKnowledge()}
                        target="_blank"
                        {...aiKnowledgeHintClickProps(reason)}
                    />
                }
                data-attr="support-ai-knowledge-hint"
                className="inline whitespace-normal"
            >
                Add this topic to Business knowledge
            </Button>{' '}
            to improve future answers.
        </Text>
    )
}
