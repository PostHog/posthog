import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import posthog from 'posthog-js'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'

import { initKeaTests } from '~/test/init'

import { ColumnSelectionPicker, ColumnSelectionTarget } from './ColumnSelectionModal'

const COLUMNS = [{ name: 'id' }, { name: 'uuid' }, { name: 'email' }]

const SENSITIVE_COLUMNS: ColumnSelectionTarget['available_columns'] = [
    { name: 'email', data_type: 'text', sensitivity: 'email' },
    { name: 'last_login_ip', data_type: 'text', sensitivity: 'ip_address' },
    { name: 'phone', data_type: 'text', sensitivity: 'phone' },
    { name: 'first_name', data_type: 'text', sensitivity: 'name' },
    { name: 'billing_address', data_type: 'text', sensitivity: 'address' },
    { name: 'plan', data_type: 'text', sensitivity: null },
]

const rowFor = (name: string): HTMLElement =>
    screen.getByText(name, { selector: 'code' }).closest('.justify-between') as HTMLElement

const renderPicker = (schema: Partial<ColumnSelectionTarget>, onMaskedChange = jest.fn()): jest.Mock => {
    render(
        <ColumnSelectionPicker
            hideActions
            enableMasking
            schema={{ id: 'users', available_columns: COLUMNS, ...schema }}
            onMaskedChange={onMaskedChange}
        />
    )
    return onMaskedChange
}

describe('ColumnSelectionPicker', () => {
    beforeEach(() => {
        initKeaTests()
        const flag = FEATURE_FLAGS.WAREHOUSE_COLUMN_SENSITIVITY
        featureFlagLogic.mount()
        featureFlagLogic.actions.setFeatureFlags([flag], { [flag]: true })
    })

    afterEach(() => {
        cleanup()
    })

    test.each([
        ['the stored key', { primary_key_columns: ['email'], detected_primary_keys: ['uuid'] }, 'email'],
        ['the detected key when none is stored', { detected_primary_keys: ['uuid'] }, 'uuid'],
        ['the id column when no key is known', {}, 'id'],
    ])('only %s cannot be masked', (_name, keys, key) => {
        renderPicker(keys)

        for (const { name } of COLUMNS) {
            const mask = within(rowFor(name)).getByText('Mask').closest('button')
            expect(mask).toHaveAttribute('aria-disabled', String(name === key))
        }
    })

    test.each([
        ['a masked column that became the key', ['uuid'], 'uuid'],
        ['a masked column that left the source', ['gone'], 'gone'],
    ])('%s can still be unmasked', (_name, masked, column) => {
        const onMaskedChange = renderPicker({ detected_primary_keys: ['uuid'], masked_columns: masked })

        fireEvent.click(within(rowFor(column)).getByText('Masked'))

        expect(onMaskedChange).toHaveBeenLastCalledWith([])
    })

    test.each([
        ['on', true, ['Phone', 'Name', 'Address']],
        ['off', false, []],
    ])('with the flag %s, only maskable flagged columns get a chip', (_name, enabled, chips) => {
        const flag = FEATURE_FLAGS.WAREHOUSE_COLUMN_SENSITIVITY
        featureFlagLogic.actions.setFeatureFlags([flag], { [flag]: enabled })
        renderPicker({
            primary_key_columns: ['email'],
            incremental_field: 'last_login_ip',
            available_columns: SENSITIVE_COLUMNS,
        })

        for (const label of ['Email', 'IP address', 'Phone', 'Name', 'Address']) {
            expect(screen.queryByText(label) !== null).toBe(chips.includes(label))
        }
        expect(screen.queryByText('Mask suggested columns') !== null).toBe(enabled)
    })

    test('reports the suggestion count from the saved masks', () => {
        const capture = jest.spyOn(posthog, 'capture')
        renderPicker({
            primary_key_columns: ['email'],
            incremental_field: 'last_login_ip',
            masked_columns: ['phone'],
            available_columns: SENSITIVE_COLUMNS,
        })

        const suggested = capture.mock.calls.filter(([event]) => event === 'warehouse column sensitivity suggested')
        expect(suggested).toEqual([['warehouse column sensitivity suggested', { suggested_count: 2 }]])
    })

    test.each<[string, Partial<ColumnSelectionTarget>, string[]]>([
        ['a stored key', { primary_key_columns: ['email'] }, ['phone', 'first_name', 'billing_address']],
        ['a detected key', { detected_primary_keys: ['email'] }, ['phone', 'first_name', 'billing_address']],
        [
            'a deselected column',
            {
                primary_key_columns: ['email'],
                enabled_columns: ['email', 'last_login_ip', 'phone', 'first_name', 'plan'],
            },
            ['phone', 'first_name'],
        ],
    ])(
        'masking suggested columns skips %s, the incremental field and already masked columns',
        (_name, overrides, expected) => {
            const onMaskedChange = renderPicker({
                id: 'customers',
                enabled_columns: null,
                masked_columns: ['phone'],
                incremental_field: 'last_login_ip',
                available_columns: SENSITIVE_COLUMNS,
                ...overrides,
            })

            fireEvent.click(screen.getByText('Mask suggested columns'))

            expect(onMaskedChange).toHaveBeenLastCalledWith(expected)
            expect(screen.queryByText('Mask suggested columns')).not.toBeInTheDocument()
        }
    )

    test('locks Revenue analytics protected columns from deselection, masking, and sensitivity suggestions', () => {
        let latestSelected: string[] | null = null
        render(
            <ColumnSelectionPicker
                hideActions
                enableMasking
                schema={{
                    id: 'stripe-charge',
                    primary_key_columns: ['id'],
                    available_columns: [
                        { name: 'id', data_type: 'text', sensitivity: null },
                        { name: 'amount_captured', data_type: 'bigint', sensitivity: null },
                        { name: 'receipt_email', data_type: 'text', sensitivity: 'email' },
                    ],
                    revenue_analytics_protected_columns: ['id', 'amount_captured'],
                }}
                onChange={(selected) => {
                    latestSelected = selected
                }}
            />
        )

        const protectedRow = rowFor('amount_captured')
        expect(within(protectedRow).getByText('Revenue analytics')).toBeInTheDocument()
        expect(within(protectedRow).getByRole('checkbox')).toBeDisabled()
        expect(within(protectedRow).getByText('Mask').closest('button')).toHaveAttribute('aria-disabled', 'true')

        fireEvent.click(within(rowFor('receipt_email')).getByRole('checkbox'))
        expect(latestSelected).toEqual(['id', 'amount_captured'])
    })

    test('displays storage names as labels while submitting exact source identifiers', () => {
        let latestSelected: string[] | null = null
        render(
            <ColumnSelectionPicker
                hideActions
                schema={{
                    id: 'contacts',
                    primary_key_columns: ['id'],
                    available_columns: [
                        { name: 'id', data_type: 'string', sensitivity: null },
                        { name: 'Email', hogql_name: 'email', data_type: 'string', sensitivity: 'email' },
                        { name: 'email', hogql_name: '_email', data_type: 'string', sensitivity: 'email' },
                    ],
                }}
                onChange={(selected) => {
                    latestSelected = selected
                }}
            />
        )

        expect(within(rowFor('Email')).getByText('(email)')).toBeInTheDocument()
        expect(within(rowFor('email')).getByText('(_email)')).toBeInTheDocument()

        // Deselecting source `email` (stored as `_email`) submits exact source identifier `Email`, not `email`.
        fireEvent.click(within(rowFor('email')).getByRole('checkbox'))
        expect(latestSelected).toEqual(['id', 'Email'])
    })

    test('disables saving when all columns are unchecked on a keyless schema', () => {
        const onSave = jest.fn()
        render(
            <ColumnSelectionPicker
                schema={{
                    id: 'keyless',
                    available_columns: [{ name: 'email', data_type: 'string', sensitivity: 'email' }],
                }}
                onSave={onSave}
            />
        )

        expect(screen.getByText('Save').closest('button')).not.toHaveAttribute('aria-disabled', 'true')

        fireEvent.click(within(rowFor('email')).getByRole('checkbox'))
        expect(screen.getByText('Save').closest('button')).toHaveAttribute('aria-disabled', 'true')
    })

    test('locks connector-declared required columns even without saved primary keys', () => {
        let latestSelected: string[] | null = null
        render(
            <ColumnSelectionPicker
                hideActions
                enableMasking
                schema={{
                    id: 'paddle-credit-balances',
                    primary_key_columns: null,
                    available_columns: [
                        { name: 'customer_id', data_type: 'string', sensitivity: null },
                        { name: 'currency_code', data_type: 'string', sensitivity: null },
                        { name: 'balance', data_type: 'string', sensitivity: null },
                    ],
                    required_columns: ['customer_id', 'currency_code'],
                }}
                onChange={(selected) => {
                    latestSelected = selected
                }}
            />
        )

        const customerIdRow = rowFor('customer_id')
        expect(within(customerIdRow).getByText('required')).toBeInTheDocument()
        expect(within(customerIdRow).getByRole('checkbox')).toBeDisabled()
        expect(within(customerIdRow).getByRole('checkbox')).toBeChecked()
        expect(within(customerIdRow).getByText('Mask').closest('button')).toHaveAttribute('aria-disabled', 'true')

        fireEvent.click(within(rowFor('balance')).getByRole('checkbox'))
        expect(latestSelected).toEqual(['customer_id', 'currency_code'])
    })
})
