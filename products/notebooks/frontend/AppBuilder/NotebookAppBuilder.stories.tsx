import { MOCK_DEFAULT_ORGANIZATION } from 'lib/api.mock'

import { Meta, StoryObj } from '@storybook/react'
import { fireEvent, waitFor, within } from '@testing-library/dom'
import { combineUrl, router } from 'kea-router'

import { FEATURE_FLAGS } from 'lib/constants'
import { App } from 'scenes/App'
import { notebookTestTemplate } from 'scenes/notebooks/Notebook/__mocks__/notebook-template-for-snapshot'
import {
    buildMarkdownNotebookContent,
    getMarkdownNotebookMarkdown,
    serializeMarkdownNotebookComponent,
} from 'scenes/notebooks/Notebook/markdownNotebookV2'
import type { NotebookVariable } from 'scenes/notebooks/Notebook/notebookVariables'
import { urls } from 'scenes/urls'

import { mswDecorator } from '~/mocks/browser'
import { ActorsQuery, type FileSystemEntry, FunnelsQuery, NodeKind } from '~/queries/schema/schema-general'
import { AccessControlLevel } from '~/types'

import { expect, userEvent } from 'storybook/test'

import {
    appBuilderDemoCells,
    appBuilderDemoLayout as layout,
    appBuilderDemoResults,
    appBuilderDemoVariables,
} from './notebookAppBuilderFixtures'
import { newCanvasAppLayout } from './notebookAppLayout'
import { notebookAppLogic } from './notebookAppLogic'

const SHORT_ID = 'app-builder-demo'
const savedChartRun = '00000000-0000-4000-8000-000000000061'
const buildContent = (
    variables: NotebookVariable[],
    published = false
): ReturnType<typeof buildMarkdownNotebookContent> =>
    buildMarkdownNotebookContent(
        [
            '# Product weekly review',
            ...appBuilderDemoCells.map((cell) => {
                const result = appBuilderDemoResults(variables)[cell.nodeId]
                const hasSavedRun = published && cell.nodeId === 'weekly-signups'
                return serializeMarkdownNotebookComponent('SQLV2', {
                    ...cell,
                    ...(hasSavedRun ? { runId: savedChartRun } : {}),
                    result: hasSavedRun
                        ? { ...result, first_page: result.first_page.slice(0, 5), previewOnly: true, has_more: true }
                        : result,
                })
            }),
        ].join('\n\n')
    )
const notebook = {
    ...notebookTestTemplate('Product weekly review', []),
    short_id: SHORT_ID,
    content: buildContent(appBuilderDemoVariables),
    app_revision: 1,
    app_draft: layout,
    app_published: layout,
    variables: appBuilderDemoVariables,
}
let shortcuts: FileSystemEntry[] = []
let failShortcutLoad = false
let runNumber = 0
let results = appBuilderDemoResults(appBuilderDemoVariables)
type NotebookFixture = Omit<typeof notebook, 'app_draft' | 'app_published'> & {
    app_draft: typeof layout | null
    app_published: typeof layout | null
}
let saved = structuredClone(notebook)
let launchNotebook: NotebookFixture | null = null
function currentNotebook(): NotebookFixture {
    return launchNotebook ?? saved
}
let failNextQuery = false
let failNextDraftSave = false

async function demoQueryPlans({ request }: { request: Request }): Promise<[number, unknown]> {
    const { variables } = (await request.json()) as { variables: NotebookVariable[] }
    return [
        200,
        appBuilderDemoCells.map((cell) => ({
            node_id: cell.nodeId,
            query: JSON.stringify({ nodeId: cell.nodeId, variables }),
        })),
    ]
}

const meta: Meta = {
    component: App,
    title: 'Scenes-App/Notebooks/App builder',
    beforeEach: () => {
        shortcuts = []
        failShortcutLoad = false
        saved = structuredClone(notebook)
        launchNotebook = null
        failNextQuery = false
        failNextDraftSave = false
        runNumber = 0
        results = appBuilderDemoResults(appBuilderDemoVariables)
    },
    parameters: {
        layout: 'fullscreen',
        featureFlags: [FEATURE_FLAGS.NOTEBOOK_APP_BUILDER, FEATURE_FLAGS.PHAI_SANDBOX_MODE],
        mockDate: '2026-10-19',
        pageUrl: `${urls.notebook(SHORT_ID)}?view=builder`,
        testOptions: {
            snapshotBrowsers: [],
            viewport: { width: 1800, height: 1200 },
            waitForSelector: '[data-attr="notebook-app-canvas"]',
        },
    },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/file_system_shortcut': () =>
                    failShortcutLoad ? [503, {}] : [200, { count: shortcuts.length, next: null, results: shortcuts }],
                '/api/projects/:team_id/notebooks/kernel/compute_options': {
                    currency: 'USD',
                    presets: [],
                    allowed_cpu_cores: [1],
                    allowed_memory_gb: [2],
                    allowed_idle_timeout_seconds: [3600],
                },
                '/api/projects/:team_id/health_issues/summary': { results: [] },
                '/api/oauth/connected-apps': [],
                '/api/organizations/:id/product_push_campaign/active': () => [204, null],
                '/api/projects/:team_id/notebooks/app-builder-demo': () => [200, currentNotebook()],
                '/api/projects/:team_id/notebooks/app-builder-demo/widgets/:node_id/status': {
                    lifecycle_status: 'awaiting_generation',
                    input_contract: [],
                    input_bindings: {},
                },
                '/api/projects/:team_id/notebooks/app-builder-demo/app_release': () => [
                    200,
                    {
                        revision: 1,
                        published_at: '2026-10-18T12:00:00Z',
                        results_as_of: '2026-10-18T09:00:00Z',
                        title: notebook.title,
                        layout: saved.app_published,
                        markdown: getMarkdownNotebookMarkdown(buildContent(appBuilderDemoVariables, true)),
                        variables: appBuilderDemoVariables,
                        has_previous: false,
                    },
                ],
                [`/api/projects/:team_id/notebooks/app-builder-demo/sql_v2/runs/${savedChartRun}`]: () => {
                    const result = appBuilderDemoResults(appBuilderDemoVariables)['weekly-signups']
                    return [200, { status: 'done', result: { ...result, status: 'ok' }, rows: result.first_page }]
                },
                '/api/projects/:team_id/notebooks/app-builder-demo/collab/stream': () => [503, {}],
                '/api/projects/:team_id/notebooks/app-builder-demo/kernel/status': {
                    backend: null,
                    status: 'stopped',
                    frames: [],
                },
                '/api/projects/:team_id/notebooks/app-builder-demo/sql_v2/runs/:run_id': ({ params }) => [
                    200,
                    {
                        status: 'done',
                        result: results[String(params.run_id).replace(/^\d+-/, '')],
                        error: null,
                    },
                ],
                '/api/projects/:team_id/notebooks/app-builder-demo/runs/:run_id': () => [
                    200,
                    {
                        run_id: String(runNumber),
                        status: 'done',
                        cell_count: appBuilderDemoCells.length,
                        current_index: appBuilderDemoCells.length,
                        cells: appBuilderDemoCells.map((cell) => ({
                            node_id: cell.nodeId,
                            run_id: runNumber + '-' + cell.nodeId,
                            status: 'done',
                            dataframe_name: cell.returnVariable,
                        })),
                    },
                ],
            },
            patch: {
                '/api/projects/:team_id/notebooks/app-builder-demo': async ({ request }) => {
                    const body = (await request.json()) as Partial<typeof notebook>
                    if (failNextDraftSave) {
                        failNextDraftSave = false
                        return [409, { detail: 'The notebook changed. Try saving the draft again.' }]
                    }
                    const fixture = currentNotebook()
                    Object.assign(fixture, body, { app_revision: fixture.app_revision + 1 })
                    return [200, fixture]
                },
            },
            delete: {
                '/api/projects/:team_id/file_system_shortcut/:id': ({ params }) => {
                    shortcuts = shortcuts.filter((entry) => entry.id !== params.id)
                    return [204, null]
                },
            },
            post: {
                '/api/projects/:team_id/file_system_shortcut': async ({ request }) => {
                    const view = {
                        ...((await request.json()) as Pick<FileSystemEntry, 'path' | 'type' | 'href' | 'ref'>),
                        id: crypto.randomUUID(),
                    }
                    shortcuts.push(view)
                    return [201, view]
                },
                '/api/projects/:team_id/notebooks/app-builder-demo/app_preview': () => [
                    200,
                    {
                        has_previous: true,
                        problems: [],
                        results_as_of: '2026-10-18T09:00:00Z',
                        dependencies: [
                            { node_id: 'weekly-signups', dataframe: 'weekly_growth', upstream: [] },
                            { node_id: 'total-signups', dataframe: 'total_signups', upstream: ['weekly_growth'] },
                        ],
                    },
                ],
                '/api/projects/:team_id/notebooks/app-builder-demo/app_queries': demoQueryPlans,
                '/api/projects/:team_id/notebooks/app-builder-demo/app_draft_queries': demoQueryPlans,
                '/api/projects/:team_id/query/HogQLQuery': async ({ request }) => {
                    const body = (await request.json()) as { query: { query: string } }
                    if (!body.query.query.startsWith('{"nodeId":')) {
                        return [200, { results: [] }]
                    }
                    if (failNextQuery) {
                        failNextQuery = false
                        return [400, { detail: 'This query failed.' }]
                    }
                    const { nodeId, variables } = JSON.parse(body.query.query) as {
                        nodeId: string
                        variables: NotebookVariable[]
                    }
                    const result = appBuilderDemoResults(variables)[nodeId]
                    return [200, { columns: result.columns, types: result.types, results: result.first_page }]
                },
                '/api/projects/:team_id/notebooks/app-builder-demo/runs': async ({ request }) => {
                    const body = (await request.json()) as { variables: NotebookVariable[] }
                    Object.assign(currentNotebook(), {
                        variables: body.variables,
                        content: buildContent(body.variables),
                    })
                    results = appBuilderDemoResults(body.variables)
                    runNumber++
                    return [
                        200,
                        { run_id: String(runNumber), cell_count: appBuilderDemoCells.length, starts_sandbox: false },
                    ]
                },
                '/api/projects/:team_id/file_system/home_folder': { id: 'home-folder', path: 'Home' },
                '/api/projects/:team_id/notebooks/app-builder-demo/collab/markdown_save': async ({ request }) => {
                    const body = (await request.json()) as { content: typeof notebook.content }
                    const fixture = currentNotebook()
                    Object.assign(fixture, {
                        content: body.content,
                        version: fixture.version + 1,
                    })
                    return [200, fixture]
                },
            },
        }),
    ],
}
export default meta

type Story = StoryObj

export const Builder: Story = {
    play: async ({ canvasElement }) => {
        const canvas = within(canvasElement)
        await waitFor(() => expect(canvas.getByLabelText('App components')).toBeVisible(), { timeout: 60000 })
        fireEvent.click(canvasElement.querySelector('[data-attr="notebook-app-add-text"]')!)
        await waitFor(() => expect(canvas.getByLabelText('Component text')).toBeVisible())
        fireEvent.change(canvas.getByLabelText('Component text'), {
            target: { value: '## Review notes\n\nAdded in the app builder.' },
        })
        fireEvent.change(canvas.getByRole('slider', { name: 'Width' }), { target: { value: '5' } })
        const height = canvas.getByRole('spinbutton', { name: 'Height' })
        fireEvent.change(height, { target: { value: '240' } })
        fireEvent.blur(height)
        const saveButton = canvasElement.querySelector('[data-attr="notebook-app-save"]')!
        await waitFor(() => expect(saveButton).toBeEnabled())
        fireEvent.click(saveButton)
        await waitFor(() => expect(saved.app_draft.blocks.at(-1)?.text).toContain('Review notes'))
        expect(saved.app_draft.blocks.at(-1)).toMatchObject({ width: 5, height: 240 })
        expect(saved.app_published.blocks).toHaveLength(layout.blocks.length)
    },
}

export const NewAppSettings: Story = {
    parameters: {
        pageUrl: `${urls.notebook(SHORT_ID)}?view=builder&template=choose`,
        testOptions: { waitForSelector: '[aria-label="App title"]' },
    },
    beforeEach: () => {
        launchNotebook = {
            ...structuredClone(notebook),
            content: buildMarkdownNotebookContent(''),
            variables: [],
            app_draft: newCanvasAppLayout(),
            app_published: null,
        }
    },
    play: async ({ canvasElement }) => {
        const canvas = within(canvasElement)
        const body = within(document.body)
        const chooser = within(await body.findByRole('dialog', {}, { timeout: 60000 }))
        await waitFor(() => expect(chooser.getByRole('button', { name: 'Feature launch review' })).toBeVisible())
        await userEvent.click(chooser.getByRole('button', { name: /Blank slate/ }))
        await waitFor(() => expect(body.queryByRole('dialog')).not.toBeInTheDocument())
        expect(router.values.searchParams.template).toBeUndefined()
        expect(await canvas.findByText('Describe your app above to generate its first version.')).toBeVisible()
        expect(canvas.getByRole('textbox', { name: 'Build an app with AI' })).toHaveAttribute(
            'placeholder',
            'Describe the app you want to build…'
        )
        const appType = within(canvas.getByRole('group', { name: 'App type' }))
        await userEvent.click(appType.getByRole('button', { name: 'Notebook grid' }))
        await userEvent.click(within(await body.findByRole('dialog')).getByRole('button', { name: 'Cancel' }))
        expect(canvas.getByText('Describe your app above to generate its first version.')).toBeVisible()
        await userEvent.click(appType.getByRole('button', { name: 'Notebook grid' }))
        await userEvent.click(within(await body.findByRole('dialog')).getByRole('button', { name: 'Switch to grid' }))
        expect(await canvas.findByLabelText('App components')).toBeVisible()
        expect(canvas.getByRole('textbox', { name: 'Ask AI to change this app' })).toHaveAttribute(
            'placeholder',
            'What would you like to change?'
        )
        await userEvent.click(appType.getByRole('button', { name: 'Interactive canvas' }))
        expect(await canvas.findByText('Save the draft to start building your canvas.')).toBeVisible()
        await userEvent.type(canvas.getByRole('textbox', { name: 'Build an app with AI' }), 'Build an example app')
        expect(canvas.getByRole('button', { name: /^Preview$/ })).toHaveAttribute('aria-disabled', 'true')
        await userEvent.click(canvas.getByRole('button', { name: 'More app actions' }))
        await userEvent.click(await body.findByText('App settings', { exact: true }))
        const settings = within(await body.findByRole('dialog'))
        const appLogic = notebookAppLogic({ shortId: SHORT_ID })
        const originalLayout = appLogic.values.layout
        const historyLength = appLogic.values.history.past.length
        await userEvent.clear(settings.getByRole('textbox', { name: 'App title' }))
        await userEvent.type(settings.getByRole('textbox', { name: 'App title' }), 'My first app')
        expect(appLogic.values.layout).toBe(originalLayout)
        expect(appLogic.values.history.past).toHaveLength(historyLength)
        await userEvent.click(settings.getByRole('button', { name: 'Done' }))
        expect(appLogic.values.history.past).toHaveLength(historyLength + 1)
        await userEvent.click(canvas.getByRole('button', { name: 'Save draft' }))
        await waitFor(() => expect(launchNotebook?.app_draft?.title).toBe('My first app'))
        expect(canvas.getByRole('textbox', { name: 'Build an app with AI' })).toHaveValue('Build an example app')
        expect(await canvas.findByText('Describe your app above to generate its first version.')).toBeVisible()
        await userEvent.click(canvas.getByRole('button', { name: 'More app actions' }))
        await userEvent.click(await body.findByText('App settings', { exact: true }))
        expect(within(await body.findByRole('dialog')).getByRole('textbox', { name: 'App title' })).toHaveValue(
            'My first app'
        )
        await userEvent.type(within(body.getByRole('dialog')).getByRole('textbox', { name: 'App title' }), ' canceled')
        await userEvent.keyboard('{Escape}')
        await waitFor(() => expect(body.queryByRole('dialog')).not.toBeInTheDocument())
        expect(appLogic.values.layout.title).toBe('My first app')
        await userEvent.click(canvas.getByRole('button', { name: 'More app actions' }))
        await userEvent.click(await body.findByText('App settings', { exact: true }))
    },
}

export const PublicationReview: Story = {
    play: async ({ canvasElement }) => {
        const canvas = within(canvasElement)
        const review = await canvas.findByRole('button', { name: 'Review and publish' }, { timeout: 60000 })
        await userEvent.click(review)
        await waitFor(() => expect(canvas.getByText('Ready to publish')).toBeVisible())
        await userEvent.click(canvas.getByLabelText('More app actions'))
        const body = within(document.body)
        await waitFor(() => expect(body.getByText('Open notebook')).toBeVisible())
        expect(body.queryByText('Add from template…')).not.toBeInTheDocument()
        await userEvent.keyboard('{Escape}')
        expect(canvas.getByText(/Oldest displayed result ran/)).toBeVisible()
        expect(canvas.getByRole('button', { name: 'Publish release' })).toBeEnabled()
        await userEvent.click(canvas.getByRole('button', { name: 'Restore previous release' }))
        const dialog = await within(document.body).findByRole('dialog')
        await userEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }))
        expect(saved.app_revision).toBe(1)
    },
}

export const DraftViewer: Story = {
    play: async ({ canvasElement }) => {
        const canvas = within(canvasElement)
        await userEvent.click(await canvas.findByRole('button', { name: 'Preview' }, { timeout: 60000 }))
        const builder = within(canvasElement.querySelector('[data-attr="notebook-app-builder"]') as HTMLElement)
        expect(await builder.findByRole('button', { name: /Run every SQL and Python cell/ })).toBeEnabled()
        await userEvent.click(await canvas.findByText('Data dependencies'))
        expect(canvas.getByText('reads weekly_growth')).toBeVisible()
        await userEvent.click(canvas.getByLabelText('Region', { exact: true }))
        await userEvent.click(await within(document.body).findByText('Europe', { exact: true }))
        await waitFor(() => expect(canvas.getByText(/Results updated/)).toBeVisible(), { timeout: 15000 })
        await userEvent.click(canvas.getByRole('button', { name: 'Back to builder' }))
        expect(canvas.getByLabelText('Region', { exact: true })).toHaveTextContent('All regions')
        expect(saved.variables).toEqual(appBuilderDemoVariables)
    },
}

export const Published: Story = {
    beforeEach: () => {
        saved.user_access_level = AccessControlLevel.Viewer
    },
    parameters: { pageUrl: `${urls.notebook(SHORT_ID)}?view=app` },
    play: async ({ canvasElement }) => {
        await waitFor(() => expect(canvasElement.querySelector('[data-attr="notebook-app-builder"]')).not.toBeNull(), {
            timeout: 60000,
        })
        const appElement = canvasElement.querySelector('[data-attr="notebook-app-builder"]') as HTMLElement
        const app = within(appElement)
        const metric = (value: string): Element | undefined =>
            [...appElement.querySelectorAll('.BoldNumber__value')].find((element) => element.textContent === value)
        await waitFor(() => expect(metric('1485')).toBeVisible(), {
            timeout: 60000,
        })
        expect(app.queryByRole('button', { name: 'Run' })).not.toBeInTheDocument()
        expect(app.queryByRole('tab', { name: 'Visualization' })).not.toBeInTheDocument()
        expect(app.queryByRole('tab', { name: 'Results' })).not.toBeInTheDocument()
        expect(app.queryByRole('button', { name: /export/i })).not.toBeInTheDocument()
        expect(appElement.querySelector('.MarkdownNotebook__component-header')).not.toBeInTheDocument()
        fireEvent.click(app.getByLabelText('Region', { exact: true }))
        fireEvent.click(await within(document.body).findByText('Europe', { exact: true }))
        await waitFor(() => expect(metric('594')).toBeVisible(), { timeout: 10000 })
        fireEvent.click(app.getByLabelText('Auto-update results'))
        fireEvent.change(app.getByRole('slider', { name: 'Lookback (weeks)' }), { target: { value: '2' } })
        expect(metric('594')).toBeVisible()
        fireEvent.click(app.getByRole('button', { name: 'Apply filters' }))
        await waitFor(() => expect(metric('222')).toBeVisible(), {
            timeout: 60000,
        })
        await waitFor(() => expect(metric('64.9%')).toBeVisible())
        failNextQuery = true
        fireEvent.change(app.getByRole('slider', { name: 'Lookback (weeks)' }), { target: { value: '3' } })
        fireEvent.click(app.getByRole('button', { name: 'Apply filters' }))
        await app.findByText(/Could not update results/)
        expect(metric('222')).toBeVisible()

        const chart = app.getByRole('img', { name: /chart with 2 data series/i }).parentElement!
        expect(chart.closest('.NotebookAppBuilder__slot')?.getBoundingClientRect().height).toBe(360)
        const { left, top, width, height } = chart.getBoundingClientRect()
        const lastWeek = { clientX: left + width * 0.8, clientY: top + height * 0.5 }
        fireEvent.mouseMove(chart, lastWeek)
        await within(document.body).findByText('Filter the app by this value')
        fireEvent.click(chart, lastWeek)
        await waitFor(() => expect(app.getByLabelText('Starting week')).toHaveTextContent('October 12, 2026'))
        fireEvent.click(app.getByRole('button', { name: 'Apply filters' }))
        await waitFor(() => expect(metric('114')).toBeVisible(), { timeout: 10000 })

        expect(saved.variables).toEqual(appBuilderDemoVariables)
        expect(saved.content).toEqual(notebook.content)
        expect(runNumber).toBe(0)
        await userEvent.click(app.getByRole('button', { name: 'Open Signups in selected period in notebook' }))
        await waitFor(() => expect(canvasElement.querySelector('.MarkdownNotebook')).toBeVisible(), { timeout: 60000 })
        expect(canvasElement.querySelector('[data-attr="notebook-app-builder"]')).not.toBeInTheDocument()
        await waitFor(() =>
            expect(within(document.activeElement as HTMLElement).getByText('1485', { exact: true })).toBeVisible()
        )
    },
}
export const ResultSelection: Story = {
    beforeEach: () => {
        const report = structuredClone(layout)
        const table = report.blocks.find((block) => block.node_id === 'growth-table')!
        table.tab_id = 'overview'
        table.selection = {
            column: 'week',
            variable: 'week',
            tab_id: 'details',
            condition: 'row.signups >= 110 and inputs.include_trials',
            condition_bytecode: [
                '_H',
                1,
                33,
                110,
                32,
                'signups',
                32,
                'row',
                1,
                2,
                14,
                32,
                'include_trials',
                32,
                'inputs',
                1,
                2,
                3,
                2,
            ],
        }
        const chart = report.blocks.find((block) => block.node_id === 'weekly-signups')!
        chart.selection = table.selection
        saved = { ...saved, app_draft: report, app_published: report }
    },
    parameters: { pageUrl: `${urls.notebook(SHORT_ID)}?view=app` },
    play: async ({ canvasElement }) => {
        const canvas = within(canvasElement)
        const chart = (await canvas.findByRole('img', { name: /chart with 2 data series/i }, { timeout: 60000 }))
            .parentElement!
        chart.scrollIntoView({ block: 'center' })
        const point = (): { clientX: number; clientY: number } => {
            const { left, top, width, height } = chart.getBoundingClientRect()
            return { clientX: left + width * 0.8, clientY: top + height * 0.5 }
        }
        await waitFor(() => {
            fireEvent.mouseMove(chart, point())
            expect(within(document.body).getByText('Filter the app by this value')).toBeVisible()
        })
        fireEvent.click(chart, point())
        await waitFor(() =>
            expect(canvas.getByRole('tab', { name: 'Data and methodology' })).toHaveAttribute('aria-selected', 'true')
        )
        await userEvent.click(canvas.getByRole('tab', { name: 'Overview' }))
        const row = await canvas.findByText('2026-10-12', {}, { timeout: 60000 })
        await userEvent.click(row)
        await waitFor(() =>
            expect(canvas.getByRole('tab', { name: 'Data and methodology' })).toHaveAttribute('aria-selected', 'true')
        )
        await userEvent.click(canvas.getByRole('tab', { name: 'Overview' }))
        await waitFor(() => expect(canvas.getByLabelText('Starting week')).toHaveTextContent('October 12, 2026'))
    },
}

export const SharedView: Story = {
    beforeEach: () => {
        saved.user_access_level = AccessControlLevel.Viewer
    },
    parameters: {
        pageUrl: combineUrl(
            urls.notebook(SHORT_ID),
            { view: 'app' },
            {
                appView: { tab: 'details', inputs: { region: 'Europe', weeks: 2 } },
            }
        ).url,
    },
    play: async ({ canvasElement }) => {
        await waitFor(() => expect(canvasElement.querySelector('[data-attr="notebook-app-builder"]')).toBeVisible(), {
            timeout: 60000,
        })
        const app = within(canvasElement.querySelector<HTMLElement>('[data-attr="notebook-app-builder"]')!)
        await waitFor(() =>
            expect(app.getByRole('tab', { name: 'Data and methodology' })).toHaveAttribute('aria-selected', 'true')
        )
        await userEvent.click(app.getByRole('tab', { name: 'Overview' }))
        await waitFor(() => expect(app.getByText('222', { exact: true })).toBeVisible(), { timeout: 60000 })
        expect(app.getByRole('button', { name: 'Copy view link' })).toBeEnabled()
    },
}

export const SavedViews: Story = {
    ...SharedView,
    beforeEach: () => {
        saved.user_access_level = AccessControlLevel.Viewer
        failShortcutLoad = true
    },
    play: async ({ canvasElement }) => {
        const canvas = within(canvasElement)
        await userEvent.click(await canvas.findByRole('tab', { name: 'Overview' }, { timeout: 60000 }))
        await canvas.findByText('222', { exact: true }, { timeout: 60000 })
        await userEvent.click(canvas.getByRole('button', { name: 'Saved views' }))
        const heading = await within(document.body).findByRole('heading', { name: 'Saved views' })
        const modal = within(heading.closest<HTMLElement>('.LemonModal__container')!)
        await modal.findByText('Could not load saved views.')
        expect(modal.queryByText('No saved views for this app yet.')).not.toBeInTheDocument()
        failShortcutLoad = false
        await userEvent.click(modal.getByRole('button', { name: 'Try again' }))
        await modal.findByText('No saved views for this app yet.')
        failShortcutLoad = true
        await userEvent.type(modal.getByLabelText('View name'), 'Europe / biweekly')
        const save = modal.getByRole('button', { name: 'Save view' })
        await waitFor(() => expect(save).toHaveAttribute('aria-disabled', 'false'), { timeout: 10000 })
        await userEvent.click(save)
        const link = await modal.findByRole('link', { name: 'Europe / biweekly' }, { timeout: 10000 })
        expect(shortcuts[0].ref).toBe(SHORT_ID)
        const url = new URL(link.getAttribute('href')!, window.location.origin)
        expect(JSON.parse(new URLSearchParams(url.hash.slice(1)).get('appView')!)).toMatchObject({
            tab: 'overview',
            inputs: { region: 'Europe', weeks: 2 },
        })
        await userEvent.click(modal.getByRole('button', { name: 'Remove Europe / biweekly' }))
        await modal.findByText('No saved views for this app yet.')
    },
}

export const CascadingDropdown: Story = {
    beforeEach: () => {
        const report = structuredClone(layout)
        const week = report.blocks.find((block) => block.variable === 'week')!
        Object.assign(week, {
            input_kind: 'query_select',
            node_id: 'growth-table',
            option_column: 'week',
            title: 'Week from results',
        })
        report.blocks = report.blocks.filter((block) => block.kind !== 'cell' || block.node_id !== 'growth-table')
        saved = { ...saved, app_draft: report, app_published: report }
    },
    parameters: { pageUrl: `${urls.notebook(SHORT_ID)}?view=app` },
    play: async ({ canvasElement }) => {
        const canvas = within(canvasElement)
        await userEvent.click(await canvas.findByLabelText('Week from results', {}, { timeout: 60000 }))
        await userEvent.click(await within(document.body).findByText('2026-10-05'))
        await waitFor(() => expect(canvas.getByLabelText('Week from results')).toHaveTextContent('2026-10-05'))
    },
}

export const DateRange: Story = {
    beforeEach: () => {
        const report = structuredClone(layout)
        const range = report.blocks.find((block) => block.variable === 'week')!
        Object.assign(range, {
            title: 'Reporting period',
            input_kind: 'date_range',
            end_variable: 'end_week',
            width: 6,
        })
        saved = { ...saved, app_draft: report, app_published: report }
    },
    parameters: { pageUrl: `${urls.notebook(SHORT_ID)}?view=app` },
}

export const Notebook: Story = {
    parameters: { pageUrl: urls.notebook(SHORT_ID), testOptions: { waitForSelector: '.MarkdownNotebook' } },
    beforeEach: () => {
        saved.app_draft = { ...layout, tabs: [...layout.tabs, { id: 'notes', title: 'Review notes' }] }
    },
    play: async ({ canvasElement }) => {
        const canvas = within(canvasElement)
        await userEvent.click(await canvas.findByRole('button', { name: 'App builder' }, { timeout: 60000 }))
        const menu = within(document.body)
        await waitFor(() => expect(canvas.getByLabelText('App components')).toBeVisible(), { timeout: 60000 })
        await userEvent.click(canvas.getByText('Review notes', { exact: true }))
        expect(await canvas.findByText('Build your app')).toBeVisible()
        expect(canvas.queryByRole('button', { name: 'Start from a template' })).not.toBeInTheDocument()
        await userEvent.click(canvas.getByLabelText('More app actions'))
        await userEvent.click(await menu.findByText('Add from template…'))
        const dialog = within(await menu.findByRole('dialog'))
        await waitFor(() => expect(dialog.getByRole('heading', { name: 'Choose a template' })).toBeVisible())
        await userEvent.click(dialog.getByRole('button', { name: 'Feature launch review' }))
        expect(dialog.getByText(/Add a Launch review tab and save the whole draft/)).toBeVisible()
        await userEvent.click(dialog.getByRole('button', { name: 'Cancel' }))
        expect(saved.app_revision).toBe(1)
        await userEvent.click(canvas.getByLabelText('More app actions'))
        await userEvent.click(await menu.findByText('Open notebook'))
        await waitFor(() => expect(canvasElement.querySelector('.MarkdownNotebook')).toBeVisible(), { timeout: 60000 })
        expect(canvas.queryByLabelText('App components')).not.toBeInTheDocument()
    },
}
const demoFlag = {
    id: 42,
    key: 'compact-checkout',
    name: 'Compact checkout',
    active: true,
    deleted: false,
    filters: {
        groups: [{ properties: [], rollout_percentage: 100 }],
        multivariate: { variants: [{ key: 'compact', rollout_percentage: 100 }] },
    },
    tags: [],
    experiment_set: [],
    features: [],
    surveys: [],
}
const launchEvents = ['checkout opened', 'order placed']
export const LaunchReview = {
    parameters: { pageUrl: urls.notebooks() },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/notebooks': () => [
                    200,
                    {
                        results: [
                            { ...notebook, id: 'existing-notebook', short_id: 'existing-notebook' },
                            ...(launchNotebook ? [launchNotebook] : []),
                        ],
                        count: launchNotebook ? 2 : 1,
                    },
                ],
                '/api/projects/:team_id/feature_flags': { results: [demoFlag], count: 1 },
                '/api/projects/:team_id/feature_flags/42': demoFlag,
                '/api/projects/:team_id/feature_flags/42/status': {
                    status: 'active',
                    reason: 'The flag was called today.',
                    rollout: {
                        effectively_full_rollout: true,
                        has_targeting_conditions: false,
                        max_rollout_percentage: 100,
                        is_multivariate: true,
                    },
                },
                '/api/projects/:team_id/default_release_conditions': { enabled: false, default_groups: [] },
                '/api/projects/:team_id/session_recordings/:session_id/viewed': { viewed: false, otherViewers: 0 },
                '/api/projects/:team_id/event_definitions': {
                    results: launchEvents.map((name, index) => ({
                        id: index + 1,
                        name,
                        event_type: 'event',
                        properties: [],
                    })),
                    count: 2,
                },
            },
            post: {
                '/api/projects/:team_id/notebooks': async ({ request }) => {
                    if (failNextDraftSave) {
                        failNextDraftSave = false
                        return [503, { detail: 'Could not create the app. Try again.' }]
                    }
                    const body = (await request.json()) as Partial<NotebookFixture>
                    launchNotebook = { ...structuredClone(notebook), ...body, app_published: null }
                    return [201, launchNotebook]
                },
                '/api/projects/:team_id/query/:kind': async ({ request }) => {
                    const { query } = (await request.json()) as { query: ActorsQuery | FunnelsQuery }
                    const source = query.kind === NodeKind.ActorsQuery ? query.source : undefined
                    if (source?.kind === NodeKind.FunnelsActorsQuery) {
                        const matching =
                            source.funnelStep === -2 &&
                            source.includeRecordings &&
                            source.source.series[0].properties?.some(
                                (p) =>
                                    'key' in p &&
                                    p.key === '$feature/compact-checkout' &&
                                    Array.isArray(p.value) &&
                                    p.value[0] === 'compact'
                            )
                        return [
                            200,
                            {
                                columns: ['actor', 'matched_recordings'],
                                results: matching
                                    ? [
                                          [
                                              {
                                                  id: '019abbaa-0000-7000-a000-000000000001',
                                                  distinct_ids: ['example-shopper'],
                                                  is_identified: true,
                                                  properties: { name: 'Example shopper' },
                                              },
                                              [{ session_id: '019abbaa-0000-7000-a000-000000000042', events: [] }],
                                          ],
                                      ]
                                    : [],
                                hasMore: false,
                                limit: 100,
                                offset: 0,
                            },
                        ]
                    }
                    return [
                        200,
                        {
                            results: launchEvents.map((name, order) => ({
                                name,
                                order,
                                type: 'events',
                                count: order ? 60 : 100,
                                people: [],
                            })),
                        },
                    ]
                },
            },
        }),
    ],
    play: async ({ canvasElement }) => {
        const canvas = within(canvasElement)
        const body = within(document.body)
        const buildAppButton = await canvas.findByRole('button', { name: 'Build an app' }, { timeout: 60000 })
        const listPath = router.values.location.pathname
        await userEvent.click(buildAppButton)
        let dialog = within(await body.findByRole('dialog'))
        expect(router.values.location.pathname).toBe(listPath)
        expect(launchNotebook).toBeNull()
        await userEvent.click(dialog.getByRole('button', { name: 'Feature launch review' }))
        await userEvent.click(dialog.getByRole('button', { name: 'Cancel' }))
        expect(launchNotebook).toBeNull()
        expect(router.values.location.pathname).toBe(listPath)
        await userEvent.click(canvas.getByRole('button', { name: 'Build an app' }))
        dialog = within(await body.findByRole('dialog'))
        await waitFor(() => expect(dialog.getByRole('heading', { name: 'Choose a template' })).toBeVisible())
        expect(dialog.queryByRole('button', { name: 'Feature flag' })).not.toBeInTheDocument()
        await userEvent.click(dialog.getByRole('button', { name: 'Feature launch review' }))
        for (const [field, value] of [
            ['Feature flag', demoFlag.key],
            ['Entry event', launchEvents[0]],
            ['Adoption event', launchEvents[1]],
        ]) {
            await userEvent.click(dialog.getByRole('button', { name: field }))
            const option = await body.findByRole('option', { name: (name) => name.includes(value) })
            await userEvent.click(option)
            await waitFor(() => expect(option).not.toBeInTheDocument())
            expect(dialog.getByRole('button', { name: field })).toHaveTextContent(value)
        }
        expect(launchNotebook).toBeNull()
        expect(router.values.location.pathname).toBe(listPath)
        failNextDraftSave = true
        await userEvent.click(dialog.getByRole('button', { name: 'Save to draft' }))
        expect(await dialog.findByText('Could not create the app. Try again.')).toBeVisible()
        expect(dialog.getByRole('button', { name: 'Feature flag' })).toHaveTextContent(demoFlag.key)
        expect(launchNotebook).toBeNull()
        await userEvent.click(dialog.getByRole('button', { name: 'Save to draft' }))
        await waitFor(() => expect(launchNotebook?.app_draft?.blocks).toHaveLength(3))
        expect(launchNotebook?.app_published).toBeNull()
        await waitFor(() => expect(canvas.getByRole('button', { name: 'View drop-off recordings' })).toBeVisible(), {
            timeout: 60000,
        })
    },
} satisfies Story
const aiOff = mswDecorator({
    get: {
        '/api/organizations/@current/': {
            ...MOCK_DEFAULT_ORGANIZATION,
            is_ai_data_processing_approved: false,
            is_ai_data_processing_locked: true,
        },
    },
})

export const AIUnavailableBlankSlate: Story = {
    parameters: { pageUrl: urls.notebooks() },
    decorators: [...(LaunchReview.decorators ?? []), aiOff],
    play: async ({ canvasElement }) => {
        const canvas = within(canvasElement)
        const body = within(document.body)
        await userEvent.click(await canvas.findByRole('button', { name: 'Build an app' }, { timeout: 60000 }))
        const chooser = within(await body.findByRole('dialog'))
        expect(chooser.getByRole('button', { name: 'Feature launch review' })).toBeEnabled()
        await waitFor(() => expect(chooser.getByText('Arrange notebook cells into cards and tabs.')).toBeVisible())
        await userEvent.click(chooser.getByRole('button', { name: /Blank slate/ }))
        expect(await canvas.findByLabelText('App components', {}, { timeout: 60000 })).toBeVisible()
        expect(canvas.queryByRole('region', { name: 'Canvas instructions' })).not.toBeInTheDocument()
        expect(canvas.getByRole('button', { name: 'Interactive canvas' })).toHaveAttribute('aria-disabled', 'true')
        fireEvent.click(canvasElement.querySelector('[data-attr="notebook-app-add-text"]')!)
        fireEvent.change(await canvas.findByLabelText('Component text'), {
            target: { value: '## Team notes\n\nCreated without AI.' },
        })
        await userEvent.click(canvas.getByRole('button', { name: 'Save draft' }))
        await waitFor(() => expect(launchNotebook?.app_draft?.blocks.at(-1)?.text).toContain('Created without AI.'))
        expect(launchNotebook?.app_draft?.presentation ?? 'grid').toBe('grid')
        await userEvent.click(canvas.getByRole('button', { name: /^Preview$/ }))
        expect(await canvas.findByText('Created without AI.')).toBeVisible()
        await waitFor(() =>
            expect(canvas.getByRole('button', { name: 'Publish release' })).not.toHaveAttribute('aria-disabled', 'true')
        )
        await userEvent.click(canvas.getByRole('button', { name: 'Publish release' }))
        await waitFor(() => expect(launchNotebook?.app_published?.blocks.at(-1)?.text).toContain('Created without AI.'))
    },
}

export const AIUnavailableCanvas: Story = {
    decorators: [aiOff],
    parameters: { testOptions: { waitForSelector: '[data-attr="notebook-app-builder"]' } },
    beforeEach: () => {
        launchNotebook = { ...structuredClone(notebook), app_draft: newCanvasAppLayout(), app_published: null }
    },
    play: async ({ canvasElement }) => {
        const canvas = within(canvasElement)
        const original = structuredClone(launchNotebook)
        expect(
            await canvas.findByText(
                'This canvas has no generated version. AI is turned off for this organization.',
                {},
                { timeout: 60000 }
            )
        ).toBeVisible()
        expect(canvas.queryByRole('region', { name: 'Canvas instructions' })).not.toBeInTheDocument()
        expect(launchNotebook).toEqual(original)
        await userEvent.click(canvas.getByRole('button', { name: 'Notebook grid' }))
        const confirmation = within(await within(document.body).findByRole('dialog'))
        await userEvent.click(confirmation.getByRole('button', { name: 'Switch to grid' }))
        expect(await canvas.findByLabelText('App components')).toBeVisible()
        expect(launchNotebook).toEqual(original)
    },
}

export const AIUnavailableTemplate: Story = {
    ...LaunchReview,
    decorators: [...(LaunchReview.decorators ?? []), aiOff],
}

export const FlagDisabled: Story = {
    parameters: { featureFlags: [], testOptions: { waitForSelector: '.MarkdownNotebook' } },
    play: async ({ canvasElement }) => {
        const canvas = within(canvasElement)
        await waitFor(() => expect(canvasElement.querySelector('.MarkdownNotebook')).toBeVisible(), { timeout: 60000 })
        expect(canvasElement.querySelector('[data-attr="notebook-app-builder"]')).not.toBeInTheDocument()
        await userEvent.click(canvas.getByLabelText('Notebook options'))
        await waitFor(() => expect(within(document.body).getByText('Duplicate', { exact: true })).toBeVisible())
        expect(within(document.body).queryByText('App builder')).not.toBeInTheDocument()
        router.actions.push(urls.notebook(SHORT_ID), { view: 'app' })
        await waitFor(() => expect(canvasElement.querySelector('.MarkdownNotebook')).toBeVisible(), { timeout: 60000 })
        expect(canvasElement.querySelector('[data-attr="notebook-app-builder"]')).not.toBeInTheDocument()
    },
}
export const Narrow: Story = {
    beforeEach: () => {
        saved.app_draft.blocks[0].width = 1
    },
    parameters: { testOptions: { viewport: { width: 1000, height: 1200 } } },
    play: async ({ canvasElement }) => {
        const canvas = within(canvasElement)
        const [actions] = await canvas.findAllByRole('button', { name: 'Component actions' }, { timeout: 60000 })
        const card = actions.closest('.NotebookAppBuilder__slot')!.getBoundingClientRect()
        expect(actions.getBoundingClientRect().left).toBeGreaterThanOrEqual(card.left)
        expect(actions.getBoundingClientRect().right).toBeLessThanOrEqual(card.right)
        await userEvent.click(actions)
        await userEvent.click(await within(document.body).findByText('Edit component'))
        expect(canvas.getByRole('slider', { name: 'Width' })).toHaveValue('1')
    },
}
