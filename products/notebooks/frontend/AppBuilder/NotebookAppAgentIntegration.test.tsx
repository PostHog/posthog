import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import api, { ApiError } from 'lib/api'
import * as aiPrompt from 'lib/utils/openAiPrompt'
import * as retryImportModule from 'lib/utils/retryImport'
import { notebookTestTemplate } from 'scenes/notebooks/Notebook/__mocks__/notebook-template-for-snapshot'
import { buildMarkdownNotebookContent } from 'scenes/notebooks/Notebook/markdownNotebookV2'
import { notebookLogic } from 'scenes/notebooks/Notebook/notebookLogic'
import { urls } from 'scenes/urls'

import { aiPromptLogic } from '~/layout/ai/aiPromptLogic'
import { attachedContextLogic } from '~/layout/ai/attachedContextLogic'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { foregroundStreamLogic, toolStreamEventsLogic } from 'products/posthog_ai/frontend/api/logics'
import type { ToolStreamEvent } from 'products/posthog_ai/frontend/api/types'

import * as widgetApi from '../generated/api'
import { improveNotebookCanvas } from './improveNotebookCanvas'
import { NotebookAppAgentIntegration } from './NotebookAppAgentIntegration'
import { emptyAppLayout } from './notebookAppLayout'
import { getOrCreateAppDraft, notebookAppLogic } from './notebookAppLogic'
import { notebookAppWidgetLogic } from './notebookAppWidgetLogic'
import { NotebookCanvasPrompt } from './NotebookCanvasPrompt'

const shortId = 'app-test'

describe('app builder AI updates', () => {
    let logic: ReturnType<typeof notebookAppLogic.build>
    let saved = {
        ...notebookTestTemplate('Test notebook', []),
        short_id: shortId,
        content: buildMarkdownNotebookContent('A notebook'),
        app_revision: 1,
        app_draft: { ...emptyAppLayout(), title: 'Original app' },
    }

    beforeEach(() => {
        initKeaTests()
        saved = {
            ...saved,
            content: buildMarkdownNotebookContent('A notebook'),
            app_revision: 1,
            app_draft: { ...emptyAppLayout(), title: 'Original app' },
        }
        useMocks({
            get: {
                '/api/projects/:team_id/notebooks/app-test': () => [200, saved],
                '/api/projects/:team_id/notebooks/app-test/collab/stream': () => [503, {}],
            },
        })
        logic = notebookAppLogic({ shortId })
        logic.mount()
    })

    afterEach(() => {
        cleanup()
        logic.unmount()
        jest.restoreAllMocks()
    })

    it('opens the winning draft if an agent creates it while the builder is opening', async () => {
        await waitFor(() => expect(logic.values.layout.title).toBe('Original app'))
        const existing = logic.values.savedNotebook!
        const empty = { ...existing, app_draft: null, app_published: null, app_revision: 0 }
        const read = jest.spyOn(widgetApi, 'notebooksRetrieve')
        const save = jest.spyOn(widgetApi, 'notebooksPartialUpdate')
        try {
            read.mockResolvedValueOnce(empty).mockResolvedValueOnce(existing)
            save.mockRejectedValueOnce(new ApiError('App revision changed', 409))
            await expect(getOrCreateAppDraft('1', shortId, true)).resolves.toEqual(existing)
            expect(save).toHaveBeenCalledTimes(1)
            expect(save).toHaveBeenCalledWith('1', shortId, {
                app_revision: 0,
                app_draft: {
                    ...emptyAppLayout(),
                    presentation: 'canvas',
                    full_width: true,
                    blocks: [
                        {
                            id: expect.any(String),
                            kind: 'widget',
                            tab_id: 'overview',
                            title: '',
                            width: 12,
                            node_id: expect.stringMatching(/^app-widget-/),
                            display: 'output',
                            canvas_exports: [],
                        },
                    ],
                },
            })
            read.mockResolvedValueOnce(empty)
            await expect(getOrCreateAppDraft('1', shortId, false)).resolves.toEqual(empty)
            expect(save).toHaveBeenCalledTimes(1)
        } finally {
            read.mockRestore()
            save.mockRestore()
        }
    })

    it('retains the requested edit until its composer acknowledges receipt', async () => {
        const messages: { prompt: string; model?: string; autoSubmit?: boolean }[] = []
        let requestId = ''
        const unmountContext = attachedContextLogic.mount()
        attachedContextLogic.actions.registerContext('notebook-test', [{ type: 'notebook', key: shortId }])
        jest.spyOn(aiPrompt, 'openAiPrompt')
            .mockResolvedValueOnce(false)
            .mockImplementation(async (prompt, options) => {
                if (options?.target === 'sidepanel') {
                    requestId = options.requestId!
                    messages.push({ prompt, model: options.model, autoSubmit: options.autoSubmit })
                }
                return true
            })
        render(
            <NotebookCanvasPrompt
                shortId={shortId}
                hasApp
                openAgent={jest.fn()}
                improveWidget={async () => {
                    throw new Error('The primary prompt must reach the notebook agent')
                }}
            />
        )
        const field = screen.getByRole<HTMLTextAreaElement>('textbox')
        fireEvent.change(field, { target: { value: 'Compare signups by channel' } })
        const send = screen.getByRole<HTMLButtonElement>('button', { name: 'Update app with AI' })
        fireEvent.click(send)
        await waitFor(() => expect(send.disabled).toBe(false))
        expect(field.value).toBe('Compare signups by channel')
        fireEvent.click(send)
        await waitFor(() => expect(messages).toHaveLength(1))
        expect(field.value).toBe('Compare signups by channel')
        act(() => aiPromptLogic.actions.acknowledgePrompt(requestId))
        expect(field.value).toBe('Compare signups by channel')
        expect(send.disabled).toBe(false)
        fireEvent.click(send)
        await waitFor(() => expect(messages).toHaveLength(2))
        act(() => aiPromptLogic.actions.acknowledgePrompt('unrelated-request', true))
        expect(field.value).toBe('Compare signups by channel')
        act(() => aiPromptLogic.actions.acknowledgePrompt(requestId, true))
        expect(field.value).toBe('')
        expect(messages).toEqual([
            {
                prompt: 'Compare signups by channel',
                model: 'claude-opus-5-5',
                autoSubmit: true,
            },
            {
                prompt: 'Compare signups by channel',
                model: 'claude-opus-5-5',
                autoSubmit: true,
            },
        ])
        unmountContext()
    })

    it('keeps the request when its notebook was dismissed from AI context', async () => {
        const unmountContext = attachedContextLogic.mount()
        attachedContextLogic.actions.registerContext('notebook-test', [
            { type: 'notebook', key: shortId, dismissGroup: 'notebook-test' },
        ])
        attachedContextLogic.actions.dismissContext(`notebook:${shortId}`, 'notebook-test')
        render(<NotebookCanvasPrompt shortId={shortId} hasApp openAgent={() => {}} />)
        const field = screen.getByRole<HTMLTextAreaElement>('textbox')
        fireEvent.change(field, { target: { value: 'Compare signups by channel' } })
        fireEvent.click(screen.getByRole('button', { name: 'Update app with AI' }))
        expect(await screen.findByText('Attach this notebook in PostHog AI before building the app.')).toBeVisible()
        expect(field.value).toBe('Compare signups by channel')
        unmountContext()
    })

    it.each(['revision', 'saving'] as const)('cancels a delayed handoff when the %s changes', async (change) => {
        const unmountContext = attachedContextLogic.mount()
        const unmountHandoff = aiPromptLogic.mount()
        attachedContextLogic.actions.registerContext('notebook-test', [{ type: 'notebook', key: shortId }])
        const originalImport = retryImportModule.retryImport
        let releaseChunk = (): void => {}
        const chunk = new Promise<void>((resolve) => {
            releaseChunk = resolve
        })
        jest.spyOn(retryImportModule, 'retryImport').mockImplementation(async (factory) => {
            await chunk
            return originalImport(factory)
        })
        const prompt = (changed: boolean): JSX.Element => (
            <NotebookCanvasPrompt
                shortId={shortId}
                hasApp
                openAgent={() => {}}
                requestRevision={changed && change === 'revision' ? '2' : '1'}
                disabledReason={changed && change === 'saving' ? 'Save the draft first.' : undefined}
            />
        )
        const { rerender } = render(prompt(false))
        const field = screen.getByRole<HTMLTextAreaElement>('textbox')
        fireEvent.change(field, { target: { value: 'Compare signups by channel' } })
        fireEvent.click(screen.getByRole('button', { name: 'Update app with AI' }))
        rerender(prompt(true))
        await act(async () => releaseChunk())
        expect(await screen.findByText("Couldn't open PostHog AI. Try again.")).toBeVisible()
        expect(field.value).toBe('Compare signups by channel')
        expect(aiPromptLogic.values.pendingPrompts.sidepanel).toBeNull()
        unmountHandoff()
        unmountContext()
    })

    it.each([
        { exports: [], version: 'original-version' },
        { exports: [{ slot: 'visits', source_node_id: 'summary' }], version: 'original-version' },
        { exports: [], version: null },
    ])('generates the app using its current version and selected dataframes: %j', async ({ exports, version }) => {
        let currentVersion = version
        useMocks({
            get: {
                '/api/projects/:team_id/notebooks/app-test/widgets/view/status': () => [
                    200,
                    { current_version_id: currentVersion, active_job: null },
                ],
            },
        })
        const generate = jest.spyOn(widgetApi, 'notebooksWidgetGenerate').mockRejectedValue(new Error('Retry edit'))
        const openAgent = jest.fn()
        const markdown =
            '<SQLV2 nodeId="summary" returnVariable="visits" />\n\n<SQLV2 nodeId="private" returnVariable="details" />'
        const promptEditor = (requestRevision: string): JSX.Element => (
            <NotebookCanvasPrompt
                hasApp
                requestRevision={requestRevision}
                openAgent={openAgent}
                improveWidget={(prompt, id) =>
                    improveNotebookCanvas(
                        1,
                        shortId,
                        { id: 'app', tab_id: 'main', kind: 'widget', node_id: 'view', canvas_exports: exports },
                        markdown,
                        prompt,
                        id
                    )
                }
            />
        )
        const { rerender } = render(promptEditor('original'))
        const field = screen.getByRole<HTMLTextAreaElement>('textbox')
        fireEvent.change(field, { target: { value: 'Change the heading' } })
        const submit = screen.getByText('Change design only')
        fireEvent.click(submit)
        await screen.findByText('Retry edit')
        expect(field.value).toBe('Change the heading')
        currentVersion = 'completed-version'
        fireEvent.click(submit)
        await waitFor(() => expect(generate).toHaveBeenCalledTimes(2))
        expect(generate.mock.calls[0]).toEqual([
            '1',
            shortId,
            'view',
            {
                prompt: 'Change the heading',
                generation_operation: version ? 'improve' : 'initial',
                expected_current_version_id: version ?? undefined,
                model: 'claude-opus-5-5',
                dataframes: exports.map((item) => item.slot),
                generation_id: expect.any(String),
            },
        ])
        expect(generate.mock.calls[1]).toEqual(generate.mock.calls[0])
        expect(openAgent).not.toHaveBeenCalled()
        rerender(promptEditor('saved'))
        expect(field.value).toBe('Change the heading')
        fireEvent.click(submit)
        await waitFor(() => expect(generate).toHaveBeenCalledTimes(3))
        expect(generate.mock.calls[2][3].generation_id).not.toBe(generate.mock.calls[0][3].generation_id)
        expect(generate.mock.calls[2][3].expected_current_version_id).toBe('completed-version')
    })

    it('retains the last preview and retries a failed background status request', async () => {
        let response = { current_version_id: 'first', artifact_url: 'https://example.com/first.html', active_job: null }
        let fail = false
        useMocks({
            get: {
                '/api/projects/:team_id/notebooks/app-test/widgets/view/status': () =>
                    fail ? [503, { detail: 'Temporary failure' }] : [200, response],
            },
        })
        const widget = notebookAppWidgetLogic({ project: '1', shortId, nodeId: 'view' })
        widget.mount()
        try {
            await expectLogic(widget).toDispatchActions(['loadStatusSuccess'])
            fail = true
            await expectLogic(widget, () => widget.actions.loadStatus())
                .toDispatchActions(['loadStatusFailure'])
                .toMatchValues({ error: null, status: response })
            fail = false
            response = { ...response, current_version_id: 'second', artifact_url: 'https://example.com/second.html' }
            await waitFor(() => expect(widget.values.status?.current_version_id).toBe('second'), { timeout: 6000 })
            expect(widget.values.error).toBeNull()
        } finally {
            widget.unmount()
        }
    }, 10_000)

    it.each(['notebook', 'source', 'app', 'another-notebook'])(
        'keeps unsaved edits when canceling navigation to %s',
        async (target) => {
            await waitFor(() => expect(logic.values.layout.title).toBe('Original app'))
            router.actions.replace(urls.notebook(shortId), { view: 'builder' })
            const builderPath = router.values.location.pathname
            logic.actions.changeLayout({ ...logic.values.layout, title: 'Unsaved app' })
            jest.spyOn(window, 'confirm').mockReturnValue(false)
            const pathname = target === 'another-notebook' ? builderPath.replace(shortId, 'other') : builderPath
            router.actions.push(
                pathname,
                target === 'app' ? { view: 'app' } : {},
                target === 'source' ? { node: 'cell-1' } : {}
            )
            expect(router.values.location.pathname).toBe(builderPath)
            expect(router.values.searchParams.view).toBe('builder')
            expect(logic.values.layout.title).toBe('Unsaved app')
            jest.spyOn(window, 'confirm').mockReturnValue(true)
            router.actions.push(pathname, target === 'app' ? { view: 'app' } : {})
            expect(router.values.location.pathname).toBe(
                target === 'another-notebook' ? builderPath.replace(shortId, 'other') : builderPath
            )
            expect(router.values.searchParams.view).toBe(target === 'app' ? 'app' : undefined)
        }
    )

    it.each([
        { tool: 'notebooks-add-cell', input: { notebook_id: shortId }, expected: 'AI source' },
        { tool: 'notebooks-run', input: { notebook_id: shortId }, overlap: true, expected: 'AI source' },
        { tool: 'notebooks-run', input: { notebook_id: shortId }, followUp: true, expected: 'AI source' },
        { tool: 'notebooks-widget-status', input: { short_id: shortId }, expected: 'AI source' },
        { tool: 'notebooks-run', input: { notebook_id: 'another-notebook' }, expected: 'A notebook' },
    ])('applies source updates at turn end: %j', async ({ tool, input, followUp, overlap, expected }) => {
        const source = notebookLogic({ shortId })
        source.actions.loadNotebook()
        await waitFor(() => expect(source.values.markdownEditorValue).toBe('A notebook'))
        render(<NotebookAppAgentIntegration shortId={shortId} />)
        act(() => {
            foregroundStreamLogic.actions.setForegroundStream('source-run', 'test')
            toolStreamEventsLogic.actions.claimApplyBackTargets('source-run')
            logic.actions.changeLayout({ ...logic.values.layout, title: 'My unsaved app' })
        })
        let finishPreviousLoad: (() => void) | undefined
        if (overlap) {
            const previousResponse = saved
            jest.spyOn(api.notebooks, 'get').mockImplementationOnce(
                () =>
                    new Promise((resolve) => {
                        finishPreviousLoad = () => resolve(previousResponse)
                    })
            )
            act(() => source.actions.loadNotebook())
            expect(source.values.notebookLoading).toBe(true)
        }
        saved = { ...saved, content: buildMarkdownNotebookContent('AI source') }
        await act(async () => {
            const completion = {
                streamKey: 'source-run',
                toolCallId: 'source-update',
                toolName: tool,
                rawToolName: 'exec',
                phase: 'completed',
                source: 'live',
                invocation: {
                    toolCallId: 'source-update',
                    rawServerName: 'posthog',
                    rawToolName: 'exec',
                    input: { command: `call ${tool} ${JSON.stringify(input)}` },
                    status: 'completed',
                    contentBlocks: [],
                },
            } satisfies ToolStreamEvent
            toolStreamEventsLogic.actions.emitToolEvent(completion)
            if (followUp) {
                toolStreamEventsLogic.actions.emitToolEvent({
                    ...completion,
                    toolName: 'notebooks-widget-status',
                    toolCallId: 'other-widget',
                    invocation: {
                        ...completion.invocation,
                        toolCallId: 'other-widget',
                        input: { command: 'call notebooks-widget-status {"short_id":"another-notebook"}' },
                    },
                })
            }
            expect(source.values.markdownEditorValue).toBe('A notebook')
            toolStreamEventsLogic.actions.emitTurnCompleteEvent({ streamKey: 'source-run' })
            finishPreviousLoad?.()
            await expectLogic(source).toFinishAllListeners()
        })
        await waitFor(() => expect(source.values.markdownEditorValue).toBe(expected))
        expect(logic.values.layout.title).toBe('My unsaved app')
    })

    it.each([
        { target: shortId, dirty: false, expected: 'AI app', pending: false },
        { target: shortId, dirty: true, expected: 'My unsaved app', pending: true },
        { target: 'another-notebook', dirty: false, expected: 'Original app', pending: false },
    ])('applies updates without replacing other work: %j', async ({ target, dirty, expected, pending }) => {
        await waitFor(() => expect(logic.values.layout.title).toBe('Original app'))
        render(<NotebookAppAgentIntegration shortId={shortId} />)
        act(() => {
            foregroundStreamLogic.actions.setForegroundStream('app-run', 'test')
            toolStreamEventsLogic.actions.claimApplyBackTargets('app-run')
            if (dirty) {
                logic.actions.changeLayout({ ...logic.values.layout, title: 'My unsaved app' })
            }
        })
        saved = { ...saved, app_revision: 2, app_draft: { ...saved.app_draft, title: 'AI app' } }
        await act(async () => {
            toolStreamEventsLogic.actions.emitToolEvent({
                streamKey: 'app-run',
                toolCallId: 'app-update',
                toolName: 'notebooks-app-update',
                rawToolName: 'exec',
                phase: 'completed',
                source: 'live',
                invocation: {
                    toolCallId: 'app-update',
                    rawServerName: 'posthog',
                    rawToolName: 'exec',
                    input: { command: `call notebooks-app-update ${JSON.stringify({ short_id: target })}` },
                    status: 'completed',
                    contentBlocks: [],
                },
            } satisfies ToolStreamEvent)
            await expectLogic(logic).toFinishAllListeners()
        })
        expect(logic.values.layout.title).toBe(expected)
        expect(logic.values.agentUpdatePending).toBe(pending)
        expect(logic.values.savedNotebook?.app_revision).toBe(target === shortId && !dirty ? 2 : 1)
    })
})
import '@testing-library/jest-dom'
