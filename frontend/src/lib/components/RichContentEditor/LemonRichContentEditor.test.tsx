import { MOCK_SECOND_BASIC_USER, MOCK_SECOND_ORGANIZATION_MEMBER } from 'lib/api.mock'

import '@testing-library/jest-dom'

import { render, screen, waitFor } from '@testing-library/react'
import { Provider } from 'kea'
import { expectLogic } from 'kea-test-utils'

import { useMocks } from '~/mocks/jest'
import { membersLogic } from '~/models/membersLogic'
import { initKeaTests } from '~/test/init'

import { RichContentPreview } from './LemonRichContentEditor'
import { RichContentMention } from './RichContentMention'
import { RichContentNodeType } from './types'

describe('rich content mentions', () => {
    let memberRequests = 0

    beforeEach(() => {
        memberRequests = 0
        useMocks({
            get: {
                '/api/organizations/:organization_id/members/': () => {
                    memberRequests += 1
                    return [200, { results: [MOCK_SECOND_ORGANIZATION_MEMBER] }]
                },
            },
        })
        initKeaTests()
    })

    it('renders a preview as markdown, which is what turns a mention token into a chip', async () => {
        const { container } = render(
            <Provider>
                <RichContentPreview
                    content={{
                        type: 'doc',
                        content: [
                            {
                                type: 'paragraph',
                                content: [
                                    { type: 'text', text: 'Take a look ' },
                                    { type: RichContentNodeType.Mention, attrs: { id: MOCK_SECOND_BASIC_USER.id } },
                                ],
                            },
                        ],
                    }}
                />
            </Provider>
        )

        // Jest replaces react-markdown with a plain-text mock, so this checks the renderer, not the chip.
        await waitFor(() =>
            expect(container.querySelector('.LemonMarkdown')).toHaveTextContent(
                `Take a look @member:${MOCK_SECOND_BASIC_USER.id}`
            )
        )
    })

    it('shows the member name when nothing else has loaded the members', async () => {
        render(
            <Provider>
                <RichContentMention id={MOCK_SECOND_BASIC_USER.id} />
            </Provider>
        )

        expect(await screen.findByText(`@${MOCK_SECOND_BASIC_USER.first_name}`)).toBeInTheDocument()
    })

    it('asks for the members once when a mention cannot be resolved', async () => {
        const formerMemberId = MOCK_SECOND_BASIC_USER.id + 1
        const chip = (
            <Provider>
                <RichContentMention id={formerMemberId} />
            </Provider>
        )

        render(chip)
        await expectLogic(membersLogic).toDispatchActions(['loadAllMembersSuccess'])

        render(chip)
        await expectLogic(membersLogic).toFinishAllListeners()

        expect(memberRequests).toBe(1)
    })
})
