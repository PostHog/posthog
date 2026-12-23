import '@testing-library/jest-dom'

import { cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { Provider } from 'kea'
import fs from 'node:fs'
import path from 'node:path'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { buildTrendsQuery, renderInsightPage } from '~/test/insight-testing'

import { BreakdownTag } from './BreakdownTag'

jest.mock('lib/monaco/CodeEditorInline', () => ({
    CodeEditorInline: (): JSX.Element => <textarea aria-label="SQL expression" />,
}))

jest.mock('lib/components/AutoSizer', () => ({
    AutoSizer: ({ renderProp }: { renderProp: (size: { height: number; width: number }) => React.ReactNode }) =>
        renderProp({ height: 400, width: 400 }),
}))

const LONG_SQL_BREAKDOWN =
    "multiIf(toDayOfWeek(timestamp) = 1, '1 Monday', toDayOfWeek(timestamp) = 2, '2 Tuesday', toDayOfWeek(timestamp) = 3, '3 Wednesday', toDayOfWeek(timestamp) = 4, '4 Thursday')"

describe('BreakdownTag overflow & truncation', () => {
    beforeEach(() => {
        initKeaTests()
        useMocks({})
    })

    afterEach(cleanup)

    it('truncates long SQL breakdown labels and keeps the close button visible in EditableBreakdownTag', async () => {
        renderInsightPage({
            query: buildTrendsQuery({
                breakdownFilter: {
                    breakdowns: [{ property: LONG_SQL_BREAKDOWN, type: 'hogql' }],
                },
            }),
        })

        const tag = await waitFor(() => screen.getByTestId('breakdown-tag'))
        const closeButton = screen.getByTestId('breakdown-tag-close')
        expect(closeButton).toBeInTheDocument()

        // Wrapper inside the flex breakdown list must allow shrinking below min-content
        const wrapper = tag.parentElement
        expect(wrapper).toHaveClass('max-w-full', 'min-w-0')

        // Flex row containing tags must allow shrinking too
        const flexRow = wrapper?.parentElement
        expect(flexRow).toHaveClass('min-w-0')

        // SQL label must participate in flex shrinking and truncate with ellipsis
        const sqlLabel = tag.querySelector('span[title]')
        expect(sqlLabel).not.toBeNull()
        expect(sqlLabel).toHaveClass('min-w-0', 'truncate')

        await userEvent.click(closeButton)
        await waitFor(() => {
            expect(screen.queryByTestId('breakdown-tag')).not.toBeInTheDocument()
        })
    }, 30000)

    it('renders BreakdownTag with non-shrinking close button and truncating SQL label', () => {
        const onClose = jest.fn()
        render(
            <Provider>
                <BreakdownTag
                    breakdown={LONG_SQL_BREAKDOWN}
                    breakdownType="hogql"
                    onClose={onClose}
                    onClick={jest.fn()}
                />
            </Provider>
        )

        const tag = screen.getByTestId('breakdown-tag')
        const sqlLabel = tag.querySelector('span[title]')
        expect(sqlLabel).toHaveClass('min-w-0', 'truncate')
        expect(screen.getByTestId('breakdown-tag-close')).toBeInTheDocument()
    })

    it('keeps BreakdownTag CSS constrained so close button cannot be clipped', () => {
        const scss = fs.readFileSync(path.resolve(__dirname, './BreakdownTag.scss'), 'utf8')
        expect(scss).toMatch(
            /\.BreakdownTag\s*\{[\s\S]*?max-width:\s*100%;[\s\S]*?min-width:\s*0;[\s\S]*?overflow:\s*hidden;/
        )
        expect(scss).toMatch(/\.PropertyKeyInfo\s*\{[\s\S]*?min-width:\s*0;/)
        expect(scss).toMatch(/\.LemonButton\s*\{[\s\S]*?flex-shrink:\s*0;/)
    })
})
