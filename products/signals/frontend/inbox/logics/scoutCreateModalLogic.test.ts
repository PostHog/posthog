import { MOCK_DEFAULT_TEAM, MOCK_DEFAULT_USER, MOCK_TEAM_ID } from 'lib/api.mock'

import { expectLogic } from 'kea-test-utils'

import { ApiError } from 'lib/api-error'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type {
    MCPServiceAccountApi,
    MCPServiceAccountServerApi,
} from 'products/mcp_store/frontend/generated/api.schemas'
import { signalsScoutConfigUpdate, signalsScoutCreate } from 'products/signals/frontend/generated/api'
import type { SignalScoutCreateResponseApi } from 'products/signals/frontend/generated/api.schemas'

import { SCOUT_DAILY_AT_SCHEDULE_MODE, SCOUT_WEEKLY_ON_SCHEDULE_MODE } from '../utils/scoutRunsWindow'
import { ScoutCreateModalLogicProps, scoutCreateModalLogic, scoutCreateModalLogicKey } from './scoutCreateModalLogic'

jest.mock('products/signals/frontend/generated/api', () => ({
    signalsScoutConfigUpdate: jest.fn(),
    signalsScoutCreate: jest.fn(),
}))

const mockSignalsScoutCreate = signalsScoutCreate as jest.MockedFunction<typeof signalsScoutCreate>
const mockSignalsScoutConfigUpdate = signalsScoutConfigUpdate as jest.MockedFunction<typeof signalsScoutConfigUpdate>

const CREATED_SCOUT: SignalScoutCreateResponseApi = {
    created: true,
    skill: {
        id: 'skill-1',
        name: 'signals-scout-checkout-failures',
        description: 'Investigates recurring checkout failures.',
        version: 1,
        allowed_tools: ['edit_report', 'emit_report'],
    },
    config: {
        id: 'config-1',
        skill_name: 'signals-scout-checkout-failures',
        description: 'Investigates recurring checkout failures.',
        scout_origin: 'custom',
        scout_role: 'specialist',
        run_billing: 'billed',
        owners: [],
        enabled: false,
        status: 'paused_by_user',
        pause_reason: null,
        managed_by: 'team',
        deprecation: null,
        emit: false,
        run_interval_minutes: 60,
        run_cron_schedule: null,
        output_destinations: {},
        structured_output_schema: null,
        mcp_gateway_server_ids: [],
        repositories: [],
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
        source_product: null,
        source_id: null,
        created_at: '2026-07-24T00:00:00Z',
        updated_at: '2026-07-24T00:00:00Z',
    },
}

function teamServer(id: string, name: string): MCPServiceAccountServerApi {
    return {
        id,
        shared_by: {
            id: MOCK_DEFAULT_USER.id,
            uuid: MOCK_DEFAULT_USER.uuid,
            email: MOCK_DEFAULT_USER.email,
            type: 'human',
            hedgehog_config: null,
        },
        scope: 'team',
        name,
        description: `${name} workspace`,
        url: `https://mcp.${name.toLowerCase()}.example.com/mcp`,
        icon_key: name.toLowerCase(),
        icon_domain: `${name.toLowerCase()}.com`,
        connection_state: 'ready',
        reachable: true,
    }
}

function scoutAccountResponse(servers: MCPServiceAccountServerApi[]): [number, Record<string, unknown>] {
    const account: MCPServiceAccountApi = {
        id: 'scout-id',
        name: 'scout',
        description: 'scout agent',
        handle: 'svc-scout',
        agent_key: 'scout',
        status: 'active',
        server_ids: servers.map(({ id }) => id),
        servers,
        last_active_at: null,
        created_at: '2026-07-22T00:00:00Z',
        updated_at: '2026-07-22T00:00:00Z',
    }
    return [200, { count: 1, next: null, previous: null, results: [account] }]
}

describe('scoutCreateModalLogic', () => {
    let logic: ReturnType<typeof scoutCreateModalLogic.build>
    let onClose: jest.MockedFunction<() => void>
    let onCreated: jest.MockedFunction<NonNullable<ScoutCreateModalLogicProps['onCreated']>>

    beforeEach(() => {
        // The draft is persisted to localStorage; clear it so one test's draft can't leak into another.
        localStorage.clear()
        initKeaTests()
        mockSignalsScoutCreate.mockReset()
        onClose = jest.fn()
        onCreated = jest.fn()
    })

    afterEach(() => {
        logic?.unmount()
    })

    it('merges trigger defaults and submits them to the atomic create endpoint', async () => {
        mockSignalsScoutCreate.mockResolvedValue(CREATED_SCOUT)
        logic = scoutCreateModalLogic({
            logicKey: 'prefilled-scout',
            initialValues: {
                name: 'signals-scout-checkout-failures',
                description: 'Investigates recurring checkout failures.',
                body: 'Inspect checkout failure signals and report meaningful regressions.',
                config: {
                    enabled: false,
                    emit: false,
                    run_interval_minutes: 60,
                    output_destinations: {
                        slack: {
                            integration_id: 42,
                            channel: 'C123|#ai-observability',
                        },
                    },
                    tags: ['on-call', 'revenue'],
                },
            },
            onClose,
            onCreated,
        })
        logic.mount()

        expect(logic.values.scoutCreateForm).toEqual({
            name: 'signals-scout-checkout-failures',
            display_name: 'Checkout failures',
            description: 'Investigates recurring checkout failures.',
            body: 'Inspect checkout failure signals and report meaningful regressions.',
            dailyTime: '09:00',
            weeklyDay: '1',
            config: {
                enabled: false,
                emit: false,
                run_interval_minutes: 60,
                run_cron_schedule: null,
                mcp_gateway_server_ids: [],
                repositories: [],
                write_scopes: ['notebook:write'],
                output_destinations: {
                    slack: {
                        integration_id: 42,
                        channel: 'C123|#ai-observability',
                    },
                },
                tags: ['on-call', 'revenue'],
            },
        })

        await expectLogic(logic, () => logic.actions.submitScoutCreateForm()).toFinishAllListeners()

        expect(mockSignalsScoutCreate).toHaveBeenCalledWith(String(MOCK_TEAM_ID), {
            name: 'signals-scout-checkout-failures',
            display_name: 'Checkout failures',
            description: 'Investigates recurring checkout failures.',
            body: 'Inspect checkout failure signals and report meaningful regressions.',
            config: {
                enabled: false,
                emit: false,
                run_interval_minutes: 60,
                run_cron_schedule: null,
                mcp_gateway_server_ids: [],
                repositories: [],
                write_scopes: ['notebook:write'],
                output_destinations: {
                    slack: {
                        integration_id: 42,
                        channel: 'C123|#ai-observability',
                    },
                },
                tags: ['on-call', 'revenue'],
            },
        })
        expect(onCreated).toHaveBeenCalledWith(CREATED_SCOUT)
        expect(onClose).toHaveBeenCalledTimes(1)
    })

    // Opened on a scout that already exists, the form must not create a skill: the same name with the
    // shown body would answer 200, but any edit would answer 409, and neither is what "Turn on" means.
    it('turns an existing scout on with the run settings instead of creating it', async () => {
        const onEnabled = jest.fn()
        mockSignalsScoutConfigUpdate.mockResolvedValue({ ...CREATED_SCOUT.config, enabled: true })
        logic = scoutCreateModalLogic({
            logicKey: 'existing-scout',
            initialValues: {
                name: 'signals-scout-web-vitals',
                description: 'Watches web vitals.',
                body: '# Web vitals',
                existingConfigId: 'config-1',
                config: { emit: false, run_interval_minutes: 720, run_cron_schedule: null },
            },
            onClose,
            onCreated,
            onEnabled,
        })
        logic.mount()

        await expectLogic(logic, () => logic.actions.submitScoutCreateForm()).toFinishAllListeners()

        expect(mockSignalsScoutCreate).not.toHaveBeenCalled()
        expect(mockSignalsScoutConfigUpdate).toHaveBeenCalledWith(String(MOCK_TEAM_ID), 'config-1', {
            enabled: true,
            emit: false,
            run_interval_minutes: 720,
            run_cron_schedule: null,
            mcp_gateway_server_ids: [],
            repositories: [],
            tags: [],
            write_scopes: ['notebook:write'],
        })
        expect(onEnabled).toHaveBeenCalledTimes(1)
        expect(onCreated).not.toHaveBeenCalled()
        expect(onClose).toHaveBeenCalledTimes(1)
    })

    it('selects every team MCP server by default, unless the opener passed its own selection', async () => {
        useMocks({
            get: {
                '/api/projects/:team_id/mcp_gateway/service_accounts/': () =>
                    scoutAccountResponse([teamServer('github-id', 'GitHub'), teamServer('linear-id', 'Linear')]),
            },
        })

        logic = scoutCreateModalLogic({ logicKey: 'default-servers', onClose })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.scoutCreateForm.config.mcp_gateway_server_ids).toEqual(['github-id', 'linear-id'])
        // The default selection must not mark the untouched form as changed, or the modal would block
        // the first overlay-close click and warn of unsaved input that does not exist.
        expect(logic.values.scoutCreateFormChanged).toBe(false)

        // A caller that chose specific servers keeps that choice.
        const prefilled = scoutCreateModalLogic({
            logicKey: 'prefilled-servers',
            initialValues: { config: { mcp_gateway_server_ids: ['linear-id'] } },
            onClose,
        })
        prefilled.mount()
        await expectLogic(prefilled).toFinishAllListeners()
        expect(prefilled.values.scoutCreateForm.config.mcp_gateway_server_ids).toEqual(['linear-id'])
        prefilled.unmount()
    })

    it('clears the servers-defaulted marker on create so the next open re-applies the default', async () => {
        useMocks({
            get: {
                '/api/projects/:team_id/mcp_gateway/service_accounts/': () =>
                    scoutAccountResponse([teamServer('github-id', 'GitHub'), teamServer('linear-id', 'Linear')]),
            },
        })
        mockSignalsScoutCreate.mockResolvedValue(CREATED_SCOUT)

        const logicKey = scoutCreateModalLogicKey(undefined)
        logic = scoutCreateModalLogic({ logicKey, onClose, onCreated })
        logic.mount()
        // The team's servers load, so the default is applied and the marker is set.
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.mcpServersDefaulted).toBe(true)
        expect(logic.values.scoutCreateForm.config.mcp_gateway_server_ids).toEqual(['github-id', 'linear-id'])

        logic.actions.setScoutCreateFormValue('display_name', 'Checkout failures')
        logic.actions.setScoutCreateFormValue('description', 'Investigates recurring checkout failures.')
        logic.actions.setScoutCreateFormValue(
            'body',
            'Inspect checkout failure signals and report meaningful regressions.'
        )
        await expectLogic(logic, () => logic.actions.submitScoutCreateForm()).toFinishAllListeners()
        // A successful create discards the draft, so the marker resets to its initial value.
        expect(logic.values.mcpServersDefaulted).toBe(false)
        logic.unmount()

        // The next blank open re-applies the all-servers default instead of opening with every server off.
        const reopened = scoutCreateModalLogic({ logicKey, onClose })
        reopened.mount()
        await expectLogic(reopened).toFinishAllListeners()
        expect(reopened.values.mcpServersDefaulted).toBe(true)
        expect(reopened.values.scoutCreateForm.config.mcp_gateway_server_ids).toEqual(['github-id', 'linear-id'])
        reopened.unmount()
    })

    it('submits a daily run time as a project-timezone cron schedule', async () => {
        mockSignalsScoutCreate.mockResolvedValue(CREATED_SCOUT)
        logic = scoutCreateModalLogic({
            logicKey: 'daily-scout',
            initialValues: {
                name: 'signals-scout-checkout-failures',
                description: 'Investigates recurring checkout failures.',
                body: 'Inspect checkout failure signals and report meaningful regressions.',
            },
            onClose,
            onCreated,
        })
        logic.mount()

        logic.actions.setScoutCreateScheduleMode(SCOUT_DAILY_AT_SCHEDULE_MODE)
        logic.actions.setScoutCreateDailyTime('14:45')

        await expectLogic(logic).toMatchValues({
            scoutCreateForm: expect.objectContaining({
                dailyTime: '14:45',
                config: {
                    enabled: true,
                    emit: true,
                    run_interval_minutes: 1440,
                    run_cron_schedule: '45 14 * * *',
                    tags: [],
                    mcp_gateway_server_ids: [],
                    repositories: [],
                    write_scopes: ['notebook:write'],
                },
            }),
        })
        await expectLogic(logic, () => logic.actions.submitScoutCreateForm()).toFinishAllListeners()

        expect(mockSignalsScoutCreate).toHaveBeenCalledWith(
            String(MOCK_TEAM_ID),
            expect.objectContaining({
                config: {
                    enabled: true,
                    emit: true,
                    run_interval_minutes: 1440,
                    run_cron_schedule: '45 14 * * *',
                    tags: [],
                    mcp_gateway_server_ids: [],
                    repositories: [],
                    write_scopes: ['notebook:write'],
                },
            })
        )
    })

    it('submits a weekly day and run time as a cron schedule', async () => {
        mockSignalsScoutCreate.mockResolvedValue(CREATED_SCOUT)
        logic = scoutCreateModalLogic({
            logicKey: 'weekly-scout',
            initialValues: {
                name: 'signals-scout-checkout-failures',
                description: 'Investigates recurring checkout failures.',
                body: 'Inspect checkout failure signals and report meaningful regressions.',
            },
            onClose,
            onCreated,
        })
        logic.mount()

        logic.actions.setScoutCreateScheduleMode(SCOUT_WEEKLY_ON_SCHEDULE_MODE)
        logic.actions.setScoutCreateWeeklyDay('4')
        logic.actions.setScoutCreateDailyTime('14:45')

        await expectLogic(logic).toMatchValues({
            scoutCreateForm: expect.objectContaining({
                weeklyDay: '4',
                dailyTime: '14:45',
                config: expect.objectContaining({ run_cron_schedule: '45 14 * * 4' }),
            }),
        })
        await expectLogic(logic, () => logic.actions.submitScoutCreateForm()).toFinishAllListeners()

        expect(mockSignalsScoutCreate).toHaveBeenCalledWith(
            String(MOCK_TEAM_ID),
            expect.objectContaining({
                config: expect.objectContaining({ run_cron_schedule: '45 14 * * 4' }),
            })
        )
    })

    it('does not submit a daily schedule without a run time', async () => {
        mockSignalsScoutCreate.mockResolvedValue(CREATED_SCOUT)
        logic = scoutCreateModalLogic({
            logicKey: 'daily-scout-without-time',
            initialValues: {
                name: 'signals-scout-checkout-failures',
                description: 'Investigates recurring checkout failures.',
                body: 'Inspect checkout failure signals and report meaningful regressions.',
            },
            onClose,
            onCreated,
        })
        logic.mount()

        logic.actions.setScoutCreateScheduleMode(SCOUT_DAILY_AT_SCHEDULE_MODE)
        logic.actions.setScoutCreateDailyTime('')

        await expectLogic(logic).toMatchValues({
            scoutCreateForm: expect.objectContaining({ dailyTime: '' }),
            scoutCreateFormValidationErrors: expect.objectContaining({ dailyTime: 'Run time is required' }),
        })
        await expectLogic(logic, () => logic.actions.submitScoutCreateForm()).toFinishAllListeners()

        expect(mockSignalsScoutCreate).not.toHaveBeenCalled()
        expect(onCreated).not.toHaveBeenCalled()
        expect(onClose).not.toHaveBeenCalled()
    })

    it('keeps the form open and surfaces a conflicting scout name', async () => {
        const initialValues = {
            name: 'signals-scout-checkout-failures',
            description: 'Investigates recurring checkout failures.',
            body: 'Inspect checkout failure signals and report meaningful regressions.',
        }
        mockSignalsScoutCreate.mockRejectedValue(
            new ApiError('Conflict', 409, undefined, {
                detail: 'A scout with this name already exists with different instructions.',
                attr: 'name',
            })
        )
        logic = scoutCreateModalLogic({
            logicKey: 'conflicting-scout',
            initialValues,
            onClose,
            onCreated,
        })
        logic.mount()

        await expectLogic(logic, () => logic.actions.submitScoutCreateForm()).toFinishAllListeners()

        expect(logic.values.scoutCreateFormManualErrors).toEqual({
            display_name: 'A scout with this name already exists with different instructions.',
        })
        expect(logic.values.scoutCreateForm).toMatchObject(initialValues)
        expect(onCreated).not.toHaveBeenCalled()
        expect(onClose).not.toHaveBeenCalled()
    })

    it.each([
        ['', 'Name is required'],
        ['   ', 'Name is required'],
        // Whatever the person writes is the name: spaces, capitals and acronyms all survive.
        ['Checkout failures', undefined],
        ['My APM scout', undefined],
        ['a'.repeat(201), 'Name must be 200 characters or fewer'],
    ])('validates the typed name %p', async (displayName, expectedError) => {
        logic = scoutCreateModalLogic({ logicKey: `display-name-${displayName}`, onClose, onCreated })
        logic.mount()

        logic.actions.setScoutCreateFormValue('display_name', displayName)

        await expectLogic(logic).toMatchValues({
            scoutCreateFormValidationErrors: expect.objectContaining({ display_name: expectedError }),
        })
    })

    it.each([
        // Only a prefill carries a skill name, so an invalid one is a broken deep link rather
        // than a typo, and a blank one is the ordinary create the server names for us.
        ['', undefined],
        ['checkout failures', 'Name cannot contain spaces. Use hyphens between words.'],
        ['Checkout', 'Lowercase letters, numbers, and hyphens only'],
        // The inbox routes these as sub-pages of /inbox/scouts/, so the backend refuses them too.
        ['scratchpad', "'scratchpad' is reserved by the inbox. Pick another name."],
        ['findings', "'findings' is reserved by the inbox. Pick another name."],
        ['runs', "'runs' is reserved by the inbox. Pick another name."],
        ['checkout-failures', undefined],
        ['signals-scout-checkout-failures', undefined],
    ])('validates a prefilled skill name %p', async (name, expectedError) => {
        logic = scoutCreateModalLogic({ logicKey: `name-${name}`, onClose, onCreated })
        logic.mount()

        logic.actions.setScoutCreateFormValue('name', name)

        await expectLogic(logic).toMatchValues({
            scoutCreateFormValidationErrors: expect.objectContaining({ name: expectedError }),
        })
    })

    it.each([
        // No prefilled skill name: the server derives the scout's identity from what was typed.
        ['', undefined],
        // A prefill proposed one, and it has to go back verbatim or the suggestion stays on offer.
        [' signals-scout-checkout-failures ', 'signals-scout-checkout-failures'],
    ])('submits the typed name with prefilled skill name %p', async (prefilledName, expectedName) => {
        mockSignalsScoutCreate.mockResolvedValue(CREATED_SCOUT)
        logic = scoutCreateModalLogic({
            logicKey: `typed-name-${prefilledName}`,
            initialValues: {
                name: prefilledName || undefined,
                description: 'Investigates recurring checkout failures.',
                body: 'Inspect checkout failure signals and report meaningful regressions.',
            },
            onClose,
            onCreated,
        })
        logic.mount()

        logic.actions.setScoutCreateFormValue('display_name', '  Checkout failures  ')
        await expectLogic(logic, () => logic.actions.submitScoutCreateForm()).toFinishAllListeners()

        expect(mockSignalsScoutCreate).toHaveBeenCalledWith(
            String(MOCK_TEAM_ID),
            expect.objectContaining({ display_name: 'Checkout failures', name: expectedName })
        )
    })

    it('restores a persisted draft when reopened under the same key', async () => {
        logic = scoutCreateModalLogic({ logicKey: scoutCreateModalLogicKey(undefined), onClose })
        logic.mount()
        logic.actions.setScoutCreateFormValue('body', 'Watch checkout latency and report spikes.')
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.scoutCreateFormChanged).toBe(true)
        logic.unmount()

        // A fresh instance under the same key is what a remount after navigating away looks like.
        const reopened = scoutCreateModalLogic({ logicKey: scoutCreateModalLogicKey(undefined), onClose })
        reopened.mount()
        expect(reopened.values.scoutCreateForm.body).toBe('Watch checkout latency and report spikes.')
        // The changed flag must restore with the draft, or the modal's unsaved-input guard would be
        // off and one backdrop click would silently discard the restored draft.
        expect(reopened.values.scoutCreateFormChanged).toBe(true)
        reopened.unmount()
    })

    it('picks a run day for a draft persisted before the weekly mode existed', async () => {
        const logicKey = scoutCreateModalLogicKey(undefined)
        const first = scoutCreateModalLogic({ logicKey, onClose })
        first.mount()
        first.actions.setScoutCreateFormValue('body', 'Watch checkout latency and report spikes.')
        await expectLogic(first).toFinishAllListeners()
        first.unmount()

        // kea-localstorage restores the stored object over the whole reducer default instead of
        // merging in fields added since, so a draft written before the weekly mode shipped comes
        // back with no run day at all. Strip the key to reproduce that draft.
        for (const key of Object.keys(localStorage)) {
            const stored = localStorage.getItem(key)
            if (stored?.includes('"weeklyDay"')) {
                const draft = JSON.parse(stored)
                delete draft.weeklyDay
                localStorage.setItem(key, JSON.stringify(draft))
            }
        }

        logic = scoutCreateModalLogic({ logicKey, onClose })
        logic.mount()
        logic.actions.setScoutCreateScheduleMode(SCOUT_WEEKLY_ON_SCHEDULE_MODE)

        await expectLogic(logic).toMatchValues({
            scoutCreateForm: expect.objectContaining({
                weeklyDay: '1',
                config: expect.objectContaining({ run_cron_schedule: '0 9 * * 1' }),
            }),
        })
    })

    it('does not restore a persisted draft after switching to another project', async () => {
        const logicKey = scoutCreateModalLogicKey(undefined)
        const first = scoutCreateModalLogic({ logicKey, onClose })
        first.mount()
        first.actions.setScoutCreateFormValue('body', 'Watch checkout latency and report spikes.')
        await expectLogic(first).toFinishAllListeners()
        first.unmount()

        // Switching project reloads the app under a different team. localStorage is not cleared here,
        // unlike in beforeEach, so the first project's draft is still stored. The draft is scoped to
        // the project it was written in, so it must not restore under another project.
        initKeaTests(true, { ...MOCK_DEFAULT_TEAM, id: MOCK_TEAM_ID + 1 })
        logic = scoutCreateModalLogic({ logicKey, onClose })
        logic.mount()
        expect(logic.values.scoutCreateForm.body).toBe('')
    })

    it.each([
        [undefined, 'new'],
        [{}, 'new'],
        [{ name: 'signals-scout-ai-observability-daily-digest' }, 'signals-scout-ai-observability-daily-digest'],
    ])('keys the draft per opening context: %p', (initialValues, expectedKey) => {
        expect(scoutCreateModalLogicKey(initialValues)).toBe(expectedKey)
    })

    it('keys a name-less template draft apart from the blank create form', () => {
        // A deep-link template can prefill a description and body but carry no valid name. Keying on
        // name alone would put it in the blank form's 'new' slot, so a restored draft from one context
        // would clobber the other. Each context must get its own key.
        const blankKey = scoutCreateModalLogicKey({})
        const templateKey = scoutCreateModalLogicKey({
            description: 'Investigates recurring checkout failures.',
            body: 'Inspect checkout failure signals and report meaningful regressions.',
        })
        const otherTemplateKey = scoutCreateModalLogicKey({
            description: 'Watches signup latency.',
            body: 'Report signup latency spikes.',
        })

        // A form opened on an existing scout keys on what it shows, so a draft persisted under one
        // reading of the skill cannot come back over a newer reading.
        const existing = {
            name: 'signals-scout-web-vitals',
            description: 'Watches web vitals.',
            body: '# Web vitals',
            existingConfigId: 'config-1',
            config: { run_interval_minutes: 1440, run_cron_schedule: null },
        }
        const existingKey = scoutCreateModalLogicKey(existing)
        expect(existingKey).not.toBe(scoutCreateModalLogicKey({ name: existing.name }))
        expect(existingKey).not.toBe(scoutCreateModalLogicKey({ ...existing, body: '# Web vitals, revised' }))
        expect(existingKey).toBe(scoutCreateModalLogicKey({ ...existing }))

        expect(templateKey).not.toBe(blankKey)
        expect(templateKey).not.toBe(otherTemplateKey)
        // The same payload keys the same slot, so a template keeps its own draft across a remount.
        expect(
            scoutCreateModalLogicKey({
                description: 'Investigates recurring checkout failures.',
                body: 'Inspect checkout failure signals and report meaningful regressions.',
            })
        ).toBe(templateKey)
    })
})
