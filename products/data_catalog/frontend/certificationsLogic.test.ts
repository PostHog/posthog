import { databaseTableListLogic } from 'scenes/data-management/database/databaseTableListLogic'

import { initKeaTests } from '~/test/init'
import { expectLogic } from '~/test/keaTestUtils'

import { certificationsLogic } from './certificationsLogic'
import {
    dataCatalogCertificationsDeprecateCreate,
    dataCatalogCertificationsDestroy,
    dataCatalogCertificationsList,
} from './generated/api'
import type { DataCatalogCertificationApi } from './generated/api.schemas'

jest.mock('lib/api', () => {
    class ApiError extends Error {
        status?: number
        detail: string | null
        constructor(message?: string, status?: number, _headers?: unknown, data?: { detail?: string }) {
            super(message)
            this.status = status
            this.detail = data?.detail ?? null
        }
    }
    return {
        __esModule: true,
        default: {},
        ApiConfig: { getCurrentTeamId: jest.fn(() => 1) },
        ApiError,
    }
})

jest.mock('lib/lemon-ui/LemonToast/LemonToast', () => ({
    lemonToast: { success: jest.fn(), error: jest.fn(), info: jest.fn(), warning: jest.fn() },
}))

jest.mock('scenes/data-management/database/databaseTableListLogic', () => ({
    databaseTableListLogic: {
        refreshDatabaseSchema: jest.fn(() => ({ type: 'refresh database schema (mock)' })),
    },
}))

jest.mock('./generated/api', () => ({
    dataCatalogCertificationsList: jest.fn(),
    dataCatalogCertificationsDeprecateCreate: jest.fn(),
    dataCatalogCertificationsDestroy: jest.fn(),
}))

const mockRefreshDatabaseSchema = (databaseTableListLogic as unknown as { refreshDatabaseSchema: jest.Mock })
    .refreshDatabaseSchema

function buildCertification(overrides: Partial<DataCatalogCertificationApi>): DataCatalogCertificationApi {
    return {
        id: 'cert-1',
        target_name: 'stripe_charges',
        target_type: 'table',
        status: 'proposed',
        notes: '',
        ...overrides,
    } as DataCatalogCertificationApi
}

describe('certificationsLogic', () => {
    let logic: ReturnType<typeof certificationsLogic.build>

    beforeEach(async () => {
        jest.clearAllMocks()
        ;(dataCatalogCertificationsList as jest.Mock).mockResolvedValue({
            results: [
                buildCertification({ id: 'cert-1', status: 'proposed' }),
                buildCertification({ id: 'cert-2', status: 'certified' }),
            ],
        })
        initKeaTests()
        logic = certificationsLogic()
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadCertificationsSuccess'])
    })

    it('counts only proposed certifications as pending', () => {
        expect(logic.values.proposedCount).toEqual(1)
    })

    it('flags a failed load until a reload succeeds', async () => {
        ;(dataCatalogCertificationsList as jest.Mock).mockRejectedValueOnce(new Error('Server error'))
        logic.actions.loadCertifications()
        await expectLogic(logic).toDispatchActions(['loadCertificationsFailure'])
        expect(logic.values.certificationsLoadFailed).toBe(true)

        logic.actions.loadCertifications()
        await expectLogic(logic).toDispatchActions(['loadCertificationsSuccess'])
        expect(logic.values.certificationsLoadFailed).toBe(false)
    })

    it('replaces the row status from the response when deprecating', async () => {
        ;(dataCatalogCertificationsDeprecateCreate as jest.Mock).mockResolvedValue(
            buildCertification({ id: 'cert-2', status: 'deprecated' })
        )

        logic.actions.deprecateCertification('cert-2')
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.certifications.find((certification) => certification.id === 'cert-2')?.status).toEqual(
            'deprecated'
        )
        // Badges elsewhere read certification state off the shared schema, so it must be refreshed.
        expect(mockRefreshDatabaseSchema).toHaveBeenCalled()
    })

    it('removes the row when revoking', async () => {
        ;(dataCatalogCertificationsDestroy as jest.Mock).mockResolvedValue(undefined)

        logic.actions.revokeCertification('cert-1')
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.certifications.map((certification) => certification.id)).not.toContain('cert-1')
        // Badges elsewhere read certification state off the shared schema, so it must be refreshed.
        expect(mockRefreshDatabaseSchema).toHaveBeenCalled()
    })
})
