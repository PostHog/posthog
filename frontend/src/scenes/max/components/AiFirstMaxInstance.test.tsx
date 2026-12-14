import '@testing-library/jest-dom'

import { render } from '@testing-library/react'

import { ChatArea } from './AiFirstMaxInstance'

jest.mock('../Intro', () => ({ Intro: () => null }))
jest.mock('../Thread', () => ({ Thread: () => null }))
jest.mock('./SidebarQuestionInputWithSuggestions', () => ({ SidebarQuestionInputWithSuggestions: () => null }))
jest.mock('./ThreadAutoScroller', () => ({
    ThreadAutoScroller: ({ children }: { children: React.ReactNode }) => children,
}))

describe('ChatArea', () => {
    it('keeps the conversation scroll area focusable without adding a tab stop', () => {
        render(<ChatArea threadVisible conversationId={null} conversation={null} onStartNewConversation={jest.fn()} />)

        const scrollArea = document.querySelector('[data-attr="max-scrollable"]')
        expect(scrollArea).toHaveAttribute('tabindex', '-1')
    })
})
