import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen } from '@testing-library/react'

import { todayShellLogic } from '~/layout/today/todayShellLogic'
import { initKeaTests } from '~/test/init'

import { QuillReportFactActions } from './QuillReportFactActions'
import { ReportDetailAction } from './ReportDetailActions'
import { QuillReportClaim } from './useQuillReportClaim'

function makeClaim(overrides: Partial<QuillReportClaim> = {}): QuillReportClaim {
    return {
        ownerKind: 'none',
        ownerLabel: 'Unclaimed',
        holder: null,
        claimedAt: null,
        canClaim: true,
        canUnclaim: false,
        canTakeOver: false,
        saving: false,
        claim: jest.fn(),
        unclaim: jest.fn(),
        takeOver: jest.fn(),
        dialog: null,
        ...overrides,
    }
}

function makeAction(key: string, label: string, overrides: Partial<ReportDetailAction> = {}): ReportDetailAction {
    return {
        key,
        label,
        icon: <span data-testid={`icon-${key}`} />,
        onClick: jest.fn(),
        ...overrides,
    }
}

function setViewportWidth(width: number): void {
    Object.defineProperty(window, 'innerWidth', {
        writable: true,
        configurable: true,
        value: width,
    })
}

describe('QuillReportFactActions', () => {
    let shellLogic: ReturnType<typeof todayShellLogic.build>

    beforeEach(() => {
        setViewportWidth(1280)
        initKeaTests()
        shellLogic = todayShellLogic()
        shellLogic.mount()
    })

    afterEach(() => {
        cleanup()
        shellLogic.unmount()
    })

    it('renders Resolve rightmost with primary styling while keeping Dismiss inline on desktop', () => {
        let resolveClicks = 0
        const actions = [
            makeAction('takeover', 'Take over claim'),
            makeAction('resolve', 'Resolve', {
                onClick: () => {
                    resolveClicks += 1
                },
                tooltip: 'Mark this report as done',
            }),
            makeAction('dismiss', 'Dismiss'),
        ]

        const { container } = render(<QuillReportFactActions claim={makeClaim()} actions={actions} />)

        const buttons = Array.from(container.querySelectorAll('button'))
        expect(buttons.map((button) => button.getAttribute('data-attr'))).toEqual([
            'inbox-report-claim',
            'inbox-report-action-dismiss',
            'inbox-report-action-resolve',
        ])

        const resolveButton = buttons[2]
        expect(resolveButton).toHaveClass('quill-button--variant-primary', 'quill-button--size-sm')
        expect(resolveButton).toHaveTextContent('Resolve')
        expect(container.querySelector('[data-attr="inbox-report-more-actions"]')).toBeNull()

        fireEvent.click(resolveButton)
        expect(resolveClicks).toBe(1)
    })

    it.each([
        [
            'ready report with refund',
            [makeAction('resolve', 'Resolve'), makeAction('dismiss', 'Dismiss'), makeAction('refund', 'Refund')],
            ['inbox-report-action-dismiss', 'inbox-report-more-actions', 'inbox-report-action-resolve'],
            ['Refund'],
        ],
        [
            'monitoring report with reopen',
            [makeAction('reopen', 'Reopen'), makeAction('resolve', 'Resolve'), makeAction('dismiss', 'Dismiss')],
            ['inbox-report-action-reopen', 'inbox-report-more-actions', 'inbox-report-action-resolve'],
            ['Dismiss'],
        ],
        [
            'dismissed report without resolve',
            [makeAction('refund', 'Refund'), makeAction('restore', 'Restore')],
            ['inbox-report-action-refund', 'inbox-report-action-restore'],
            [],
        ],
    ])(
        'places overflow menu before Resolve and preserves inline limit for %s',
        (_caseName, actions, expectedInlineDataAttrs, expectedMenuLabels) => {
            const { container } = render(
                <QuillReportFactActions claim={makeClaim({ canClaim: false })} actions={actions} />
            )

            const buttons = Array.from(container.querySelectorAll('button'))
            expect(buttons.map((button) => button.getAttribute('data-attr'))).toEqual(expectedInlineDataAttrs)

            const moreTrigger = container.querySelector('[data-attr="inbox-report-more-actions"]')
            if (expectedMenuLabels.length === 0) {
                expect(moreTrigger).toBeNull()
                expect(container.querySelector('.quill-button--variant-primary')).toBeNull()
                return
            }

            expect(moreTrigger).not.toBeNull()
            fireEvent.click(moreTrigger!)
            for (const label of expectedMenuLabels) {
                expect(screen.getByText(label)).toBeInTheDocument()
            }
        }
    )

    it('preserves loading and disabledReason state on the primary Resolve button', () => {
        let resolveClicks = 0
        const onResolve = (): void => {
            resolveClicks += 1
        }
        const { container, rerender } = render(
            <QuillReportFactActions
                claim={makeClaim({ canClaim: false })}
                actions={[makeAction('resolve', 'Resolve', { loading: true, onClick: onResolve })]}
            />
        )

        const loadingButton = container.querySelector('[data-attr="inbox-report-action-resolve"]') as HTMLButtonElement
        expect(loadingButton).toHaveAttribute('data-loading')
        expect(loadingButton).toHaveAttribute('aria-disabled', 'true')

        rerender(
            <QuillReportFactActions
                claim={makeClaim({ canClaim: false })}
                actions={[
                    makeAction('resolve', 'Resolve', {
                        disabledReason: 'Updating report…',
                        tooltip: 'Mark this report as done',
                        onClick: onResolve,
                    }),
                ]}
            />
        )

        const disabledButton = container.querySelector('[data-attr="inbox-report-action-resolve"]') as HTMLButtonElement
        expect(disabledButton).toHaveAttribute('aria-disabled', 'true')
        fireEvent.click(disabledButton)
        expect(resolveClicks).toBe(0)
    })

    it('keeps Resolve and Claim inside the overflow menu on phone layout', () => {
        shellLogic.unmount()
        setViewportWidth(390)
        initKeaTests()
        shellLogic = todayShellLogic()
        shellLogic.mount()

        const actions = [makeAction('resolve', 'Resolve'), makeAction('dismiss', 'Dismiss')]
        const { container } = render(<QuillReportFactActions claim={makeClaim()} actions={actions} />)

        const inlineButtons = Array.from(container.querySelectorAll('button'))
        expect(inlineButtons.map((button) => button.getAttribute('data-attr'))).toEqual(['inbox-report-more-actions'])

        fireEvent.click(inlineButtons[0])
        expect(screen.getByText('Claim')).toBeInTheDocument()
        expect(screen.getByText('Resolve')).toBeInTheDocument()
        expect(screen.getByText('Dismiss')).toBeInTheDocument()
    })
})
