import { cleanup, render } from '@testing-library/react'

import { Link } from '@posthog/lemon-ui'

import { initKeaTests } from '~/test/init'

import { SetupState, type SetupStateProps } from './SetupState'

const PRIMARY: SetupStateProps['primaryAction'] = { label: 'Set up clusters', to: '/setup', 'data-attr': 'primary' }
const SECONDARY: SetupStateProps['secondaryAction'] = {
    label: 'Learn more',
    to: 'https://posthog.com/docs',
    targetBlank: true,
    'data-attr': 'docs',
}

function renderSetupState(props: Partial<SetupStateProps> = {}): ReturnType<typeof render> {
    return render(
        <SetupState
            title="See what people ask your AI about"
            description="Clusters group your traces by topic."
            primaryAction={PRIMARY}
            secondaryAction={SECONDARY}
            example={
                <Link to="/x" data-attr="example-link">
                    Example row
                </Link>
            }
            {...props}
        />
    )
}

describe('SetupState', () => {
    beforeEach(() => {
        initKeaTests()
    })

    afterEach(cleanup)

    it('keeps the example out of reach of the keyboard and assistive tech', () => {
        const { container, getByText } = renderSetupState()

        const hidden = container.querySelector('[data-attr="example-link"]')?.closest('[aria-hidden="true"]')
        expect(hidden).not.toBeNull()
        expect(hidden?.hasAttribute('inert')).toBe(true)
        expect(container.querySelector('[data-attr="primary"]')?.getAttribute('href')).toMatch(/\/setup$/)
        expect(container.querySelector('[data-attr="docs"]')?.getAttribute('target')).toBe('_blank')
        expect(getByText('Example data').closest('[aria-hidden="true"]')).toBeNull()
    })

    it('renders only the actions it is given', () => {
        const { container } = renderSetupState({ primaryAction: undefined })

        expect(container.querySelector('[data-attr="primary"]')).toBeNull()
        expect(container.querySelector('[data-attr="docs"]')).not.toBeNull()
    })
})
