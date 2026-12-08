import '@testing-library/jest-dom'

import { cleanup, render, screen } from '@testing-library/react'

import { initKeaTests } from '~/test/init'

import { MessageTemplateCard } from './MessageTemplateCard'
import type { MessageTemplate } from './types'

const TEMPLATE = {
    id: 'tmpl-1',
    name: 'Order receipt',
    description: '',
    tags: [],
    content: { email: { html: '<p>Your code is 123456</p>' } },
} as unknown as MessageTemplate

describe('MessageTemplateCard', () => {
    beforeEach(() => {
        initKeaTests()
    })

    afterEach(() => {
        cleanup()
    })

    it('keeps the email preview out of session replays', () => {
        render(<MessageTemplateCard template={TEMPLATE} index={0} onClick={() => {}} />)

        // A template's content can hold codes or links meant for one recipient.
        expect(screen.getByTitle('Message template preview')).toHaveClass('ph-no-capture')
    })
})
