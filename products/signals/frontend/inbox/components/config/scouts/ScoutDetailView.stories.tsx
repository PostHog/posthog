import { MOCK_DEFAULT_TEAM, MOCK_DEFAULT_USER } from 'lib/api.mock'

import type { Decorator, Meta, StoryObj } from '@storybook/react'
import { useMountedLogic } from 'kea'
import { router } from 'kea-router'
import { useEffect } from 'react'

import { FEATURE_FLAGS } from 'lib/constants'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'
import { userLogic } from 'scenes/userLogic'

import { SceneMenuBarSlotProvider } from '~/layout/scenes/components/SceneMenuBarSlotProvider'
import { mswDecorator } from '~/mocks/browser'

import { mockDailyQuietRuns, mockScoutConfigs, mockScoutRuns } from '../../../__mocks__/scoutConfigs'
import { inboxSceneLogic } from '../../../inboxSceneLogic'
import { QuillScoutSceneTitle } from './QuillScoutSceneTitle'
import { ScoutDetailView } from './ScoutDetailView'
import { trialFixtureConfig } from './trials/scoutTrialsFixtures'
import { createScoutTrialsStoryMocks } from './trials/scoutTrialsStoryMocks'

// One scout's page. Use this to check the health strip and the Reports / Runs / Signals tabs below it.

const SKILL_NAME = mockScoutConfigs[0].skill_name

const meta: Meta<typeof ScoutDetailView> = {
    title: 'Scenes-App/Inbox/ScoutDetailView',
    component: ScoutDetailView,
    args: { skillName: SKILL_NAME },
    parameters: {
        layout: 'fullscreen',
        viewMode: 'story',
        mockDate: '2026-06-11',
        featureFlags: { [FEATURE_FLAGS.PRODUCT_AUTONOMY]: true, [FEATURE_FLAGS.PHAI_SANDBOX_MODE]: true },
        testOptions: { waitForLoadersToDisappear: false },
    },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:id/signals/scout/configs/': () => [200, mockScoutConfigs],
                '/api/projects/:id/signals/scout/runs/recent-per-scout/': () => [200, mockScoutRuns(mockScoutConfigs)],
                '/api/projects/:id/signals/scout/runs/': () => [200, []],
                '/api/projects/:id/signals/scout/runs/emissions/recent/': () => [200, []],
                '/api/projects/:id/signals/scout/runs/findings/summary/': () => [200, null],
                '/api/projects/:id/signals/scout/metadata/current/': () => [200, null],
                '/api/projects/:id/signals/scout/scratchpad/': () => [200, []],
                '/api/projects/:id/signals/scout/notes/': () => [200, []],
            },
        }),
    ],
}
export default meta

type Story = StoryObj<typeof ScoutDetailView>

export const ScoutPage: Story = {}

const longNameScout = {
    ...mockScoutConfigs[0],
    id: 'scout-long-name',
    skill_name: 'signals-scout-checkout-drop-offs-for-annual-enterprise-plans-in-europe',
    scout_origin: 'custom' as const,
}

// The page under the new navigation, with the menu bar in the title row. A long custom name at two widths guards the row
// against overlap: the name truncates before the menus or actions move. The wrapper stands in for the scene container.
export const ScoutPageNewNavigation: Story = {
    args: { skillName: longNameScout.skill_name },
    parameters: {
        featureFlags: [
            FEATURE_FLAGS.PRODUCT_AUTONOMY,
            FEATURE_FLAGS.PHAI_SANDBOX_MODE,
            FEATURE_FLAGS.TODAY_RAIL_NAV,
            FEATURE_FLAGS.SCENE_MENU_BAR,
        ],
        testOptions: { waitForLoadersToDisappear: false, viewportWidths: ['medium', 'superwide'] },
    },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:id/signals/scout/configs/': () => [200, [longNameScout]],
                '/api/projects/:id/signals/scout/runs/recent-per-scout/': () => [200, mockScoutRuns([longNameScout])],
            },
        }),
    ],
    render: (args) => (
        <SceneMenuBarSlotProvider>
            <div className="@container/main-content flex flex-col p-4">
                <QuillScoutSceneTitle skillName={args.skillName} />
                <div className="-mx-4 flex flex-col">
                    <ScoutDetailView {...args} />
                </div>
            </div>
        </SceneMenuBarSlotProvider>
    ),
}

// A scout that filed nothing: no reports segment, and the Reports tab leads with its empty state.
export const ScoutPageNoReports: Story = {
    args: { skillName: mockScoutConfigs[1].skill_name },
}

// The folded run group at its widest, in the narrowest pane it has to survive: runs a day apart
// carry the long date form at both ends of the group header, which has to wrap rather than clip.
export const ScoutPageNarrowRunHistory: Story = {
    args: { skillName: mockScoutConfigs[1].skill_name },
    parameters: { testOptions: { viewport: { width: 375, height: 900 }, waitForLoadersToDisappear: false } },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:id/signals/scout/runs/recent-per-scout/': () => [
                    200,
                    mockDailyQuietRuns(mockScoutConfigs[1]),
                ],
            },
        }),
    ],
}

const trialsMocks = createScoutTrialsStoryMocks()
const trialsDecorators: Decorator[] = [
    (Story) => {
        useMountedLogic(inboxSceneLogic)
        useEffect(() => {
            teamLogic.actions.loadCurrentTeamSuccess({ ...MOCK_DEFAULT_TEAM, id: 2 })
            userLogic.actions.loadUserSuccess({ ...MOCK_DEFAULT_USER, id: 42, is_staff: true })
            router.actions.replace(urls.inboxScout(trialFixtureConfig.skill_name), { tab: 'trials' })
        }, [])
        return <Story />
    },
    mswDecorator({
        ...trialsMocks.mocks,
        get: {
            ...trialsMocks.mocks.get,
            '/api/projects/:id/signals/scout/configs/': () => [200, [trialFixtureConfig]],
            '/api/projects/:id/signals/scout/runs/recent-per-scout/': () => [200, []],
        },
    }),
]

export const ScoutPageTrials: Story = {
    parameters: {
        featureFlags: [FEATURE_FLAGS.PHAI_SANDBOX_MODE, FEATURE_FLAGS.PRODUCT_AUTONOMY, FEATURE_FLAGS.SCOUT_TRIALS],
    },
    args: { skillName: trialFixtureConfig.skill_name },
    decorators: [
        ...trialsDecorators,
        (Story) => (
            <div className="flex h-screen w-full">
                <Story />
            </div>
        ),
    ],
}

export const ScoutPageTrialsNarrow: Story = {
    parameters: {
        featureFlags: [FEATURE_FLAGS.PHAI_SANDBOX_MODE, FEATURE_FLAGS.PRODUCT_AUTONOMY, FEATURE_FLAGS.SCOUT_TRIALS],
    },
    args: { skillName: trialFixtureConfig.skill_name },
    decorators: [
        ...trialsDecorators,
        (Story) => (
            // A docked side panel leaves about 520px for this scene on a laptop.
            <div className="flex h-screen w-[520px] max-w-full">
                <Story />
            </div>
        ),
    ],
}

const INSTRUCTIONS_SKILL_BODY = `# Error tracking scout

Watch new and spiking error issues, and report the ones a person should look at today.

## When to report

Report an issue when it affects more than one person, or when it started after the last release.

\`\`\`bash
# Not a heading: the rail skips lines inside code blocks
posthog-cli issues list --status active
\`\`\`

## When to stay quiet

Stay quiet about issues that already have an open report.

### Known noise

Browser extension errors and network timeouts.
`

const INSTRUCTIONS_FILE_BODY = `---
name: triage-checklist
---
# Triage checklist

## Check the release

Compare the first-seen time with the latest deploy.

## Check the reach

Count the people affected in the last day.
`

function instructionsSkill(config: (typeof mockScoutConfigs)[number], version: number): Record<string, any> {
    const files = [
        { path: 'references/triage-checklist.md', content_type: 'text/markdown' },
        { path: 'scripts/fetch_issues.py', content_type: 'text/x-python' },
    ]
    const versions = [3, 2, 1].map((number) => ({
        id: `skill-version-${number}`,
        version: number,
        version_description: number === 3 ? 'Skip extension errors' : null,
        created_by: { id: 1, uuid: 'user-1', first_name: 'Ada', email: 'ada@example.com' },
        created_at: `2026-06-0${number}T10:00:00Z`,
        is_latest: number === 3,
    }))
    const shown = versions.find((summary) => summary.version === version) ?? versions[0]
    return {
        skill: {
            id: shown.id,
            name: config.skill_name,
            description: 'Reports error issues that need a person today.',
            body: INSTRUCTIONS_SKILL_BODY,
            outline: [
                { level: 1, text: 'Error tracking scout' },
                { level: 2, text: 'When to report' },
                { level: 2, text: 'When to stay quiet' },
                { level: 3, text: 'Known noise' },
            ],
            files,
            version: shown.version,
            version_description: shown.version_description,
            version_count: 3,
            latest_version: 3,
            is_latest: shown.is_latest,
            created_at: shown.created_at,
            first_version_created_at: '2026-06-01T10:00:00Z',
            created_by: shown.created_by,
            owners: [],
            metadata: {},
            allowed_tools: [],
            license: '',
            compatibility: '',
        },
        versions,
        has_more: false,
    }
}

function instructionsDecorators(config: (typeof mockScoutConfigs)[number], file?: string): Decorator[] {
    return [
        (Story) => {
            useMountedLogic(inboxSceneLogic)
            useEffect(() => {
                router.actions.replace(urls.inboxScout(config.skill_name), { tab: 'instructions', file })
            }, [])
            return <Story />
        },
        mswDecorator({
            get: {
                '/api/projects/:id/signals/scout/configs/': () => [200, [config]],
                '/api/projects/:id/signals/scout/runs/recent-per-scout/': () => [200, mockScoutRuns([config])],
                '/api/projects/:id/llm_skills/resolve/name/:name/': ({ request }) => [
                    200,
                    instructionsSkill(config, Number(new URL(request.url).searchParams.get('version') ?? 3)),
                ],
                '/api/projects/:id/llm_skills/name/:name/files/*': () => [
                    200,
                    { path: file, content: INSTRUCTIONS_FILE_BODY, content_type: 'text/markdown' },
                ],
            },
        }),
    ]
}

// The Instructions tab on SKILL.md: the rail lists the outline and the files beside the reader.
export const ScoutPageInstructions: Story = {
    parameters: { testOptions: { waitForLoadersToDisappear: false, snapshotBrowsers: [] } },
    decorators: instructionsDecorators(mockScoutConfigs[0]),
}

const customScout = { ...mockScoutConfigs[0], scout_origin: 'custom' as const }

// A bundled file at phone width: the rail moves above the reader as a file select and a contents menu.
export const ScoutPageInstructionsFileNarrow: Story = {
    parameters: { testOptions: { viewport: { width: 390, height: 900 }, waitForLoadersToDisappear: false } },
    decorators: instructionsDecorators(customScout, 'references/triage-checklist.md'),
}

const atSpendLimitScout = {
    ...mockScoutConfigs[0],
    spend_limit_usd: 5,
    spend_limit_window: 'week' as const,
    spend_in_window_usd: 5.37,
    spend_limit_reached: true,
    spend_limit_resumes_at: '2026-06-13T09:20:00Z',
}

// A scout at its spend limit: still enabled, with the tag beside its status, the usage strip under the header, and
// Run now disabled with the reason.
export const ScoutPageAtSpendLimit: Story = {
    parameters: {
        featureFlags: [
            FEATURE_FLAGS.PRODUCT_AUTONOMY,
            FEATURE_FLAGS.PHAI_SANDBOX_MODE,
            FEATURE_FLAGS.SCOUTS_SPEND_LIMIT,
        ],
        testOptions: { waitForLoadersToDisappear: false, snapshotBrowsers: [] },
    },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:id/signals/scout/configs/': () => [
                    200,
                    [atSpendLimitScout, ...mockScoutConfigs.slice(1)],
                ],
            },
        }),
    ],
}
