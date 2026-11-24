import '@testing-library/jest-dom'

import { cleanup, fireEvent, render } from '@testing-library/react'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import {
    TEST_MODEL_LISTING,
    TEST_MODEL_LISTING_ROUTE,
    loadTestModelCatalogue,
} from 'products/posthog_ai/frontend/logics/modelCatalogueFixture'
import type { SignalScoutConfigApi } from 'products/signals/frontend/generated/api.schemas'

import { ScoutConfigForm } from './ScoutConfigControls'

const config: SignalScoutConfigApi = {
    id: 'config-1',
    skill_name: 'signals-scout-general',
    description: 'General scout',
    scout_origin: 'canonical',
    scout_role: 'specialist',
    run_billing: 'billed',
    owners: [],
    enabled: true,
    status: 'active',
    pause_reason: null,
    managed_by: 'team',
    deprecation: null,
    emit: true,
    run_interval_minutes: 1440,
    run_cron_schedule: '0 9 * * *',
    output_destinations: {},
    structured_output_schema: null,
    mcp_gateway_server_ids: [],
    write_scopes: [],
    report_actions: [],
    max_report_actions_per_day: 3,
    max_messages_per_day: null,
    combine_messages: null,
    message_cap: 5,
    message_cap_default: 5,
    message_cap_ceiling: 24,
    spend_limit_usd: null,
    spend_limit_window: null,
    spend_in_window_usd: null,
    spend_limit_reached: false,
    spend_limit_resumes_at: null,
    allowed_mcp_tools: null,
    tool_preset: null,
    last_run_at: null,
    consecutive_failure_count: 0,
    status_changed_at: null,
    status_changed_by: null,
    auto_pause_exempt: false,
    lifecycle_locked: false,
    network_access: 'trusted',
    model: null,
    custom_image_id: null,
    precheck_query: null,
    precheck_disabled: false,
    effective_precheck_query: null,
    precheck_query_source: 'off',
    last_precheck_at: null,
    last_precheck_outcome: null,
    last_precheck_row_count: null,
    tags: [],
    source_product: null,
    source_id: null,
    created_at: '2026-07-21T12:00:00Z',
    updated_at: '2026-07-21T12:00:00Z',
}

describe('ScoutConfigForm', () => {
    useMocks({
        get: {
            '/api/projects/:team_id/integrations/': () => [200, { results: [] }],
        },
    })

    beforeEach(() => {
        // featureFlagLogic persists to localStorage, which jsdom keeps across tests — without
        // clearing, a flag set in one test leaks into the next test's mount-time state.
        localStorage.clear()
        useMocks({ get: { [TEST_MODEL_LISTING_ROUTE]: TEST_MODEL_LISTING } })
        initKeaTests()
        loadTestModelCatalogue()
    })
    afterEach(cleanup)

    const emitSwitchLabel = 'General write signals to the inbox'

    it.each([
        ['live', true, false],
        ['dry run', false, true],
    ])('moves a %s scout to the other posture', (_posture, emit, expectedPatch) => {
        const onUpdate = jest.fn()
        const { getByLabelText } = render(<ScoutConfigForm config={{ ...config, emit }} onUpdate={onUpdate} />)

        const emitSwitch = getByLabelText(emitSwitchLabel)
        expect(emitSwitch).toHaveAttribute('aria-checked', String(emit))

        fireEvent.click(emitSwitch)

        expect(onUpdate).toHaveBeenCalledWith('config-1', { emit: expectedPatch })
    })

    // Settable while the scout is off: a dry-run posture has to be chosen before the enable sends
    // the first run out, and the lock decides who may resume a paused scout.
    it.each([
        ['dry-run', emitSwitchLabel],
        ['owner lock', 'General only the owner can pause or delete'],
        ['show in inbox', 'General show in inbox'],
    ])('leaves the %s switch editable while the scout is disabled', (_name, label) => {
        const onUpdate = jest.fn()
        const { getByLabelText } = render(
            <ScoutConfigForm config={{ ...config, enabled: false }} onUpdate={onUpdate} />
        )

        expect(getByLabelText(label)).not.toBeDisabled()
    })

    it('saves the daily run time on blur and never clears the schedule from an empty input', () => {
        const onUpdate = jest.fn()
        const { container, unmount } = render(<ScoutConfigForm config={config} onUpdate={onUpdate} />)
        const input = container.querySelector<HTMLInputElement>('input[type="time"]')

        expect(input).not.toBeNull()

        fireEvent.change(input!, { target: { value: '14:45' } })
        expect(onUpdate).not.toHaveBeenCalled()

        fireEvent.blur(input!)
        expect(onUpdate).toHaveBeenCalledWith('config-1', { run_cron_schedule: '45 14 * * *' })

        // A half-typed edit blurring empty must not silently revert the scout to its rolling
        // interval — switching schedule mode is the select's job.
        fireEvent.change(input!, { target: { value: '' } })
        fireEvent.blur(input!)
        expect(onUpdate).toHaveBeenCalledTimes(1)
        unmount()
    })

    it('saves a weekly run day and keeps the run time', () => {
        const onUpdate = jest.fn()
        const { getByLabelText, getByText, container, unmount } = render(
            <ScoutConfigForm config={{ ...config, run_cron_schedule: '30 8 * * 1' }} onUpdate={onUpdate} />
        )

        expect(container.querySelector<HTMLInputElement>('input[type="time"]')?.value).toBe('08:30')

        fireEvent.click(getByLabelText('General run day'))
        fireEvent.click(getByText('Thursday'))
        expect(onUpdate).toHaveBeenCalledWith('config-1', { run_cron_schedule: '30 8 * * 4' })
        unmount()
    })

    // A failed write rolls the config back, so the picker has to follow it. Holding the picked mode
    // would report a schedule the scout does not run on, and the obvious retry sends nothing.
    it('follows the config back when a schedule write does not stick', () => {
        const onUpdate = jest.fn()
        const rollingConfig = { ...config, run_cron_schedule: null }
        const { getByText, container, rerender, unmount } = render(
            <ScoutConfigForm config={rollingConfig} onUpdate={onUpdate} />
        )

        expect(container.querySelector('input[type="time"]')).toBeNull()

        fireEvent.click(getByText('Daily'))
        fireEvent.click(getByText('Daily at a set time'))
        expect(onUpdate).toHaveBeenCalledWith('config-1', { run_cron_schedule: '0 9 * * *' })

        rerender(<ScoutConfigForm config={{ ...rollingConfig, run_cron_schedule: '0 9 * * *' }} onUpdate={onUpdate} />)
        expect(container.querySelector('input[type="time"]')).not.toBeNull()

        rerender(<ScoutConfigForm config={rollingConfig} onUpdate={onUpdate} />)
        expect(container.querySelector('input[type="time"]')).toBeNull()
        unmount()
    })

    // Custom is the one mode no config can express while the field is still empty, so the picker
    // holds it locally instead of waiting for a write.
    it('opens an empty custom field without writing anything', () => {
        const onUpdate = jest.fn()
        const { getByText, getByLabelText, unmount } = render(
            <ScoutConfigForm config={{ ...config, run_cron_schedule: null }} onUpdate={onUpdate} />
        )

        fireEvent.click(getByText('Daily'))
        fireEvent.click(getByText('Custom cron'))
        expect(getByLabelText('General cron expression')).toBeTruthy()
        expect(onUpdate).not.toHaveBeenCalled()
        unmount()
    })

    it('edits a day-restricted cron in place and refuses one the scheduler would reject', () => {
        const onUpdate = jest.fn()
        const { getByLabelText, getByText, unmount } = render(
            <ScoutConfigForm config={{ ...config, run_cron_schedule: '0 9 1 2 *' }} onUpdate={onUpdate} />
        )
        const input = getByLabelText('General cron expression')

        fireEvent.change(input, { target: { value: '0,15 9 * * *' } })
        fireEvent.blur(input)
        expect(getByText('Runs must be at least 30 minutes apart.')).toBeTruthy()
        expect(onUpdate).not.toHaveBeenCalled()

        fireEvent.change(input, { target: { value: '0 9 * * 1-5' } })
        fireEvent.blur(input)
        expect(onUpdate).toHaveBeenCalledWith('config-1', { run_cron_schedule: '0 9 * * 1-5' })
        unmount()
    })

    // The fleet polls while the panel is open, so a schedule set from another tab or by a teammate
    // reaches the form under the open field. An untouched field must follow it, and leaving the
    // field without typing must not write the expression it opened with back over it.
    it('follows a cron set elsewhere until the field is typed in', () => {
        const onUpdate = jest.fn()
        const customConfig = { ...config, run_cron_schedule: '0 9 1 2 *' }
        const { getByLabelText, rerender, unmount } = render(
            <ScoutConfigForm config={customConfig} onUpdate={onUpdate} />
        )
        const input = getByLabelText('General cron expression')

        expect(input).toHaveValue('0 9 1 2 *')

        rerender(<ScoutConfigForm config={{ ...customConfig, run_cron_schedule: '0 9 * * 1-5' }} onUpdate={onUpdate} />)
        expect(input).toHaveValue('0 9 * * 1-5')

        fireEvent.focus(input)
        fireEvent.blur(input)
        expect(onUpdate).not.toHaveBeenCalled()
        unmount()
    })

    // Guards the pin's wire values: a model option must patch the raw model id (not its display
    // label), and Default must patch null (not '') — the backend treats null as "clear the pin".
    it.each([
        ['Claude Sonnet 5.5', 'claude-sonnet-5-5'],
        ['Claude Opus 5.5', 'claude-opus-5-5'],
        ['GPT-6 Luna', 'gpt-6-luna'],
        ['GPT-5.6 Luna', 'gpt-5.6-luna'],
        ['GPT-6.1 Sol', 'gpt-6.1-sol'],
        ['GPT-6 Sol', 'gpt-6-sol'],
        ['GPT-6 Astra', 'gpt-6-astra'],
    ])('pins %s from the dropdown and clears the pin via Default', (label, modelId) => {
        featureFlagLogic.mount()
        featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.SCOUTS_MODEL_CONFIG], {
            [FEATURE_FLAGS.SCOUTS_MODEL_CONFIG]: true,
        })
        const onUpdate = jest.fn()
        const modelSelectLabel = 'General model'
        const { getByLabelText, getByText, rerender, unmount } = render(
            <ScoutConfigForm config={config} onUpdate={onUpdate} />
        )

        fireEvent.click(getByLabelText(modelSelectLabel))
        fireEvent.click(getByText(label))
        expect(onUpdate).toHaveBeenCalledWith('config-1', { model: modelId })

        rerender(<ScoutConfigForm config={{ ...config, model: modelId }} onUpdate={onUpdate} />)
        fireEvent.click(getByLabelText(modelSelectLabel))
        fireEvent.click(getByText('Default'))
        expect(onUpdate).toHaveBeenLastCalledWith('config-1', { model: null })
        unmount()
    })

    it.each([
        [true, 1],
        [false, 0],
    ])('shows the Messages section only while the send message flag is on (%s)', (enabled, count) => {
        featureFlagLogic.mount()
        featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.SCOUT_SEND_MESSAGE], {
            [FEATURE_FLAGS.SCOUT_SEND_MESSAGE]: enabled,
        })

        const { queryAllByText } = render(<ScoutConfigForm config={config} onUpdate={jest.fn()} />)

        expect(queryAllByText('Messages')).toHaveLength(count)
    })

    // A half-typed amount must not save, and the API refuses a limit without its window.
    it.each([
        ['sets a limit with the default window', null, '7.5', { spend_limit_usd: 7.5, spend_limit_window: 'week' }],
        ['clears a limit with its window', 5, '', { spend_limit_usd: null, spend_limit_window: null }],
        ['never saves a zero limit', null, '0', null],
    ])('%s on blur', (_name, storedLimit, typed, expected) => {
        featureFlagLogic.mount()
        featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.SCOUTS_SPEND_LIMIT], {
            [FEATURE_FLAGS.SCOUTS_SPEND_LIMIT]: true,
        })
        const onUpdate = jest.fn()
        const stored = storedLimit === null ? {} : { spend_limit_usd: storedLimit, spend_limit_window: 'week' as const }
        const { getByLabelText, queryByText, unmount } = render(
            <ScoutConfigForm config={{ ...config, ...stored }} onUpdate={onUpdate} />
        )
        const input = getByLabelText('General spend limit amount')

        fireEvent.change(input, { target: { value: typed } })
        expect(onUpdate).not.toHaveBeenCalled()

        fireEvent.blur(input)
        expect(onUpdate.mock.calls).toEqual(expected ? [['config-1', expected]] : [])
        expect(!!queryByText('Enter an amount above $0, or leave it empty for no limit.')).toBe(expected === null)
        unmount()
    })

    it('saves a new window together with the stored amount', () => {
        featureFlagLogic.mount()
        featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.SCOUTS_SPEND_LIMIT], {
            [FEATURE_FLAGS.SCOUTS_SPEND_LIMIT]: true,
        })
        const onUpdate = jest.fn()
        const { getByLabelText, getByText, unmount } = render(
            <ScoutConfigForm
                config={{ ...config, spend_limit_usd: 5, spend_limit_window: 'week', spend_in_window_usd: 2 }}
                onUpdate={onUpdate}
            />
        )

        fireEvent.click(getByLabelText('General spend limit window'))
        fireEvent.click(getByText('per month'))

        expect(onUpdate).toHaveBeenCalledWith('config-1', { spend_limit_usd: 5, spend_limit_window: 'month' })
        unmount()
    })

    it('keeps showing a stored pin that the picker no longer offers', () => {
        featureFlagLogic.mount()
        featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.SCOUTS_MODEL_CONFIG], {
            [FEATURE_FLAGS.SCOUTS_MODEL_CONFIG]: true,
        })
        const { getByLabelText, unmount } = render(
            <ScoutConfigForm config={{ ...config, model: 'claude-opus-5' }} onUpdate={jest.fn()} />
        )

        const select = getByLabelText('General model')
        expect(select).toHaveTextContent('claude-opus-5')
        expect(select).not.toHaveTextContent('Default')
        unmount()
    })

    // An update replaces the stored destinations, so a toggle that sends only the inbox flag
    // would silently turn off Slack delivery and drop the webhook.
    it.each([
        ['hides', true, false],
        ['shows', false, true],
    ])('%s the scout in the inbox and keeps its Slack and webhook destinations', (_action, inbox, expected) => {
        const onUpdate = jest.fn()
        const outputDestinations = {
            slack: { integration_id: 7, channel: 'C123', thread_reports: false },
            webhook: { hog_function_id: 'hog-function-1' },
            inbox,
        }
        const { getByLabelText, unmount } = render(
            <ScoutConfigForm config={{ ...config, output_destinations: outputDestinations }} onUpdate={onUpdate} />
        )
        const inboxSwitch = getByLabelText(`General show in inbox`)
        expect(inboxSwitch).toHaveAttribute('aria-checked', String(inbox))

        fireEvent.click(inboxSwitch)

        expect(onUpdate).toHaveBeenCalledWith('config-1', {
            output_destinations: { ...outputDestinations, inbox: expected },
        })
        unmount()
    })

    it('adds normalized tags as a full replacement set', () => {
        const onUpdate = jest.fn()
        const { getByLabelText, unmount } = render(
            <ScoutConfigForm config={{ ...config, tags: ['on-call'] }} onUpdate={onUpdate} />
        )
        const input = getByLabelText(`General tags`)

        fireEvent.change(input, { target: { value: 'Revenue' } })
        fireEvent.keyDown(input, { key: 'Enter' })

        expect(onUpdate).toHaveBeenCalledWith('config-1', { tags: ['on-call', 'revenue'] })
        unmount()
    })

    // The scout page keeps the form mounted when the URL moves to another scout, so a draft left on
    // one scout would otherwise sit in the next scout's editor, ready to save there.
    it('drops an unsaved schema draft when the form moves to another scout', () => {
        const onUpdate = jest.fn()
        const draft = '{"type": "object", "properties": {"verdict": {"type": "string"}}}'
        const { getByText, getByLabelText, queryByDisplayValue, rerender, unmount } = render(
            <ScoutConfigForm config={config} onUpdate={onUpdate} />
        )
        fireEvent.click(getByText('Structured output'))
        fireEvent.change(getByLabelText(`General record schema`), { target: { value: draft } })

        rerender(
            <ScoutConfigForm
                config={{ ...config, id: 'config-2', skill_name: 'signals-scout-other' }}
                onUpdate={onUpdate}
            />
        )

        expect(queryByDisplayValue(draft)).toBeNull()
        unmount()
    })
})
