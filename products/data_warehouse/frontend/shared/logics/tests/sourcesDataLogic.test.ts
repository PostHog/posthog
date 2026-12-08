import { expectLogic } from 'kea-test-utils'

import api, { ApiError, PaginatedResponse } from 'lib/api'
import { preflightLogic } from 'lib/logic/preflightLogic'

import { initKeaTests } from '~/test/init'
import { AccessControlLevel, DataWarehouseSyncInterval, ExternalDataJobStatus, ExternalDataSource } from '~/types'

import { sourcesDataLogic } from '../sourcesDataLogic'

// Stub the default `api` export but keep the real ApiError class so both the
// test fixtures and the loader reference the same constructor — the loader's
// `error instanceof ApiError` guard would otherwise never match an auto-mocked
// ApiError instance.
jest.mock('lib/api', () => {
    const actual = jest.requireActual('lib/api')
    return {
        __esModule: true,
        ...actual,
        default: {
            get: jest.fn(),
            externalDataSources: {
                list: jest.fn(),
                update: jest.fn(),
                updateRevenueAnalyticsConfig: jest.fn(),
            },
        },
    }
})

const emptyResponse: PaginatedResponse<ExternalDataSource> = {
    results: [],
    count: 0,
    next: null,
    previous: null,
} as PaginatedResponse<ExternalDataSource>

describe('sourcesDataLogic', () => {
    let logic: ReturnType<typeof sourcesDataLogic.build>

    beforeEach(() => {
        initKeaTests()
        logic = sourcesDataLogic()
    })

    afterEach(() => {
        logic.unmount()
    })

    it('finishes loading without calling the absent API on an instance that runs no sources', async () => {
        preflightLogic.mount()
        preflightLogic.actions.loadPreflightSuccess({ warehouse_sources_enabled: false } as any)

        logic.mount()
        logic.actions.loadSources()

        await expectLogic(logic).toFinishAllListeners().toMatchValues({
            dataWarehouseSources: emptyResponse,
            dataWarehouseSourcesLoading: false,
        })
        expect(api.externalDataSources.list).not.toHaveBeenCalled()
    })

    it('loads every page before publishing external data sources', async () => {
        const mockResponse: PaginatedResponse<ExternalDataSource> = {
            results: [
                {
                    id: 'test-1',
                    source_id: 'source-1',
                    connection_id: 'conn-1',
                    source_type: 'Postgres',
                    status: ExternalDataJobStatus.Running,
                    schemas: [],
                    prefix: 'test',
                    description: null,
                    created_via: 'web',
                    latest_error: null,
                    revenue_analytics_config: {
                        enabled: false,
                        include_invoiceless_charges: true,
                    },
                    sync_frequency: '24hour' as DataWarehouseSyncInterval,
                    job_inputs: {},
                    user_access_level: AccessControlLevel.Manager,
                },
            ],
            next: '/api/environments/997/external_data_sources/?offset=1',
            previous: null,
        }
        const secondSource = { ...mockResponse.results[0], id: 'test-2', source_type: 'BingAds' as const }
        jest.spyOn(api.externalDataSources, 'list').mockResolvedValue(mockResponse)
        jest.spyOn(api, 'get').mockResolvedValue({ results: [secondSource], next: null, previous: null })

        logic.mount()

        await expectLogic(logic, () => {
            logic.actions.loadSources()
        })
            .toDispatchActions(['loadSources', 'loadSourcesSuccess'])
            .toMatchValues({
                dataWarehouseSources: { ...mockResponse, results: [...mockResponse.results, secondSource], next: null },
                dataWarehouseSourcesLoading: false,
            })

        expect(api.externalDataSources.list).toHaveBeenCalledWith({ signal: expect.any(AbortSignal) })
        expect(api.get).toHaveBeenCalledWith(mockResponse.next, { signal: expect.any(AbortSignal) })
    })

    it.each([['403 access denied', new ApiError('forbidden', 403)]])(
        'returns an empty paginated result on %s without surfacing loader failure',
        async (_label, error) => {
            jest.spyOn(api.externalDataSources, 'list').mockResolvedValue({
                ...emptyResponse,
                next: '/api/environments/997/external_data_sources/?offset=1',
            })
            jest.spyOn(api, 'get').mockRejectedValue(error)

            logic.mount()

            await expectLogic(logic, () => {
                logic.actions.loadSources()
            })
                .toDispatchActions(['loadSources', 'loadSourcesSuccess'])
                .toNotHaveDispatchedActions(['loadSourcesFailure'])
                .toMatchValues({
                    dataWarehouseSources: emptyResponse,
                    dataWarehouseSourcesLoading: false,
                })
        }
    )
    it.each([
        ['server error', new ApiError('unavailable', 503)],
        ['network error', new ApiError('offline', undefined)],
    ])('keeps existing sources and recovers after a %s', async (_label, error) => {
        const response = {
            ...emptyResponse,
            results: [{ id: 'existing', source_type: 'GoogleSearchConsole' } as ExternalDataSource],
        }
        jest.spyOn(api.externalDataSources, 'list')
            .mockResolvedValueOnce(response)
            .mockRejectedValueOnce(error)
            .mockResolvedValueOnce(response)
        logic.mount()
        await expectLogic(logic, () => logic.actions.loadSources()).toDispatchActions(['loadSourcesSuccess'])
        await expectLogic(logic, () => logic.actions.loadSources())
            .toDispatchActions(['loadSourcesFailure'])
            .toMatchValues({
                dataWarehouseSources: response,
                dataWarehouseSourcesLoading: false,
                sourcesLoadError: true,
            })
        await expectLogic(logic, () => logic.actions.loadSources())
            .toDispatchActions(['loadSourcesSuccess'])
            .toMatchValues({
                dataWarehouseSources: response,
                dataWarehouseSourcesLoading: false,
                sourcesLoadError: false,
            })
    })
})
