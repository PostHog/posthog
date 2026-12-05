import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react-native'
import type { ReactElement, ReactNode } from 'react'
import { AppState, Dimensions, Platform, View, type ViewInstance } from 'react-native'

import { setAuthProvider } from '@/api/client'
import { useDemoMode } from '@/demo/demoMode'
import { reportFixture } from '@/model/adapters/testFixtures'
import { ReportDetailsScreen } from './details/ReportDetailsScreen'
import { ReportScreen } from './ReportScreen'

jest.mock('react-native-worklets', () => jest.requireActual('react-native-worklets/src/mock'))
jest.mock('react-native-reanimated', () => ({
    ...jest.requireActual('react-native-reanimated/mock'),
    useReducedMotion: () => true,
}))
jest.mock(
    'react-native-safe-area-context',
    () => jest.requireActual('react-native-safe-area-context/jest/mock').default
)
jest.mock('react-native-keyboard-controller', () => jest.requireActual('react-native-keyboard-controller/jest'))
jest.mock('expo-notifications', () => ({}))
jest.mock('expo-router', () => ({
    useFocusEffect: (callback: () => void) => require('react').useEffect(callback, [callback]),
    useIsFocused: () => mockFocused,
    useRouter: () => ({
        push: mockPush,
        setParams: jest.fn(),
        navigate: mockNavigate,
        canGoBack: () => false,
        replace: jest.fn(),
    }),
}))
jest.mock('@/auth/useProjectScope', () => {
    const scope = { host: 'https://app.example.com', projectId: 2 }
    return { useProjectScope: () => scope }
})
jest.mock('@/lib/analytics', () => ({ track: jest.fn() }))

jest.mock('@/features/ai/aiApproval', () => {
    const signal = new AbortController().signal
    return {
        ...jest.requireActual('@/features/ai/aiApproval'),
        useAiApproval: () => ({ request: async () => true, pending: false, signal }),
    }
})

const mockNavigate = jest.fn()
const mockPush = jest.fn()
const REPORT = reportFixture()
let mockFocused = true
const EXISTING = { uuid: 'existing-user', first_name: 'Existing', last_name: 'Reviewer', email: 'existing@example.com' }
const ADDED = { uuid: 'added-user', first_name: 'Added', last_name: 'Reviewer', email: 'added@example.com' }

describe('ReportScreen', () => {
    const originalPlatform = Platform.OS
    beforeAll(() => {
        Platform.OS = 'android'
    })
    afterAll(() => {
        Platform.OS = originalPlatform
    })
    test.each([
        { width: 951, height: 669, navigation: true },
        { width: 874, height: 402, navigation: false },
    ])('keeps report navigation usable at $width × $height', async ({ width, height, navigation }) => {
        mockNavigate.mockClear()
        useDemoMode.getState().setEnabled(true)
        const previous = Dimensions.get('window')
        Dimensions.set({ window: { ...previous, width, height } })
        const client = new QueryClient({ defaultOptions: { queries: { gcTime: Infinity } } })
        const wrapper = ({ children }: { children: ReactNode }): ReactElement => (
            <QueryClientProvider client={client}>{children}</QueryClientProvider>
        )
        const view = render(<ReportScreen reportId="demo-report-load-time" from="inbox" />, { wrapper })
        try {
            await waitFor(() => expect(screen.getByTestId('report-screen')).toBeTruthy())
            expect(screen.getByTestId('action-chat')).toBeTruthy()
            expect(screen.queryByTestId('inbox-chat')).toBeNull()
            if (navigation) {
                expect(screen.getByTestId('nav-inbox').props.accessibilityState).toEqual({ selected: true })
                fireEvent.press(screen.getByTestId('inbox-nav-home'))
                expect(mockNavigate).toHaveBeenCalledWith('/live')
            } else {
                expect(screen.queryByTestId('inbox-nav-home')).toBeNull()
            }
        } finally {
            view.unmount()
            client.clear()
            Dimensions.set({ window: previous })
            useDemoMode.getState().setEnabled(false)
        }
    })

    test('keeps a verdict note and report instance while the window folds and unfolds', async () => {
        useDemoMode.getState().setEnabled(true)
        const client = new QueryClient({ defaultOptions: { queries: { gcTime: Infinity } } })
        const wrapper = ({ children }: { children: ReactNode }): ReactElement => (
            <QueryClientProvider client={client}>{children}</QueryClientProvider>
        )
        const previous = Dimensions.get('window')
        const measure = jest
            .spyOn(View.prototype as ViewInstance, 'measureInWindow')
            .mockImplementation((callback) => callback(0, 0, 390, 800))
        const view = render(<ReportScreen reportId="demo-report-load-time" from="inbox" />, { wrapper })
        try {
            await waitFor(() => expect(screen.getByTestId('report-screen')).toBeTruthy())
            const report = screen.getByTestId('report-screen')
            fireEvent.press(screen.getByTestId('report-actions-menu-button'))
            fireEvent.press(screen.getByTestId('action-resolve'))
            fireEvent.changeText(screen.getByTestId('resolve-sheet-note'), 'Keep this note while resizing')
            for (const size of [
                { width: 951, height: 669 },
                { width: 466, height: 678 },
                { width: 669, height: 951 },
            ]) {
                act(() => Dimensions.set({ window: { ...previous, ...size } }))
                expect(screen.getByTestId('report-screen', { includeHiddenElements: true })).toBe(report)
                expect(screen.getByTestId('resolve-sheet-note').props.value).toBe('Keep this note while resizing')
            }
        } finally {
            view.unmount()
            measure.mockRestore()
            client.clear()
            Dimensions.set({ window: previous })
            useDemoMode.getState().setEnabled(false)
        }
    })

    test.each(['abbreviated', 'full'] as const)('releases canvases when the %s report loses focus', async (kind) => {
        useDemoMode.getState().setEnabled(true)
        const client = new QueryClient({ defaultOptions: { queries: { gcTime: Infinity } } })
        const wrapper = ({ children }: { children: ReactNode }): ReactElement => (
            <QueryClientProvider client={client}>{children}</QueryClientProvider>
        )
        const reportScreen = (): ReactElement =>
            kind === 'abbreviated' ? (
                <ReportScreen reportId="demo-report-load-time" from="inbox" />
            ) : (
                <ReportDetailsScreen reportId="demo-report-load-time" />
            )
        const view = render(reportScreen(), { wrapper })
        try {
            await waitFor(() => expect(screen.getByTestId('report-chart-load-time-30d-canvas')).toBeTruthy())
            mockFocused = false
            view.rerender(reportScreen())
            expect(screen.queryByTestId('report-chart-load-time-30d-canvas')).toBeNull()
            expect(
                screen.getByTestId('report-chart-load-time-30d-canvas-placeholder', { includeHiddenElements: true })
            ).toBeTruthy()
            expect(screen.queryByTestId('report-observation-chart')).toBeNull()
            mockFocused = true
            view.rerender(reportScreen())
            expect(screen.getByTestId('report-chart-load-time-30d-canvas')).toBeTruthy()
        } finally {
            view.unmount()
            client.clear()
            mockFocused = true
            useDemoMode.getState().setEnabled(false)
        }
    })

    test.each(['failed-start', 'left-report'] as const)(
        'refreshes live PR actions and handles a pending submission (%s)',
        async (scenario) => {
            AppState.currentState = 'active'
            useDemoMode.getState().setEnabled(false)
            const appListener = jest.spyOn(AppState, 'addEventListener').mockReturnValue({ remove: () => undefined })
            mockPush.mockClear()
            setAuthProvider({
                getAuth: () => ({ host: 'https://app.example.com', accessToken: 'token', projectId: 2, session: 1 }),
                refreshAccessToken: async () => null,
            })
            const report = reportFixture({
                work_state: 'in_review',
                pull_requests: [
                    {
                        url: 'https://github.com/example/project/pull/1',
                        state: 'open',
                        merged: false,
                        review_decision: 'approved',
                    },
                ],
            })
            const requests: unknown[] = []
            const json = (body: unknown): Response =>
                new Response(JSON.stringify(body), {
                    status: 200,
                    headers: { 'Content-Type': 'application/json' },
                })
            let offerMerge = false
            let finishRun: ((response: Response) => void) | undefined
            const fetch = jest.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
                const { pathname } = new URL(String(input))
                if (pathname.endsWith('/actions/run/')) {
                    requests.push(JSON.parse(String(init?.body)))
                    return new Promise<Response>((resolve) => {
                        finishRun = resolve
                    })
                }
                if (pathname.endsWith('/actions/')) {
                    return json({
                        results: [
                            {
                                action: 'get_it_merged',
                                text: 'Merge the approved pull request.',
                                available: offerMerge,
                            },
                        ],
                    })
                }
                if (pathname.endsWith('/page/')) {
                    return json({ lead: '', impact_sentence: '', evidence: [], impact_numbers: [], last_seen: null })
                }
                if (pathname.endsWith('/signals/')) return json({ signals: [] })
                if (pathname.endsWith('/artefacts/') || pathname.endsWith('/reports/')) return json({ results: [] })
                return json(report)
            })
            const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
            const element = (): ReactElement => (
                <QueryClientProvider client={client}>
                    <ReportScreen reportId={report.id} from="inbox" />
                </QueryClientProvider>
            )
            const view = render(element())
            const focus = (focused: boolean): void => {
                mockFocused = focused
                view.rerender(element())
            }
            try {
                await screen.findByTestId('review-pr')
                expect(screen.queryByTestId('ai-action-get_it_merged')).toBeNull()
                focus(false)
                offerMerge = true
                focus(true)
                fireEvent.press(await screen.findByTestId('ai-action-get_it_merged'))
                const confirm = screen.getByTestId('ai-action-confirm')
                fireEvent.press(confirm)
                fireEvent.press(confirm)
                await waitFor(() => expect(requests).toEqual([{ action: 'get_it_merged' }]))
                expect(screen.getByTestId('ai-action-confirm').props.accessibilityState.busy).toBe(true)

                if (scenario === 'left-report') {
                    focus(false)
                    focus(true)
                    await waitFor(() => expect(screen.queryByTestId('ai-action-sheet')).not.toBeOnTheScreen())
                    fireEvent.press(screen.getByTestId('ai-action-get_it_merged'))
                    expect(screen.getByTestId('ai-action-confirm').props.accessibilityState.disabled).toBe(true)
                    fireEvent.press(screen.getByTestId('ai-action-confirm'))
                }
                await act(async () => {
                    finishRun?.(
                        json({
                            task_id: 'existing-task',
                            run_id: scenario === 'left-report' ? 'existing-run' : null,
                            run_error: scenario === 'failed-start' ? 'Runner unavailable' : null,
                        })
                    )
                })
                if (scenario === 'failed-start') {
                    expect(mockPush.mock.calls.map(([destination]) => destination)).toEqual([
                        { pathname: '/chat', params: { taskId: 'existing-task', entry: 'report_task' } },
                    ])
                } else {
                    expect(mockPush.mock.calls).toEqual([])
                    expect(screen.getByTestId('ai-action-sheet')).toBeTruthy()
                }
                expect(requests).toEqual([{ action: 'get_it_merged' }])
            } finally {
                view.unmount()
                client.clear()
                fetch.mockRestore()
                appListener.mockRestore()
                setAuthProvider(null)
                mockFocused = true
            }
        }
    )

    test.each(['loaded', 'retry'] as const)(
        'keeps an existing reviewer beyond the first activity page when adding another (%s)',
        async (scenario) => {
            AppState.currentState = 'active'
            const appListener = jest.spyOn(AppState, 'addEventListener').mockReturnValue({ remove: () => undefined })
            useDemoMode.getState().setEnabled(false)
            setAuthProvider({
                getAuth: () => ({ host: 'https://app.example.com', accessToken: 'token', projectId: 2, session: 1 }),
                refreshAccessToken: async () => null,
            })
            const assignments: unknown[] = []
            let finishReviewerRead: ((response: Response) => void) | undefined
            let heldRead = false
            let content = [{ user_uuid: EXISTING.uuid, github_login: null, user: EXISTING }]
            globalThis.fetch = jest.fn(async (input, init) => {
                const url = new URL(String(input))
                const assignment = { id: 'assignment', type: 'suggested_reviewers', content }
                let body: unknown
                if (init?.method === 'PUT') {
                    const saved = JSON.parse(String(init.body)) as { content: { user_uuid: string }[] }
                    assignments.push(saved)
                    content = saved.content.map(({ user_uuid }) => ({
                        user_uuid,
                        github_login: null,
                        user: user_uuid === EXISTING.uuid ? EXISTING : ADDED,
                    }))
                    body = assignment
                } else if (url.pathname.endsWith('/available_reviewers/')) {
                    body = {
                        [EXISTING.uuid]: { name: 'Existing Reviewer', email: EXISTING.email },
                        [ADDED.uuid]: { name: 'Added Reviewer', email: ADDED.email },
                    }
                } else if (url.pathname.endsWith('/artefacts/')) {
                    if (scenario === 'retry' && url.searchParams.get('offset') === '100' && !heldRead) {
                        heldRead = true
                        return new Promise<Response>((resolve) => {
                            finishReviewerRead = resolve
                        })
                    }
                    body =
                        url.searchParams.get('offset') === '100'
                            ? { count: 101, next: null, results: [assignment] }
                            : {
                                  count: 101,
                                  next: `${url.origin}${url.pathname}?limit=100&offset=100`,
                                  results: Array.from({ length: 100 }, (_, index) => ({
                                      id: `note-${index}`,
                                      type: 'note',
                                      content: { text: 'A note' },
                                      created_at: REPORT.updated_at,
                                  })),
                              }
                } else if (url.pathname.endsWith('/page/')) {
                    body = { lead: '', impact_sentence: '', evidence: [], impact_numbers: [], last_seen: null }
                } else if (url.pathname.endsWith('/signals/')) {
                    body = { signals: [] }
                } else if (url.pathname.endsWith('/read_state/')) {
                    body = { states: { [REPORT.id]: true } }
                } else if (url.pathname.endsWith('/reports/')) {
                    body = { count: 1, next: null, results: [REPORT] }
                } else {
                    body = REPORT
                }
                return new Response(JSON.stringify(body), {
                    status: 200,
                    headers: { 'Content-Type': 'application/json' },
                })
            }) as typeof fetch
            const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
            const wrapper = ({ children }: { children: ReactNode }): ReactElement => (
                <QueryClientProvider client={client}>{children}</QueryClientProvider>
            )
            const view = render(<ReportScreen reportId={REPORT.id} from="inbox" />, { wrapper })
            try {
                await waitFor(() => expect(screen.getByTestId('report-owner-chip')).toBeTruthy())
                fireEvent.press(screen.getByTestId('report-owner-chip'))
                if (scenario === 'retry') {
                    await waitFor(() => expect(screen.getByLabelText('Loading the assignees')).toBeTruthy())
                    expect(screen.queryByTestId('assignee-done')).toBeNull()
                    await act(async () => {
                        finishReviewerRead?.(
                            new Response(JSON.stringify({ detail: 'Unavailable' }), {
                                status: 503,
                                headers: { 'Content-Type': 'application/json' },
                            })
                        )
                    })
                    await waitFor(() => expect(screen.getByTestId('assignee-load-error')).toBeTruthy())
                    expect(screen.queryByTestId('assignee-done')).toBeNull()
                    expect(assignments).toEqual([])
                    fireEvent.press(screen.getByText('Try again'))
                }
                await waitFor(() =>
                    expect(screen.getByTestId(`assignee-${EXISTING.uuid}`).props.accessibilityState.checked).toBe(true)
                )
                fireEvent.press(screen.getByTestId(`assignee-${ADDED.uuid}`))
                await act(async () => fireEvent.press(screen.getByTestId('assignee-done')))
                await waitFor(() =>
                    expect(assignments).toEqual([
                        { content: [{ user_uuid: EXISTING.uuid }, { user_uuid: ADDED.uuid }] },
                    ])
                )
            } finally {
                view.unmount()
                client.clear()
                appListener.mockRestore()
                setAuthProvider(null)
            }
        }
    )
})
