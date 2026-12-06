import { cleanup, render } from '@testing-library/react'
import { useContext } from 'react'

import { SandboxSenderChoiceContext } from 'scenes/hog-functions/email-templater/SandboxSenderChoiceContext'
import type { EmailTemplateFrom } from 'scenes/hog-functions/email-templater/types'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { TemplateTestSenderChoiceProvider } from './TemplateTestSenderChoiceProvider'

function SelectTestSender(): null {
    useContext(SandboxSenderChoiceContext)?.onSelect()
    return null
}

describe('TemplateTestSenderChoiceProvider', () => {
    beforeEach(() => {
        useMocks({ get: { '/api/projects/:team_id/workflow_email_sandbox/status/': {} } })
        initKeaTests()
    })

    afterEach(cleanup)

    it.each<[string, EmailTemplateFrom, EmailTemplateFrom]>([
        [
            'keeps the address and name it moves with',
            { integrationId: 4, email: 'hello@example.org', name: 'Example' },
            { email: 'hello@example.org', name: 'Example' },
        ],
        ['drops a name that has no address', { integrationId: 4, name: 'Example' }, {}],
    ])('selecting the test sender %s', (_name, from, expected) => {
        const onChangeFrom = jest.fn()
        render(
            <TemplateTestSenderChoiceProvider onTestSender from={from} onChangeFrom={onChangeFrom}>
                <SelectTestSender />
            </TemplateTestSenderChoiceProvider>
        )

        expect(onChangeFrom).toHaveBeenCalled()
        const sent = JSON.parse(JSON.stringify(onChangeFrom.mock.calls[0][0]))
        expect(sent).toEqual(expected)
    })
})
