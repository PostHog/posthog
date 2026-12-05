import { initKeaTests } from '~/test/init'
import { expectLogic } from '~/test/keaTestUtils'

import * as generated from './generated/api'
import type { MCPServerInstallationApi, MCPServerInstallationToolApi } from './generated/api.schemas'
import { installationForTemplate, mcpStoreLogic } from './mcpStoreLogic'

jest.mock('./generated/api')

const mocked = jest.mocked(generated)

function installation(id: string, url: string, gatewayServerId: string | null = null): MCPServerInstallationApi {
    return {
        id,
        template_id: null,
        gateway_server_id: gatewayServerId,
        name: id,
        description: '',
        icon_key: '',
        icon_domain: '',
        url,
        scope: 'shared',
        is_owner: true,
        needs_reauth: false,
        pending_oauth: false,
        proxy_url: '',
        tool_count: 1,
        created_at: '2026-01-01T00:00:00Z',
        updated_at: '2026-01-01T00:00:00Z',
    }
}

function tool(installationId: string): MCPServerInstallationToolApi {
    return {
        id: `${installationId}-tool`,
        tool_name: 'create_issue',
        display_name: 'Create issue',
        description: '',
        input_schema: {},
        approval_state: 'approved',
        team_state: null,
        locked: false,
        decided_by: 'default',
        last_seen_at: '2026-01-01T00:00:00Z',
        removed_at: null,
        created_at: '2026-01-01T00:00:00Z',
        updated_at: '2026-01-01T00:00:00Z',
    }
}

describe('mcpStoreLogic', () => {
    let logic: ReturnType<typeof mcpStoreLogic.build>

    beforeEach(async () => {
        initKeaTests()
        jest.resetAllMocks()
        mocked.mcpServersList.mockResolvedValue({ count: 0, results: [] })
        mocked.mcpServerInstallationsList.mockResolvedValue({ count: 0, results: [] })

        logic = mcpStoreLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
    })

    afterEach(() => {
        logic.unmount()
        jest.restoreAllMocks()
    })

    it.each([
        [
            'gateway server',
            [
                installation('source', 'https://shared.example.com/mcp/tok_abc', 'server-a'),
                installation('same-server', 'https://shared.example.com', 'server-a'),
                installation('other-server', 'https://shared.example.com', 'server-b'),
            ],
        ],
        [
            'url for installations not linked to a gateway server',
            [
                installation('source', 'https://shared.example.com/mcp'),
                installation('same-server', 'https://shared.example.com/mcp'),
                installation('other-server', 'https://other.example.com/mcp'),
            ],
        ],
    ])(
        'reloads only loaded installations for the shared server whose policy changed, by %s',
        async (_, installations) => {
            logic.actions.loadInstallationsSuccess(installations)
            logic.actions.loadInstallationToolsSuccess(
                Object.fromEntries(installations.map(({ id }) => [id, [tool(id)]]))
            )
            mocked.mcpServerInstallationsToolsPartialUpdate.mockResolvedValue(tool('source'))
            const listTools = mocked.mcpServerInstallationsToolsRetrieve.mockImplementation(
                async (_projectId, installationId) => ({ count: 1, results: [tool(installationId)] })
            )

            await expectLogic(logic, () => {
                logic.actions.setToolApprovalState({
                    installationId: 'source',
                    toolName: 'create_issue',
                    approvalState: 'needs_approval',
                })
            }).toFinishAllListeners()

            expect(listTools.mock.calls.map(([, installationId]) => installationId).sort()).toEqual([
                'same-server',
                'source',
            ])
        }
    )
})

describe('installationForTemplate', () => {
    const template = { id: 'tpl-box', url: 'https://mcp.box.com' } as Parameters<typeof installationForTemplate>[1]

    it.each([
        ['your own custom installation of the catalog URL', true, 'inst-1'],
        ["a teammate's installation listed by the same origin", false, undefined],
    ])('matches %s', (_case, isOwner, expectedId) => {
        const listed = { ...installation('inst-1', 'https://mcp.box.com'), is_owner: isOwner }

        expect(installationForTemplate([listed], template)?.id).toBe(expectedId)
    })
})
