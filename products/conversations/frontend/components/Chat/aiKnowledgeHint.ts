import posthog from 'posthog-js'
import type { MouseEvent } from 'react'

import type { ChatMessage } from '../../types'

export type AiKnowledgeHintReason = 'no_sources' | 'low_confidence'

// Matches SUGGEST_THRESHOLD in backend/temporal/ai_reply/constants.py: below it a draft is not proposed as a reply.
const LOW_CONFIDENCE_BELOW = 0.5

export function aiKnowledgeHintReason(
    message: Pick<
        ChatMessage,
        'authorType' | 'isPrivate' | 'automatedUpdate' | 'persistAs' | 'citations' | 'confidence'
    >
): AiKnowledgeHintReason | null {
    // The customer's own ticket view renders public AI replies with the same component, so only a private note qualifies.
    if (message.authorType !== 'AI' || !message.isPrivate || message.automatedUpdate) {
        return null
    }
    // A clarifying question asks the customer for details, so it has no sources by design.
    if (message.persistAs === 'clarification') {
        return null
    }
    if (!(message.citations ?? []).some((item) => item.trim())) {
        return 'no_sources'
    }
    if (message.confidence != null && message.confidence < LOW_CONFIDENCE_BELOW) {
        return 'low_confidence'
    }
    return null
}

export const aiKnowledgeHintText: Record<AiKnowledgeHintReason, string> = {
    no_sources: 'Support AI found no sources for this ticket.',
    low_confidence: 'Support AI has low confidence in this answer.',
}

export interface AiKnowledgeHintClickProps {
    onClickCapture: () => void
    onAuxClick: (event: MouseEvent<HTMLElement>) => void
}

export function aiKnowledgeHintClickProps(reason: AiKnowledgeHintReason): AiKnowledgeHintClickProps {
    const report = (): void => {
        // pinned: analytics event name. Dashboards break when it is renamed.
        posthog.capture('support ai knowledge hint clicked', { reason })
    }
    return {
        onClickCapture: report,
        onAuxClick: (event) => {
            if (event.button === 1) {
                report()
            }
        },
    }
}
