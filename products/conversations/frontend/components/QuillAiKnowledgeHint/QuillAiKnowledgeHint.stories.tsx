import type { Meta, StoryObj } from '@storybook/react'

import type { ChatMessage } from '../../types'
import { QuillAiKnowledgeHint } from './QuillAiKnowledgeHint'

const note: ChatMessage = {
    id: 'ai-note',
    content: 'Investigation notes',
    authorType: 'AI',
    authorName: 'PostHog Assistant',
    createdAt: '2026-01-01T00:00:00Z',
    isPrivate: true,
    persistAs: 'findings',
}

const meta: Meta<typeof QuillAiKnowledgeHint> = {
    title: 'Scenes-App/Support/QuillAiKnowledgeHint',
    component: QuillAiKnowledgeHint,
    parameters: { layout: 'padded', viewMode: 'story', testOptions: { snapshotBrowsers: [] } },
}
export default meta

type Story = StoryObj<typeof QuillAiKnowledgeHint>

export const NoSources: Story = { args: { message: note } }

export const LowConfidence: Story = {
    args: {
        message: { ...note, persistAs: 'reply', confidence: 0.42, citations: ['https://example.com/docs/refunds'] },
    },
}
