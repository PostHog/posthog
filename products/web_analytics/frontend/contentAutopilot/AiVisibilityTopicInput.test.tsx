import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { expectLogic } from 'kea-test-utils'
import { useState } from 'react'

import { initKeaTests } from '~/test/init'

import { aeoPromptsTopics } from '../generated/api'
import { AiVisibilityTopicInput } from './AiVisibilityTopicInput'
import { aiVisibilityTopicsLogic } from './aiVisibilityTopicsLogic'
import { EXAMPLE_PROMPT_TOPICS } from './contentAutopilotStoryFixtures'

jest.mock('../generated/api', () => ({ aeoPromptsTopics: jest.fn() }))

describe('AiVisibilityTopicInput', () => {
    beforeEach(async () => {
        initKeaTests()
        jest.mocked(aeoPromptsTopics).mockResolvedValue(EXAMPLE_PROMPT_TOPICS)
        const logic = aiVisibilityTopicsLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
    })

    afterEach(() => {
        cleanup()
    })

    const openList = (): void => {
        const trigger = screen.getByLabelText('Show topics')
        fireEvent.pointerDown(trigger, { pointerType: 'mouse', button: 0 })
        fireEvent.mouseDown(trigger, { button: 0 })
        fireEvent.click(trigger)
    }

    it.each([
        ['an existing topic', 'Product analytics', ['Product analytics', 'Session replay']],
        ['an existing topic that is not first', 'Session replay', ['Session replay', 'Product analytics']],
        ['text that names no topic yet', 'Session', ['Session replay', 'Create "Session"']],
    ])('lists the right topics when the field holds %s', async (_case, value, listed) => {
        render(
            <AiVisibilityTopicInput
                id="topic"
                value={value}
                onChange={() => {}}
                maxLength={100}
                dataAttr="topic-input"
            />
        )

        openList()

        const options = await screen.findAllByRole('option')
        // An existing topic's name sits beside its prompt count, so read the name's own element.
        const names = options.map((option) => option.querySelector('.justify-between > span')?.textContent)
        expect(names.map((name, index) => name ?? options[index].textContent)).toEqual(listed)
    })

    it('keeps a typed topic that is not first in the list when Enter is pressed', async () => {
        const onChange = jest.fn()
        const Field = (): JSX.Element => {
            const [value, setValue] = useState('')
            return (
                <AiVisibilityTopicInput
                    id="topic"
                    value={value}
                    onChange={(next) => {
                        onChange(next)
                        setValue(next)
                    }}
                    maxLength={100}
                    dataAttr="topic-input"
                />
            )
        }
        render(<Field />)

        await userEvent.type(screen.getByRole('combobox'), 'Session replay{Enter}')

        expect(onChange).toHaveBeenLastCalledWith('Session replay')
    })
})
