import type { Meta, StoryFn } from '@storybook/react'

import type { AEOBrandSentimentSentenceApi } from '../generated/api.schemas'
import { type AnswerBrand, answerMentions } from './answerMentions'
import { ContentAutopilotAnswerText } from './ContentAutopilotAnswerText'

const meta: Meta<typeof ContentAutopilotAnswerText> = {
    title: 'Products/Web Analytics/Content autopilot/Answer text',
    component: ContentAutopilotAnswerText,
}

export default meta

const BRANDS: AnswerBrand[] = [
    { key: 'own', name: 'PostHog', domain: 'posthog.com', isOwn: true, terms: ['PostHog', 'posthog.com'] },
    { key: 'amplitude', name: 'Amplitude', domain: 'amplitude.com', isOwn: false, terms: ['Amplitude'] },
]

const POSITIVE = 'PostHog is a strong default for product teams that want analytics and session replay in one tool.'
const NEUTRAL = 'Amplitude focuses on behavioral analytics for growth teams.'
const NEGATIVE = 'Some teams find PostHog harder to set up than Amplitude.'
const TEXT = `Best overall: PostHog.\n\n${POSITIVE} ${NEUTRAL}\n\n${NEGATIVE}`

const sentence = (text: string, label: string): AEOBrandSentimentSentenceApi => {
    const start = TEXT.indexOf(text)
    return { start, end: start + text.length, label, score: 0.9 }
}

const MENTIONS = answerMentions(TEXT, BRANDS, [], false)
const SENTENCES = [sentence(POSITIVE, 'positive'), sentence(NEUTRAL, 'neutral'), sentence(NEGATIVE, 'negative')]

export const OwnBrandAndCompetitor: StoryFn<typeof ContentAutopilotAnswerText> = () => (
    <div className="w-160 p-4" data-quill>
        <ContentAutopilotAnswerText engine="claude-web-search" text={TEXT} mentions={MENTIONS} sentences={SENTENCES} />
    </div>
)
