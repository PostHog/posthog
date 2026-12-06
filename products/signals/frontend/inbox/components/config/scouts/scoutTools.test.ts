import { FEATURE_FLAGS } from 'lib/constants'

import type { ScoutToolCatalogueApi } from 'products/signals/frontend/generated/api.schemas'

import { SCOUT_TOOL_CATALOGUE } from './scoutToolFixtures'
import { deriveScoutToolWriteScopes, groupScoutTools, runContextScoutToolLabels } from './scoutTools'

const CONTRACT_SPACE_RUN_CONTEXT_TOOLS = [
    'scout-space-get',
    'scout-space-update',
    'scout-space-context-update',
    'scout-space-reports-add',
    'scout-space-spec-propose',
    'scout-space-spec-update',
    'scout-space-setup',
] as const

const SPACES_FLAGS_ON = {
    [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
    [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'test',
    [FEATURE_FLAGS.SELF_DRIVING_SPACES]: true,
}

const CATALOGUE_WITH_SPACE_TOOLS: ScoutToolCatalogueApi = {
    ...SCOUT_TOOL_CATALOGUE,
    tools: [
        ...SCOUT_TOOL_CATALOGUE.tools,
        {
            name: 'scout-space-get',
            title: 'Get space',
            summary: 'Read the space this scout runs in.',
            category: 'Spaces',
            feature: 'spaces',
            required_scopes: [],
            is_read_only: true,
            requires_ai_consent: false,
            holdable: true,
            missing_scopes: [],
            feature_flag: FEATURE_FLAGS.SELF_DRIVING_SPACES,
            feature_flag_behavior: 'enable',
            feature_flag_variant: null,
            hidden_when_flag_on: null,
            feature_entitlement: null,
        },
        {
            name: 'inbox-spaces-list',
            title: 'List spaces',
            summary: 'List spaces in this project.',
            category: 'Spaces',
            feature: 'spaces',
            required_scopes: [],
            is_read_only: true,
            requires_ai_consent: false,
            holdable: true,
            missing_scopes: [],
            feature_flag: FEATURE_FLAGS.SELF_DRIVING_SPACES,
            feature_flag_behavior: 'enable',
            feature_flag_variant: null,
            hidden_when_flag_on: null,
            feature_entitlement: null,
        },
    ],
    run_context_tools: [...SCOUT_TOOL_CATALOGUE.run_context_tools, ...CONTRACT_SPACE_RUN_CONTEXT_TOOLS],
}

describe('scoutTools', () => {
    it.each([
        ['read tools only', ['dashboard-get', 'insight-get'], []],
        // `query:read` rides along on a write tool but is not a grant, so it must not show as write access.
        ['a write tool with a read scope too', ['insight-create'], ['insight:write']],
        // `ticket:write` is not grantable, so the API drops it from the derived scopes.
        ['a write tool outside the grantable set', ['conversations-tickets-notes-create'], []],
        ['two write tools', ['insight-create', 'dashboard-update'], ['dashboard:write', 'insight:write']],
    ])('derives the write access the API saves, for %s', (_name, selected, expected) => {
        expect(deriveScoutToolWriteScopes(SCOUT_TOOL_CATALOGUE, selected)).toEqual(expected)
    })

    it.each([
        ['', ['Dashboards', 'Feature flags', 'Product analytics', 'Support']],
        ['insight', ['Product analytics']],
        ['DASHBOARD', ['Dashboards']],
        // The run context tools are always held, so a search never offers them as choices.
        ['scout', []],
        ['skill', []],
    ])('groups the selectable tools for search %p', (search, categories) => {
        expect(groupScoutTools(SCOUT_TOOL_CATALOGUE, search).map((group) => group.category)).toEqual(categories)
    })

    it.each([
        ['no flags set', {}],
        [
            'self-driving-spaces is off',
            {
                [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
                [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'test',
                [FEATURE_FLAGS.SELF_DRIVING_SPACES]: false,
            },
        ],
        [
            'self-driving-quill-ui is control',
            {
                [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
                [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'control',
                [FEATURE_FLAGS.SELF_DRIVING_SPACES]: true,
            },
        ],
    ])('hides all seven space run-context tools and space-flagged tools when %s', (_label, flags) => {
        const labels = runContextScoutToolLabels(CATALOGUE_WITH_SPACE_TOOLS, flags)

        expect(labels).toEqual(['Emit report', 'List scout notes', 'Get skill', 'Get skill file'])
        expect(labels).not.toContain('Get space')
        for (const name of CONTRACT_SPACE_RUN_CONTEXT_TOOLS) {
            expect(labels).not.toContain(name)
        }
        expect(groupScoutTools(CATALOGUE_WITH_SPACE_TOOLS, 'space', flags)).toEqual([])
    })

    it('includes all seven space run-context tools and space-flagged tools when spaces are enabled', () => {
        const labels = runContextScoutToolLabels(CATALOGUE_WITH_SPACE_TOOLS, SPACES_FLAGS_ON)

        expect(labels).toContain('Get space')
        for (const name of CONTRACT_SPACE_RUN_CONTEXT_TOOLS) {
            if (name !== 'scout-space-get') {
                expect(labels).toContain(name)
            }
        }
        expect(groupScoutTools(CATALOGUE_WITH_SPACE_TOOLS, 'space', SPACES_FLAGS_ON).map((g) => g.category)).toEqual([
            'Spaces',
        ])
    })
})
