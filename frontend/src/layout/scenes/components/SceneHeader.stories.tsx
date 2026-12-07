import { Meta, StoryObj } from '@storybook/react'
import { within } from '@testing-library/dom'
import userEvent from '@testing-library/user-event'
import { Fragment, ReactNode, useLayoutEffect, useRef, useState } from 'react'

import { IconChevronDown } from '@posthog/icons'
import {
    Button,
    Callout,
    CalloutActions,
    CalloutClose,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    CalloutTitle,
    type CalloutTone,
    Card,
    CardContent,
    CardDescription,
    CardHeader,
    CardTitle,
    Dot,
    Skeleton,
} from '@posthog/quill'

import { FEATURE_FLAGS } from 'lib/constants'
import { App } from 'scenes/App'
import { createInsightStory, insightSceneMswDecorator } from 'scenes/insights/__mocks__/createInsightScene'
import { urls } from 'scenes/urls'

import { Navigation } from '~/layout/navigation-3000/Navigation'
import { mswDecorator } from '~/mocks/browser'
import funnelTopToBottom from '~/mocks/fixtures/api/projects/team_id/insights/funnelTopToBottom.json'
import trendsBarBreakdown from '~/mocks/fixtures/api/projects/team_id/insights/trendsBarBreakdown.json'
import trendsPieBreakdown from '~/mocks/fixtures/api/projects/team_id/insights/trendsPieBreakdown.json'
import { toPaginatedResponse } from '~/mocks/handlers'
import { ProductKey } from '~/queries/schema/schema-general'

import __dashboard1 from 'products/dashboards/frontend/__mocks__/dashboard1.json'
import __dashboards from 'products/dashboards/frontend/__mocks__/dashboards.json'
import insightsJson from 'products/product_analytics/frontend/insights/savedInsights/__mocks__/insights.json'

import { QuillSceneSubheader } from './QuillSceneSubheader'
import { SceneContentContext } from './SceneContent'
import {
    SceneMenuBar,
    SceneMenuBarItem,
    SceneMenuBarMenu,
    SceneMenuBarSeparator,
    SceneMenuBarSubMenu,
} from './SceneMenuBar'
import { SceneMenuBarSlotProvider } from './SceneMenuBarSlotProvider'
import { SceneTitleSection } from './SceneTitleSection'

// The stories that run the real app need a window wider than 768px, because below that the app switches to its phone
// layout, which hides this header. The made-up pages take a width control instead, so they cover narrow scenes too.

const FLAGS = [FEATURE_FLAGS.TODAY_RAIL_NAV, FEATURE_FLAGS.SCENE_MENU_BAR, FEATURE_FLAGS.CONSISTENT_SCENE_HEADER]

const HEADER_DOCS = `
The scene header for the quill UI under \`today-rail-nav\`, behind the \`consistent-scene-header\` flag. Every scene fills the same slots, so pages read the same way.

### Anatomy

The numbers match the Anatomy story.

1. **Product callout**: about the whole product, such as a delay or an outage. Full width, above row 1.
2. **Navigation**: the product, then the page name. Each crumb has a caret that searches its level. Clicking a name the object owns renames it.
3. **General actions**: the File, Edit, View, Metadata and Help menus, in that order. Empty menus are hidden. Every action on the page is in one of them, and each menu opens with a search across all of them.
4. **Page and product actions**: product settings (gear), then the page primary. At most one primary, filled and rightmost. On a list page the product's New <thing> is the primary, and a detail page leaves it out.
5. **Page descriptor**: line 2 of row 1, the object's own description on one line. It shows when there is text or the person can edit it, and reads "Add a description" when it is empty and editable.
6. **Page callout**: about this object, so it shows on every tab. Between the rows.
7. **Tabs**: a tab goes to another page or another section of the object. Tabs take all the room the actions leave, at least 70% of the row, and scroll sideways behind arrow buttons when they don't fit.
8. **Tab actions**: belong to the selected tab and change with it. Up to 30% of the row next to tabs. The rest move into ⋯, from the last one back. An object's values, such as status and assignee, can come first, before a divider.
9. **Tab callout**: about the selected tab, at the top of its body.
10. **Body**: the tab's content. An optional tab descriptor and the filter row go at its top.

### Sizes

Row 1 is 42px, or 68px with a page descriptor. Row 2 is 38px, and is left out when the page has neither tabs nor actions.

### When space runs short

Nothing in the header wraps onto a new line. When row 1 runs out of room, its parts give way in this order, and come back in reverse:

1. The name shortens, down to 140px.
2. Crumbs before the name drop to their icon. The label stays for screen readers.
3. The menus fold into one Menu button, with the same search.
4. The gear hides, the actions before the primary move into ⋯, and the Menu button drops its label.
5. The name shortens below 140px.

The page primary never folds. In row 2, tabs scroll once they reach the actions, then tab actions move into ⋯.

### Sticking and dividers

In a scene 672px or wider, row 1 sticks to the top and keeps its own divider, and row 2 scrolls under it. In a narrower scene nothing sticks, and the header has one divider, under its last row.
`

type MenuItem = string | { sub: string; items: string[] }

interface Tab {
    key: string
    label: string
    actions?: string[]
}

interface Value {
    label?: string
    value: string
    dot?: 'warning' | 'success' | 'destructive' | 'info'
}

interface Variation {
    productKey?: ProductKey
    icon: string
    parent?: { name: string; path: string }
    name: string
    editable?: boolean
    siblings?: string[]
    menus: Partial<Record<'File' | 'Edit' | 'View', MenuItem[]>>
    newThing?: string
    primary?: string
    tabs?: Tab[]
    values?: Value[]
    actions?: string[]
}

const VARIATIONS: Record<string, Variation> = {
    flag: {
        productKey: ProductKey.FEATURE_FLAGS,
        icon: 'feature_flag',
        parent: { name: 'Feature flags', path: urls.featureFlags() },
        name: 'new-onboarding-flow',
        editable: true,
        siblings: ['new-onboarding-flow', 'billing-v2', 'dark-mode', 'session-replay-sampling', 'web-vitals'],
        menus: {
            File: [
                { sub: 'Create', items: ['Experiment', 'Survey', 'Insight'] },
                '---',
                'Copy key',
                'Copy to another project…',
                'Manage with Terraform…',
                '---',
                'Delete',
            ],
            Edit: ['Duplicate…', 'Rename', '---', 'Disable flag'],
            View: ['View recordings', 'View usage dashboard'],
        },
        primary: 'Edit',
        tabs: [
            { key: 'overview', label: 'Overview', actions: ['Copy key'] },
            { key: 'usage', label: 'Usage', actions: ['Add to dashboard'] },
            { key: 'variants', label: 'Variants', actions: ['Add variant'] },
            { key: 'projects', label: 'Projects', actions: ['Copy to project…'] },
            { key: 'schedule', label: 'Schedule', actions: ['Add change'] },
            { key: 'permissions', label: 'Permissions', actions: ['Add role'] },
            { key: 'feedback', label: 'Feedback', actions: ['New survey'] },
            { key: 'history', label: 'History', actions: ['Export'] },
        ],
    },
    issue: {
        icon: 'error_tracking',
        parent: { name: 'Error tracking', path: urls.errorTracking() },
        name: "TypeError: Cannot read properties of undefined (reading 'map')",
        menus: {
            File: ['Copy link', 'Export events…', '---', 'Delete'],
            Edit: ['Merge into…', 'Split…', '---', 'Suppress'],
            View: ['View recordings', 'View logs'],
        },
        primary: 'Resolve',
        tabs: [
            { key: 'stack', label: 'Stack trace', actions: ['Copy trace'] },
            { key: 'events', label: 'Events', actions: ['Export'] },
            { key: 'recordings', label: 'Recordings' },
            { key: 'logs', label: 'Logs' },
        ],
        values: [
            { value: 'Active', dot: 'warning' },
            { label: 'Assignee', value: 'Unassigned' },
            { label: 'Priority', value: 'Medium' },
        ],
    },
    surveys: {
        productKey: ProductKey.SURVEYS,
        icon: 'survey',
        name: 'Surveys',
        menus: {},
        primary: 'New survey',
    },
}

function menuItems(items: MenuItem[]): ReactNode {
    return items.map((item, index) =>
        typeof item === 'string' ? (
            item === '---' ? (
                <SceneMenuBarSeparator key={index} />
            ) : (
                <SceneMenuBarItem
                    key={index}
                    variant={/^(Delete|Archive)/.test(item) ? 'destructive' : undefined}
                    onClick={() => {}}
                >
                    {item}
                </SceneMenuBarItem>
            )
        ) : (
            <SceneMenuBarSubMenu key={index} label={item.sub}>
                {item.items.map((sub) => (
                    <SceneMenuBarItem key={sub} onClick={() => {}}>
                        {sub}
                    </SceneMenuBarItem>
                ))}
            </SceneMenuBarSubMenu>
        )
    )
}

function ValueButton({ value }: { value: Value }): JSX.Element {
    return (
        <Button variant="default" size="sm">
            {value.dot && <Dot variant={value.dot} aria-hidden />}
            {value.label && <span className="text-muted-foreground">{value.label}:</span>}
            <span>{value.value}</span>
            <IconChevronDown className="text-muted-foreground" />
        </Button>
    )
}

function VariationPage({ variation, width }: { variation: Variation; width?: number }): JSX.Element {
    const [tab, setTab] = useState(variation.tabs?.[0]?.key)
    const [name, setName] = useState(variation.name)
    const tabActions = variation.tabs ? variation.tabs.find((t) => t.key === tab)?.actions : variation.actions
    const values = variation.values ?? []

    const rowTwoActions =
        values.length || tabActions?.length ? (
            <>
                {values.map((value, index) => (
                    <ValueButton key={index} value={value} />
                ))}
                {values.length > 0 && !!tabActions?.length && (
                    <span className="mx-1 h-4 w-px shrink-0 bg-[var(--border)]" aria-hidden />
                )}
                {tabActions?.map((action) => (
                    <Button key={action} variant="outline" size="sm">
                        {action}
                    </Button>
                ))}
            </>
        ) : undefined

    return (
        <div className="@container/main-content min-h-screen bg-[var(--scene-layout-background)]" style={{ width }}>
            <SceneContentContext.Provider value={{ productKey: variation.productKey ?? null }}>
                <SceneMenuBarSlotProvider>
                    <div className="scene-content flex flex-col gap-y-4 p-4">
                        <SceneMenuBar>
                            {(['File', 'Edit', 'View'] as const).map((label) =>
                                variation.menus[label] ? (
                                    <SceneMenuBarMenu key={label} label={label}>
                                        {menuItems(variation.menus[label]!)}
                                    </SceneMenuBarMenu>
                                ) : (
                                    <Fragment key={label} />
                                )
                            )}
                        </SceneMenuBar>
                        <SceneTitleSection
                            name={name}
                            resourceType={{ type: variation.icon }}
                            forceBackTo={
                                variation.parent
                                    ? { key: 'parent', name: variation.parent.name, path: variation.parent.path }
                                    : undefined
                            }
                            canEdit={variation.editable}
                            onNameChange={variation.editable ? setName : undefined}
                            nameSwitcher={
                                variation.siblings
                                    ? {
                                          label: variation.parent?.name ?? 'Items',
                                          items: variation.siblings.map((sibling) => ({
                                              key: sibling,
                                              name: sibling,
                                              path: '#',
                                          })),
                                          currentKey: name,
                                          allLink: { name: `All ${variation.parent?.name.toLowerCase()}`, path: '#' },
                                      }
                                    : undefined
                            }
                            actions={
                                variation.newThing || variation.primary ? (
                                    <>
                                        {variation.newThing && (
                                            <Button variant="secondary">{variation.newThing}</Button>
                                        )}
                                        {variation.primary && <Button variant="primary">{variation.primary}</Button>}
                                    </>
                                ) : undefined
                            }
                            subheader={
                                variation.tabs || rowTwoActions ? (
                                    <QuillSceneSubheader
                                        tabs={variation.tabs?.map(({ key, label }) => ({ key, label }))}
                                        activeKey={tab}
                                        onChange={setTab}
                                        actions={rowTwoActions}
                                    />
                                ) : undefined
                            }
                        />
                        <div className="flex flex-col gap-3" aria-hidden>
                            <Skeleton className="h-8 w-2/3" />
                            <Skeleton className="h-48 w-full" />
                            <Skeleton className="h-32 w-full" />
                        </div>
                    </div>
                </SceneMenuBarSlotProvider>
            </SceneContentContext.Provider>
        </div>
    )
}

const PLAYGROUND_TABS = [
    'Overview',
    'Usage',
    'Variants',
    'Projects',
    'Schedule',
    'Permissions',
    'Feedback',
    'History',
    'Settings',
    'Logs',
]
const PLAYGROUND_TAB_ACTIONS = ['Share', 'Add to dashboard', 'Set up alert', 'Export']
const PLAYGROUND_VALUES: Value[] = [
    { value: 'Active', dot: 'success' },
    { label: 'Owner', value: 'Unassigned' },
    { label: 'Stage', value: 'Beta' },
]
const PLAYGROUND_DESCRIPTIONS = {
    None: '',
    Short: 'Rolls out the new onboarding flow to new signups.',
    Long: 'Rolls out the new onboarding flow to new signups in the EU and the US, except teams on the legacy plan, while we compare activation with the old flow.',
    'Several lines': '**Rollout plan**\n\n- 10% of new signups this week\n- 50% next week if activation holds',
}
interface CalloutCopy {
    tone: CalloutTone
    title: string
    description: string
    action?: string
}
type CalloutScope = 'Product' | 'Page' | 'Tab'
const PLAYGROUND_CALLOUTS: Record<CalloutScope, CalloutCopy> = {
    Product: {
        tone: 'warning',
        title: 'Feature flags: changes are delayed',
        description: 'Changes to any flag can take up to 10 minutes to reach your users.',
        action: 'View status',
    },
    Page: {
        tone: 'info',
        title: 'This flag is shared with 2 other projects',
        description: 'Changes here apply to every project that uses it.',
    },
    Tab: {
        tone: 'destructive',
        title: "Couldn't load usage data",
        description: 'Refresh the page. If it keeps happening, contact support.',
        action: 'Refresh',
    },
}
const PLAYGROUND_CALLOUT_SETS: Record<'None' | CalloutScope | 'All three', CalloutScope[]> = {
    None: [],
    Product: ['Product'],
    Page: ['Page'],
    Tab: ['Tab'],
    'All three': ['Product', 'Page', 'Tab'],
}

/** A product or page callout spans the scene as a strip, flush with the header. A tab callout is a card in the body. */
function ScopedCallout({
    copy,
    strip,
    onDismiss,
    dismissible = copy.tone === 'info',
    anatomySlot,
}: {
    copy: CalloutCopy
    strip?: boolean
    onDismiss?: () => void
    dismissible?: boolean
    anatomySlot?: string
}): JSX.Element {
    return (
        <Callout
            data-anatomy={anatomySlot}
            tone={copy.tone}
            // A strip lines up with the scene's 16px padding. The Callout reserves room for its close button with end
            // padding, which the strip's own padding would override, so the strip adds that room back.
            className={
                strip
                    ? '-mx-4 -mt-4 w-auto rounded-none border-x-0 border-t-0 px-4 has-[>[data-slot=callout-close]]:pe-11'
                    : undefined
            }
        >
            <CalloutIcon />
            <CalloutContent className={strip ? 'flex-row flex-wrap items-baseline gap-x-1.5' : undefined}>
                <CalloutTitle>{copy.title}</CalloutTitle>
                <CalloutDescription>{copy.description}</CalloutDescription>
            </CalloutContent>
            {copy.action && (
                <CalloutActions>
                    <Button variant="outline" size={strip ? 'sm' : undefined}>
                        {copy.action}
                    </Button>
                </CalloutActions>
            )}
            {dismissible && onDismiss && (
                <CalloutClose aria-label="Dismiss" onClick={onDismiss} className={strip ? 'end-3' : undefined} />
            )}
        </Callout>
    )
}

interface PlaygroundArgs {
    width: number
    page: 'Object' | 'Product page'
    name: string
    canEdit: boolean
    description: keyof typeof PLAYGROUND_DESCRIPTIONS
    menus: boolean
    newThing: boolean
    primary: 'None' | 'Edit' | 'Add' | 'Resolve' | 'New flag'
    tabs: number
    tabDescription: string
    tabActions: number
    values: boolean
    callouts: keyof typeof PLAYGROUND_CALLOUT_SETS
}

function HeaderPlayground(args: PlaygroundArgs): JSX.Element {
    const isObject = args.page === 'Object'
    const [name, setName] = useState(args.name)
    const [description, setDescription] = useState(PLAYGROUND_DESCRIPTIONS[args.description])
    const tabs = PLAYGROUND_TABS.slice(0, args.tabs).map((label) => ({
        key: label.toLowerCase(),
        label,
        description: args.tabDescription || undefined,
    }))
    const [tab, setTab] = useState(tabs[0]?.key)
    const [dismissed, setDismissed] = useState<CalloutScope[]>([])
    const shownCallout = (scope: CalloutScope): CalloutCopy | null =>
        PLAYGROUND_CALLOUT_SETS[args.callouts].includes(scope) && !dismissed.includes(scope)
            ? PLAYGROUND_CALLOUTS[scope]
            : null
    const dismiss = (scope: CalloutScope) => () => setDismissed([...dismissed, scope])
    const productCallout = shownCallout('Product')
    const pageCallout = shownCallout('Page')
    const tabCallout = shownCallout('Tab')
    const values = args.values ? PLAYGROUND_VALUES : []
    const tabActions = PLAYGROUND_TAB_ACTIONS.slice(0, args.tabActions)

    const rowTwoActions =
        values.length || tabActions.length ? (
            <>
                {values.map((value, index) => (
                    <ValueButton key={index} value={value} />
                ))}
                {values.length > 0 && tabActions.length > 0 && (
                    <span className="mx-1 h-4 w-px shrink-0 bg-[var(--border)]" aria-hidden />
                )}
                {tabActions.map((action) => (
                    <Button key={action} variant="outline" size="sm">
                        {action}
                    </Button>
                ))}
            </>
        ) : undefined

    return (
        <div
            className="@container/main-content min-h-screen bg-[var(--scene-layout-background)]"
            style={{ width: args.width }}
        >
            <SceneContentContext.Provider value={{ productKey: ProductKey.FEATURE_FLAGS }}>
                <SceneMenuBarSlotProvider>
                    <div className="scene-content flex flex-col gap-y-4 p-4">
                        {productCallout && <ScopedCallout copy={productCallout} strip onDismiss={dismiss('Product')} />}
                        {args.menus && (
                            <SceneMenuBar>
                                {(['File', 'Edit', 'View'] as const).map((label) => (
                                    <SceneMenuBarMenu key={label} label={label}>
                                        {menuItems(VARIATIONS.flag.menus[label] ?? [])}
                                    </SceneMenuBarMenu>
                                ))}
                            </SceneMenuBar>
                        )}
                        <SceneTitleSection
                            name={isObject ? name : 'Feature flags'}
                            // A product page passes its fixed summary and no `onDescriptionChange`, so the header drops it.
                            description={
                                isObject ? description : 'Safely roll out new features and target specific users.'
                            }
                            onDescriptionChange={isObject ? setDescription : undefined}
                            markdown
                            resourceType={{ type: 'feature_flag' }}
                            forceBackTo={
                                isObject
                                    ? { key: 'parent', name: 'Feature flags', path: urls.featureFlags() }
                                    : undefined
                            }
                            canEdit={args.canEdit}
                            onNameChange={isObject ? setName : undefined}
                            nameSwitcher={
                                isObject
                                    ? {
                                          label: 'Feature flags',
                                          items: (VARIATIONS.flag.siblings ?? []).map((sibling) => ({
                                              key: sibling,
                                              name: sibling,
                                              path: '#',
                                          })),
                                          currentKey: name,
                                          allLink: { name: 'All feature flags', path: '#' },
                                      }
                                    : undefined
                            }
                            actions={
                                (args.newThing && !isObject) || args.primary !== 'None' ? (
                                    <>
                                        {args.newThing && !isObject && <Button variant="secondary">New flag</Button>}
                                        {args.primary !== 'None' && <Button variant="primary">{args.primary}</Button>}
                                    </>
                                ) : undefined
                            }
                            subheader={
                                pageCallout || tabs.length || rowTwoActions ? (
                                    <>
                                        {pageCallout && (
                                            <ScopedCallout copy={pageCallout} strip onDismiss={dismiss('Page')} />
                                        )}
                                        {(tabs.length > 0 || rowTwoActions) && (
                                            <QuillSceneSubheader
                                                tabs={tabs.length ? tabs : undefined}
                                                activeKey={tab}
                                                onChange={setTab}
                                                actions={rowTwoActions}
                                            />
                                        )}
                                    </>
                                ) : undefined
                            }
                        />
                        {tabCallout && <ScopedCallout copy={tabCallout} onDismiss={dismiss('Tab')} />}
                        <div className="flex flex-col gap-3" aria-hidden>
                            <Skeleton className="h-8 w-2/3" />
                            <Skeleton className="h-48 w-full" />
                            <Skeleton className="h-32 w-full" />
                        </div>
                    </div>
                </SceneMenuBarSlotProvider>
            </SceneContentContext.Provider>
        </div>
    )
}

const WIDTHS = { Full: undefined, '1024px': 1024, '720px': 720, '520px': 520, '390px': 390 } as const
type WidthName = keyof typeof WIDTHS

interface VariationArgs {
    width: WidthName
}

// The sidebar's open state persists in localStorage, so each app story sets it before the app mounts.
const withSidebar =
    (open: boolean) =>
    (Story: () => JSX.Element): JSX.Element => {
        window.localStorage.setItem('layout.today.todayShellLogic.sidebarOpen', String(open))
        return <Story />
    }

const insightFixtures = [trendsBarBreakdown, trendsPieBreakdown, funnelTopToBottom]
const insightsListMocks = mswDecorator({
    get: {
        '/api/environments/:team_id/insights': toPaginatedResponse(
            insightsJson.results.slice(0, 8).map((result, i) => ({
                ...result,
                query: insightFixtures[i % insightFixtures.length].query,
                result: insightFixtures[i % insightFixtures.length].result,
            }))
        ),
    },
    post: {
        '/api/projects/:team_id/file_system/home_folder/': { id: 'home-folder', path: 'Home' },
    },
})

const dashboardFixture = __dashboard1 as any
const dashboard = {
    ...dashboardFixture,
    user_access_level: 'editor',
    tiles: dashboardFixture.tiles.map((tile: any) => ({
        ...tile,
        is_cached: true,
        insight: tile.insight && {
            ...tile.insight,
            last_refresh: '2023-02-17T22:00:00Z',
            is_cached: true,
            cache_target_age: '2023-02-19T00:00:00Z',
        },
    })),
}
const weeklySignups = { ...dashboardFixture.tiles[0].insight, user_access_level: 'editor' }
const tileInsights = dashboard.tiles.flatMap((tile: any) => (tile.insight ? [tile.insight] : []))
const dashboardMocks = mswDecorator({
    get: {
        '/api/environments/:team_id/dashboards/': __dashboards as any,
        '/api/environments/:team_id/dashboards/:id/': dashboard,
        '/api/environments/:team_id/insights/:id/': ({ params }) => {
            const insight = tileInsights.find((candidate: any) => String(candidate.id) === params.id)
            return insight ? [200, insight] : [404, { detail: 'Insight not found' }]
        },
        '/api/projects/:team_id/events_retention/': [200, { retention_months: null, retained_from: null }],
        '/api/environments/:team_id/warehouse/variables/': [],
    },
    post: { '/api/environments/:team_id/insights/cancel/': [201] },
})

const meta: Meta<VariationArgs> = {
    title: 'Components/Scene header',
    tags: ['autodocs'],
    parameters: {
        layout: 'fullscreen',
        viewMode: 'story',
        mockDate: '2023-02-18',
        featureFlags: FLAGS,
        testOptions: { viewport: { width: 1440, height: 900 }, waitForSelector: 'header[data-quill]' },
        docs: { description: { component: HEADER_DOCS } },
    },
}
export default meta

type Story = StoryObj<VariationArgs>

const widthArg: Pick<Story, 'args' | 'argTypes'> = {
    args: { width: 'Full' },
    argTypes: { width: { control: 'inline-radio', options: Object.keys(WIDTHS) } },
}

type CalloutChoice = 'Off' | 'Info' | 'Warning' | 'Success' | 'Error' | 'Neutral'
type CalloutKind = Exclude<CalloutChoice, 'Off'>
const CALLOUT_CHOICES: CalloutChoice[] = ['Off', 'Info', 'Warning', 'Success', 'Error', 'Neutral']
const CALLOUT_TONES: Record<CalloutKind, CalloutTone> = {
    Info: 'info',
    Warning: 'warning',
    Success: 'success',
    Error: 'destructive',
    Neutral: 'default',
}
// Made-up copy for each scope and kind, so a tone never reads against its message.
const FULL_PAGE_CALLOUTS: Record<CalloutScope, Record<CalloutKind, Omit<CalloutCopy, 'tone'>>> = {
    Product: {
        Info: {
            title: 'Flags now load from a server closer to your users',
            description: 'Nothing changes in your code.',
        },
        Warning: {
            title: 'Feature flags: changes are delayed',
            description: 'Changes to any flag can take up to 10 minutes to reach your users.',
            action: 'View status',
        },
        Success: {
            title: 'Flag changes reach your users on time again',
            description: 'The delay earlier today is fixed.',
        },
        Error: {
            title: 'Feature flags are failing to evaluate',
            description: 'Some users get the default value until this is fixed.',
            action: 'View status',
        },
        Neutral: {
            title: 'The flag editor changes next month',
            description: 'Your flags and their history stay the same.',
            action: 'Read more',
        },
    },
    Page: {
        Info: {
            title: 'This flag is shared with 2 other projects',
            description: 'Changes here apply to every project that uses it.',
        },
        Warning: {
            title: 'This flag has no release conditions',
            description: 'It is on for nobody. Add a condition to roll it out.',
            action: 'Add condition',
        },
        Success: {
            title: 'This flag is rolled out to everyone',
            description: 'You can remove it from your code when you are ready.',
        },
        Error: {
            title: "Your last change didn't save",
            description: 'Your users still get the old values. Try saving again.',
            action: 'Save again',
        },
        Neutral: {
            title: 'This flag belongs to an experiment',
            description: 'Change its variants from the experiment.',
            action: 'Open experiment',
        },
    },
    Tab: {
        Info: {
            title: 'Usage above 1 million calls is estimated',
            description: 'Counts past that come from a 10% sample.',
        },
        Warning: {
            title: 'Usage data is 2 hours behind',
            description: 'New calls show up here once processing catches up.',
        },
        Success: {
            title: 'Usage data is up to date',
            description: 'It includes calls from the last minute.',
        },
        Error: {
            title: "Couldn't load usage data",
            description: 'Refresh the page. If it keeps happening, contact support.',
            action: 'Refresh',
        },
        Neutral: {
            title: 'No usage yet',
            description: 'Calls show up here once your app checks this flag.',
        },
    },
}
const FULL_PAGE_TABS = ['Overview', 'Usage', 'Variants', 'Projects'].map((label) => ({
    key: label.toLowerCase(),
    label,
}))

interface FullPageArgs {
    productCallout: CalloutChoice
    pageCallout: CalloutChoice
    tabCallout: CalloutChoice
    dismissible: boolean
}

// One entry per slot, in the order the docs number them. Each slot's box covers every element its selectors match.
const ANATOMY_SLOTS: string[][] = [
    ['[data-anatomy="product-callout"]'],
    ['[data-attr="scene-title-breadcrumb-back"]', '[data-attr="scene-crumb-menu"]', '[data-attr="scene-name"]'],
    ['header [role="menubar"]'],
    ['[data-attr="scene-title-settings"]', '[data-anatomy="page-primary"]'],
    ['[data-attr="scene-page-descriptor-edit"]', '[data-attr="scene-page-descriptor"]'],
    ['[data-anatomy="page-callout"]'],
    ['[data-scene-row2] [role="tablist"]'],
    ['[data-row2-actions]'],
    ['[data-anatomy="tab-callout"]'],
    ['[data-anatomy="body"]'],
]

interface AnatomyBox {
    left: number
    top: number
    width: number
    height: number
}

/**
 * Draws a numbered box over each slot of the page around it. Docs only: it measures the rendered page, because the
 * header has no slot wrappers of its own to outline.
 */
function AnatomyOverlay(): JSX.Element {
    const layer = useRef<HTMLDivElement | null>(null)
    const [boxes, setBoxes] = useState<(AnatomyBox | null)[]>([])

    useLayoutEffect(() => {
        const page = layer.current?.parentElement
        if (!page) {
            return
        }
        // Product and page callouts bleed past the page to the scene's edges, where their boxes and badges would clip.
        const scene = page.closest('main') ?? page
        const measure = (): void => {
            const origin = page.getBoundingClientRect()
            const bounds = scene.getBoundingClientRect()
            setBoxes(
                ANATOMY_SLOTS.map((selectors) => {
                    const rects = selectors
                        .flatMap((selector) => [...page.querySelectorAll(selector)])
                        .map((element) => element.getBoundingClientRect())
                        .filter((rect) => rect.width > 0 && rect.height > 0)
                    if (!rects.length) {
                        return null
                    }
                    // 3px of room on each side keeps the box's border off the slot's own edges. The 12px margin
                    // inside the scene leaves room for the badge, which hangs off the box's top start corner.
                    const left = Math.max(Math.min(...rects.map((rect) => rect.left)), bounds.left + 12 + 3)
                    const top = Math.max(Math.min(...rects.map((rect) => rect.top)), bounds.top + 12 + 3)
                    const right = Math.min(Math.max(...rects.map((rect) => rect.right)), bounds.right - 4 - 3)
                    const bottom = Math.max(...rects.map((rect) => rect.bottom))
                    return {
                        left: left - origin.left - 3,
                        top: top - origin.top - 3,
                        width: right - left + 6,
                        height: bottom - top + 6,
                    }
                })
            )
        }
        measure()
        void document.fonts?.ready.then(measure)
        const observer = new ResizeObserver(measure)
        observer.observe(page)
        return () => observer.disconnect()
    }, [])

    return (
        // z-40 puts the boxes above the sticky header row, which is z-30.
        <div ref={layer} aria-hidden className="pointer-events-none absolute inset-0 z-40">
            {boxes.map(
                (box, index) =>
                    box && (
                        <div
                            key={index}
                            data-anatomy-box
                            className="absolute rounded-md border-2 border-[var(--data-color-4)] bg-[color-mix(in_srgb,var(--data-color-4)_8%,transparent)]"
                            style={box}
                        >
                            <span className="absolute -start-2.5 -top-2.5 flex size-5 items-center justify-center rounded-full bg-[var(--data-color-4)] text-xs font-semibold text-white">
                                {index + 1}
                            </span>
                        </div>
                    )
            )}
        </div>
    )
}

/** A made-up flag page in the real app frame. The tab callout is about Usage, so it shows only on that tab. */
function FullPageWithCallouts({
    productCallout,
    pageCallout,
    tabCallout,
    dismissible,
    anatomy,
}: FullPageArgs & { anatomy?: boolean }): JSX.Element {
    const [name, setName] = useState('new-onboarding-flow')
    const [description, setDescription] = useState(PLAYGROUND_DESCRIPTIONS.Short)
    const [tab, setTab] = useState('usage')
    const [dismissed, setDismissed] = useState<CalloutScope[]>([])
    const callout = (scope: CalloutScope, choice: CalloutChoice): ReactNode => {
        if (choice === 'Off' || dismissed.includes(scope)) {
            return null
        }
        return (
            <ScopedCallout
                copy={{ tone: CALLOUT_TONES[choice], ...FULL_PAGE_CALLOUTS[scope][choice] }}
                strip={scope !== 'Tab'}
                dismissible={dismissible}
                onDismiss={() => setDismissed([...dismissed, scope])}
                anatomySlot={`${scope.toLowerCase()}-callout`}
            />
        )
    }
    const pageCalloutElement = callout('Page', pageCallout)
    const tabLabel = FULL_PAGE_TABS.find((candidate) => candidate.key === tab)?.label

    return (
        <Navigation sceneConfig={null}>
            <SceneContentContext.Provider value={{ productKey: ProductKey.FEATURE_FLAGS }}>
                <SceneMenuBarSlotProvider>
                    <div className="relative flex flex-col gap-y-4 pb-4">
                        {anatomy && <AnatomyOverlay />}
                        {callout('Product', productCallout)}
                        <SceneMenuBar>
                            {(['File', 'Edit', 'View'] as const).map((label) => (
                                <SceneMenuBarMenu key={label} label={label}>
                                    {menuItems(VARIATIONS.flag.menus[label] ?? [])}
                                </SceneMenuBarMenu>
                            ))}
                        </SceneMenuBar>
                        <SceneTitleSection
                            name={name}
                            description={description}
                            onDescriptionChange={setDescription}
                            markdown
                            resourceType={{ type: 'feature_flag' }}
                            forceBackTo={{ key: 'parent', name: 'Feature flags', path: urls.featureFlags() }}
                            canEdit
                            onNameChange={setName}
                            actions={
                                <Button variant="primary" data-anatomy="page-primary">
                                    Edit
                                </Button>
                            }
                            subheader={
                                <>
                                    {pageCalloutElement}
                                    <QuillSceneSubheader
                                        tabs={FULL_PAGE_TABS}
                                        activeKey={tab}
                                        onChange={setTab}
                                        actions={
                                            <>
                                                <Button variant="outline" size="sm">
                                                    Share
                                                </Button>
                                                <Button variant="outline" size="sm">
                                                    Add to dashboard
                                                </Button>
                                            </>
                                        }
                                    />
                                </>
                            }
                        />
                        {tab === 'usage' && callout('Tab', tabCallout)}
                        <div className="grid gap-4 @3xl/main-content:grid-cols-3" aria-hidden data-anatomy="body">
                            <Card className="@3xl/main-content:col-span-2">
                                <CardHeader>
                                    <CardTitle>{tabLabel}</CardTitle>
                                    <CardDescription>Last 30 days</CardDescription>
                                </CardHeader>
                                <CardContent>
                                    <Skeleton className="h-56 w-full" />
                                </CardContent>
                            </Card>
                            <Card>
                                <CardHeader>
                                    <CardTitle>Details</CardTitle>
                                </CardHeader>
                                <CardContent className="flex flex-col gap-3">
                                    <Skeleton className="h-4 w-3/4" />
                                    <Skeleton className="h-4 w-1/2" />
                                    <Skeleton className="h-4 w-2/3" />
                                    <Skeleton className="h-4 w-1/3" />
                                </CardContent>
                            </Card>
                            <Card className="@3xl/main-content:col-span-3">
                                <CardContent className="flex flex-col gap-3">
                                    <Skeleton className="h-6 w-full" />
                                    <Skeleton className="h-6 w-full" />
                                    <Skeleton className="h-6 w-full" />
                                </CardContent>
                            </Card>
                        </div>
                    </div>
                </SceneMenuBarSlotProvider>
            </SceneContentContext.Provider>
        </Navigation>
    )
}

const shellMocks = mswDecorator({
    post: { '/api/projects/:team_id/file_system/home_folder/': { id: 'home-folder', path: 'Home' } },
})

const DEFAULT_CALLOUTS: FullPageArgs = {
    productCallout: 'Warning',
    pageCallout: 'Info',
    tabCallout: 'Error',
    dismissible: true,
}

/** Every slot on one page, numbered as in the docs above: a flag page with a callout at each level. */
export const Anatomy: Story = {
    render: () => <FullPageWithCallouts {...DEFAULT_CALLOUTS} anatomy />,
    parameters: {
        pageUrl: urls.featureFlags(),
        testOptions: { waitForSelector: '[data-anatomy-box]' },
    },
    decorators: [shellMocks, withSidebar(true)],
}

/**
 * Every part of the header behind a control. The page resets when the page type, name, description or tab count
 * changes, so an edit made in the canvas goes away then.
 */
export const Playground: StoryObj<PlaygroundArgs> = {
    render: (args) => <HeaderPlayground key={`${args.page}-${args.name}-${args.description}-${args.tabs}`} {...args} />,
    parameters: { testOptions: { snapshotBrowsers: [] } },
    args: {
        width: 1100,
        page: 'Object',
        name: 'new-onboarding-flow',
        canEdit: true,
        description: 'Short',
        menus: true,
        newThing: true,
        primary: 'Edit',
        tabs: 4,
        tabDescription: '',
        tabActions: 2,
        values: false,
        callouts: 'None',
    },
    argTypes: {
        width: {
            name: 'Scene width (px)',
            control: { type: 'range', min: 360, max: 1600, step: 10 },
            description:
                'Row 1 folds when its content runs out of room, not at fixed widths. Below 672 the header stops sticking.',
        },
        page: {
            name: 'Page',
            control: 'inline-radio',
            options: ['Object', 'Product page'],
            description: 'An object has a parent crumb, a name and a description. A product page has neither.',
        },
        name: { name: 'Name', control: 'text', if: { arg: 'page', eq: 'Object' } },
        canEdit: { name: 'Can edit', control: 'boolean', description: 'Rename and edit the description in place.' },
        description: {
            name: 'Description',
            control: 'select',
            options: Object.keys(PLAYGROUND_DESCRIPTIONS),
            if: { arg: 'page', eq: 'Object' },
        },
        menus: { name: 'Menus', control: 'boolean' },
        newThing: {
            name: 'New flag button',
            control: 'boolean',
            if: { arg: 'page', eq: 'Product page' },
            description: 'List pages only. A detail page leaves it to the list.',
        },
        primary: {
            name: 'Primary',
            control: 'select',
            options: ['None', 'Edit', 'Add', 'Resolve', 'New flag'],
        },
        tabs: { name: 'Tabs', control: { type: 'range', min: 0, max: 10, step: 1 } },
        tabDescription: {
            name: 'Tab descriptor',
            control: 'text',
            description: 'Shown under row 2 for the selected tab.',
            if: { arg: 'tabs', truthy: true },
        },
        tabActions: { name: 'Tab actions', control: { type: 'range', min: 0, max: 4, step: 1 } },
        values: { name: 'Values in row 2', control: 'boolean' },
        callouts: {
            name: 'Callouts',
            control: 'inline-radio',
            options: Object.keys(PLAYGROUND_CALLOUT_SETS),
            description:
                'A product callout sits above the header, a page callout between the rows, and a tab callout in the body.',
        },
    },
}

/** A list page: tabs in row 2, and New insight as the page primary. */
export const InsightsList: Story = {
    name: 'Insights list',
    render: () => <App />,
    parameters: { pageUrl: urls.savedInsights() },
    decorators: [insightsListMocks, withSidebar(true)],
}

/** No tabs, so row 2 holds the page's actions. The caret after the name switches to another dashboard. */
export const Dashboard: Story = {
    render: () => <App />,
    // The tiles' charts are not what this story shows, and their paint did not settle in CI.
    parameters: { pageUrl: urls.dashboard(dashboard.id), testOptions: { skipCanvasDraw: true } },
    decorators: [dashboardMocks, withSidebar(true)],
}

/** A detail page: Edit as the page primary, with no New insight beside it, and the insight's actions in row 2. */
export const Insight: Story = {
    render: createInsightStory(weeklySignups),
    decorators: [insightSceneMswDecorator, withSidebar(true)],
}

/**
 * The sidebar crumb: hover it to peek the sidebar, click to dock it, Escape to close a peek. Below a 992px window it
 * opens the sidebar as a drawer over the page instead.
 */
export const InsightSidebarHidden: Story = {
    name: 'Insight, sidebar hidden',
    render: createInsightStory(weeklySignups),
    decorators: [insightSceneMswDecorator, withSidebar(false)],
}

/** Eight tabs that scroll behind arrow buttons, and tab actions that change with the selected tab. */
export const FlagManyTabs: Story = {
    name: 'Flag with many tabs',
    ...widthArg,
    render: ({ width }) => <VariationPage key={width} variation={VARIATIONS.flag} width={WIDTHS[width]} />,
}

/** The object's values before a divider in row 2, a lifecycle step as the primary, and a long name capped at 240px. */
export const IssueWithValues: Story = {
    name: 'Issue with values',
    ...widthArg,
    render: ({ width }) => <VariationPage key={width} variation={VARIATIONS.issue} width={WIDTHS[width]} />,
}

/** The least a page can have: no menus, no row 2, and one primary. */
export const SurveysMinimal: Story = {
    name: 'Surveys list, minimal',
    ...widthArg,
    render: ({ width }) => <VariationPage key={width} variation={VARIATIONS.surveys} width={WIDTHS[width]} />,
}

/**
 * Every menu opens with a search across all of the page's menus. Results group by menu, the open menu first, and a
 * nested item shows its path. The folded Menu of a narrow scene searches the same way.
 */
export const MenuSearch: Story = {
    name: 'Menu search',
    render: () => <VariationPage variation={VARIATIONS.flag} />,
    play: async ({ canvasElement }) => {
        const page = within(canvasElement.ownerDocument.body)
        await userEvent.click(await page.findByRole('menuitem', { name: 'File' }))
        await userEvent.type(await page.findByLabelText('Search all menus'), 're')
        await page.findByRole('menuitem', { name: 'View recordings' })
    },
}

/**
 * A callout at each level: the product's above the header, the page's between the rows, and the tab's in its body.
 * Each control turns its callout off or picks its kind. Dismissed callouts come back when a callout control changes.
 */
export const Callouts: StoryObj<FullPageArgs> = {
    render: (args) => (
        <FullPageWithCallouts key={`${args.productCallout}-${args.pageCallout}-${args.tabCallout}`} {...args} />
    ),
    // The Anatomy story snapshots this page with its default callouts.
    parameters: { pageUrl: urls.featureFlags(), testOptions: { snapshotBrowsers: [] } },
    decorators: [shellMocks, withSidebar(true)],
    args: DEFAULT_CALLOUTS,
    argTypes: {
        productCallout: {
            name: 'Product callout',
            control: 'inline-radio',
            options: CALLOUT_CHOICES,
            description: 'About the whole product. Sits above the header.',
        },
        pageCallout: {
            name: 'Page callout',
            control: 'inline-radio',
            options: CALLOUT_CHOICES,
            description: 'About this flag. Sits between row 1 and row 2.',
        },
        tabCallout: {
            name: 'Tab callout',
            control: 'inline-radio',
            options: CALLOUT_CHOICES,
            description: 'About the Usage tab. Sits at the top of its body, so it shows only on that tab.',
        },
        dismissible: { name: 'Dismiss buttons', control: 'boolean' },
    },
}
