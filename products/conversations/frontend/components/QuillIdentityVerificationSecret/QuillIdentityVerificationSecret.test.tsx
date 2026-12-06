import { act, fireEvent, render } from '@testing-library/react'

import { copyToClipboard } from 'lib/utils/copyToClipboard'

import { initKeaTests } from '~/test/init'

import { QuillIdentityVerificationSecret } from './QuillIdentityVerificationSecret'

jest.mock('lib/utils/copyToClipboard', () => ({
    copyToClipboard: jest.fn().mockResolvedValue(true),
}))

const SECRET = 'test_secret_0123456789wxyz'

describe('QuillIdentityVerificationSecret', () => {
    beforeEach(() => {
        initKeaTests()
    })

    it('keeps the secret out of the page until revealed, and copies it in full', async () => {
        const { container } = render(
            <QuillIdentityVerificationSecret
                secret={SECRET}
                previousSecretValidUntil={null}
                loading={false}
                showSkeleton={false}
                loadFailed={false}
                canManageSecret
                onRetry={jest.fn()}
                onRotate={jest.fn()}
                onExpirePrevious={jest.fn()}
            />
        )

        expect(container.innerHTML).not.toContain(SECRET)
        expect(container.textContent).toContain('••••••••wxyz')

        fireEvent.click(container.querySelector('[data-attr="copy-code-button"]')!)
        await act(async () => {})
        expect(copyToClipboard).toHaveBeenCalledWith(SECRET, 'Identity verification secret')
        expect(container.innerHTML).not.toContain(SECRET)

        fireEvent.click(container.querySelector('[data-attr="conversations-toggle-signing-secret-visibility"]')!)
        expect(container.textContent).toContain(SECRET)
    })
})
